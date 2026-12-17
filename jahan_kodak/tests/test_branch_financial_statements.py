from __future__ import annotations

import io
from unittest import TestCase

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, nowdate, nowtime
from openpyxl import load_workbook

from jahan_kodak.api.branch_financial_statements import (
	CONSOLIDATED_COL_KEY,
	_get_branch_offsetting_account,
	get_filter_context,
	get_financial_statement,
)
from jahan_kodak.api.branch_financial_statements_excel import (
	build_financial_package_xlsx,
	build_statement_xlsx,
	sanitize_excel_text,
)
from jahan_kodak.branch_accounting.backfill import (
	audit_missing_branch_gl_entries,
	backfill_historical_branch,
)
from jahan_kodak.branch_accounting.setup import (
	INTER_BRANCH_CLEARING_NAME,
	UNASSIGNED_BRANCH_KEY,
	UNASSIGNED_BRANCH_LABEL,
	setup_branch_accounting,
)
from jahan_kodak.jahan_kodak.report.branch_profitability.branch_profitability import (
	execute as execute_branch_profitability,
)

TEST_COMPANY = "_Test Company with perpetual inventory"
BRANCH_A = "_Test BFS Branch Alpha"
BRANCH_B = "_Test BFS Branch Beta"
WH_A_NAME = "_Test BFS WH Alpha - TCP1"
WH_B_NAME = "_Test BFS WH Beta - TCP1"
STOCK_ACC_A = "_Test BFS Stock Alpha - TCP1"
STOCK_ACC_B = "_Test BFS Stock Beta - TCP1"
CASH_ACC_A = "Cash - TCP1"
CASH_ACC_B = "_Test Cash - TCP1"
SALES_ACC = "Sales - TCP1"
COGS_ACC = "Cost of Goods Sold - TCP1"
ADMIN_EXP_ACC = "Administrative Expenses - TCP1"
STOCK_ADJ_ACC = "Stock Adjustment - TCP1"
DEBTORS_ACC = "Debtors - TCP1"
COST_CENTER = "Main - TCP1"
ITEM_CODE = "_Test BFS Stock Item"
POS_PROFILE_A = "_Test BFS POS Profile Alpha"
MOP_CASH_A = "_Test BFS Cash Alpha"
USER_RESTRICTED = "bfs_branch_manager@example.com"
USER_NO_ACCESS = "bfs_no_access@example.com"


def _ensure_branch(name: str, company: str) -> str:
	if not frappe.db.exists("Branch", name):
		doc = frappe.get_doc({"doctype": "Branch", "branch": name})
		if frappe.db.has_column("Branch", "custom_company"):
			doc.custom_company = company
		doc.insert(ignore_permissions=True)
	elif frappe.db.has_column("Branch", "custom_company"):
		frappe.db.set_value("Branch", name, "custom_company", company)
	return name


def _ensure_stock_account(account_name: str, company: str, branch: str) -> str:
	full_name = f"{account_name} - TCP1"
	if not frappe.db.exists("Account", full_name):
		acc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"parent_account": "Stock Assets - TCP1",
				"company": company,
				"is_group": 0,
				"account_type": "Stock",
				"root_type": "Asset",
				"report_type": "Balance Sheet",
				"custom_branch": branch,
			}
		)
		acc.insert(ignore_permissions=True)
		return acc.name
	frappe.db.set_value("Account", full_name, "custom_branch", branch)
	return full_name


def _ensure_warehouse(wh_label: str, company: str, account: str, branch: str) -> str:
	full_name = f"{wh_label} - TCP1"
	if not frappe.db.exists("Warehouse", full_name):
		wh = frappe.get_doc(
			{
				"doctype": "Warehouse",
				"warehouse_name": wh_label,
				"parent_warehouse": "All Warehouses - TCP1",
				"company": company,
				"account": account,
				"branch": branch,
			}
		)
		wh.insert(ignore_permissions=True)
		return wh.name
	frappe.db.set_value("Warehouse", full_name, {"account": account, "branch": branch})
	return full_name


def _ensure_item(item_code: str) -> str:
	if not frappe.db.exists("Item", item_code):
		item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
		uom = frappe.db.exists("UOM", "Nos") and "Nos" or frappe.db.get_value("UOM", {}, "name")
		doc = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"item_group": item_group,
				"stock_uom": uom,
				"is_stock_item": 1,
				"valuation_rate": 100.0,
				"standard_rate": 250.0,
			}
		)
		doc.insert(ignore_permissions=True)
	return item_code


def _ensure_mode_of_payment(name: str, company: str, account: str) -> str:
	if not frappe.db.exists("Mode of Payment", name):
		doc = frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": name,
				"type": "Cash",
				"accounts": [{"company": company, "default_account": account}],
			}
		)
		doc.insert(ignore_permissions=True)
	return name


def _ensure_price_list(name: str, currency: str) -> str:
	if not frappe.db.exists("Price List", name):
		doc = frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": name,
				"currency": currency,
				"selling": 1,
				"enabled": 1,
			}
		)
		doc.insert(ignore_permissions=True)
	return name


def _ensure_customer(name: str, currency: str, price_list: str) -> str:
	if not frappe.db.exists("Customer", name):
		cust_group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "All Customer Groups"
		territory = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "All Territories"
		doc = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": name,
				"customer_type": "Individual",
				"customer_group": cust_group,
				"territory": territory,
				"default_currency": currency,
				"default_price_list": price_list,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name
	return name


def _ensure_pos_profile(
	name: str, company: str, warehouse: str, branch: str, mop: str, customer: str, price_list: str
) -> str:
	currency = frappe.get_cached_value("Company", company, "default_currency") or "INR"
	if not frappe.db.exists("POS Profile", name):
		doc = frappe.get_doc(
			{
				"doctype": "POS Profile",
				"name": name,
				"company": company,
				"warehouse": warehouse,
				"branch": branch,
				"cost_center": COST_CENTER,
				"customer": customer,
				"selling_price_list": price_list,
				"currency": currency,
				"write_off_account": ADMIN_EXP_ACC,
				"write_off_cost_center": COST_CENTER,
				"income_account": SALES_ACC,
				"expense_account": COGS_ACC,
				"payments": [{"mode_of_payment": mop, "default": 1}],
			}
		)
		doc.insert(ignore_permissions=True)
	else:
		frappe.db.set_value(
			"POS Profile",
			name,
			{
				"branch": branch,
				"warehouse": warehouse,
				"customer": customer,
				"selling_price_list": price_list,
				"currency": currency,
			},
		)
	return name


def _ensure_user(email: str, roles: list[str]) -> str:
	if not frappe.db.exists("User", email):
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		)
		u.insert(ignore_permissions=True)
	else:
		u = frappe.get_doc("User", email)
		u.set("roles", [{"role": r} for r in roles])
		u.enabled = 1
		u.save(ignore_permissions=True)
	return email


def _make_je(company: str, posting_date: str, accounts: list[dict]) -> str:
	je = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"voucher_type": "Journal Entry",
			"company": company,
			"posting_date": posting_date,
			"accounts": accounts,
		}
	)
	je.insert(ignore_permissions=True)
	je.submit()
	return je.name


def _purge_test_company_ledgers(company: str) -> None:
	"""Ensure clean zero-ledger baseline on the dedicated perpetual-inventory test company."""
	for dt in (
		"GL Entry",
		"Payment Ledger Entry",
		"Stock Ledger Entry",
		"POS Invoice Merge Log",
		"POS Closing Entry",
		"POS Opening Entry",
		"POS Invoice",
		"Sales Invoice",
		"Stock Entry",
		"Payment Entry",
		"Journal Entry",
	):
		if frappe.db.table_exists(dt) and frappe.db.has_column(dt, "company"):
			frappe.db.sql(f"DELETE FROM `tab{dt}` WHERE company = %s", (company,))
	if frappe.db.table_exists("Bin"):
		frappe.db.sql(
			"DELETE FROM `tabBin` WHERE warehouse IN (SELECT name FROM `tabWarehouse` WHERE company = %s)",
			(company,),
		)


class TestBranchFinancialStatements(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		_purge_test_company_ledgers(TEST_COMPANY)

		cls.setup_res = setup_branch_accounting(company=TEST_COMPANY)
		cls.clearing_account = cls.setup_res["dimension"]["offsetting_account"]

		_ensure_branch(BRANCH_A, TEST_COMPANY)
		_ensure_branch(BRANCH_B, TEST_COMPANY)
		cls.stock_a = _ensure_stock_account("_Test BFS Stock Alpha", TEST_COMPANY, BRANCH_A)
		cls.stock_b = _ensure_stock_account("_Test BFS Stock Beta", TEST_COMPANY, BRANCH_B)
		cls.wh_a = _ensure_warehouse("_Test BFS WH Alpha", TEST_COMPANY, cls.stock_a, BRANCH_A)
		cls.wh_b = _ensure_warehouse("_Test BFS WH Beta", TEST_COMPANY, cls.stock_b, BRANCH_B)
		frappe.db.set_value("Account", CASH_ACC_A, "custom_branch", BRANCH_A)
		frappe.db.set_value("Account", CASH_ACC_B, "custom_branch", BRANCH_B)
		cls.item_code = _ensure_item(ITEM_CODE)
		cls.price_list = _ensure_price_list("_Test BFS Selling INR", "INR")
		cls.customer = _ensure_customer("_Test BFS Customer INR", "INR", cls.price_list)
		cls.mop_a = _ensure_mode_of_payment(MOP_CASH_A, TEST_COMPANY, CASH_ACC_A)
		cls.pos_profile_a = _ensure_pos_profile(
			POS_PROFILE_A, TEST_COMPANY, cls.wh_a, BRANCH_A, cls.mop_a, cls.customer, cls.price_list
		)
		_ensure_user(USER_RESTRICTED, ["Accounts User"])
		_ensure_user(USER_NO_ACCESS, ["Employee"])

		# Ensure User Permission (Branch -> BRANCH_A) for USER_RESTRICTED; none for USER_NO_ACCESS
		frappe.db.delete("User Permission", {"user": ["in", [USER_RESTRICTED, USER_NO_ACCESS]]})
		up = frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": USER_RESTRICTED,
				"allow": "Branch",
				"for_value": BRANCH_A,
				"apply_to_all_doctypes": 1,
			}
		)
		up.insert(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.flags.accounting_dimensions = None
		frappe.flags.accounting_dimensions_details = None
		self.posting_date = "2026-06-15"

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		super().tearDown()

	def test_01_setup_branch_accounting_idempotent_and_non_mandatory(self):
		res = setup_branch_accounting(company=TEST_COMPANY)
		self.assertTrue(frappe.db.has_column("Warehouse", "branch"))
		self.assertTrue(frappe.db.has_column("Account", "custom_branch"))
		self.assertIsNotNone(res["dimension"])
		self.assertEqual(res["dimension"]["mandatory_for_pl"], 0)
		self.assertEqual(res["dimension"]["mandatory_for_bs"], 0)
		self.assertEqual(res["dimension"]["automatically_post_balancing_accounting_entry"], 1)
		self.assertIn(INTER_BRANCH_CLEARING_NAME, res["dimension"]["offsetting_account"])

	def test_02_pos_invoice_and_consolidation_propagate_branch_to_gl(self):
		# Seed stock in WH Alpha first (testing Material Receipt auto-branch inference too!)
		se_rcpt = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"posting_date": self.posting_date,
				"to_warehouse": self.wh_a,
				"items": [
					{
						"item_code": self.item_code,
						"t_warehouse": self.wh_a,
						"qty": 10,
						"basic_rate": 100.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_rcpt.insert(ignore_permissions=True)
		self.assertEqual(se_rcpt.branch, BRANCH_A)
		se_rcpt.submit()

		# Open a POS shift for POS Profile Alpha
		poe = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"company": TEST_COMPANY,
				"pos_profile": self.pos_profile_a,
				"user": "Administrator",
				"period_start_date": f"{self.posting_date} 08:00:00",
				"posting_date": self.posting_date,
				"balance_details": [{"mode_of_payment": self.mop_a, "opening_amount": 0.0}],
			}
		)
		poe.insert(ignore_permissions=True)
		poe.submit()

		# Submit POS Invoice WITHOUT manually setting branch
		pinv = frappe.get_doc(
			{
				"doctype": "POS Invoice",
				"company": TEST_COMPANY,
				"currency": "INR",
				"selling_price_list": self.price_list,
				"price_list_currency": "INR",
				"customer": self.customer,
				"pos_profile": self.pos_profile_a,
				"posting_date": self.posting_date,
				"posting_time": nowtime(),
				"set_warehouse": self.wh_a,
				"items": [
					{
						"item_code": self.item_code,
						"warehouse": self.wh_a,
						"qty": 2,
						"rate": 250.0,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
					}
				],
				"payments": [{"mode_of_payment": self.mop_a, "amount": 500.0}],
			}
		)
		pinv.insert(ignore_permissions=True)
		self.assertEqual(pinv.branch, BRANCH_A)
		self.assertEqual(pinv.items[0].branch, BRANCH_A)
		pinv.submit()

		pinv.reload()
		self.assertTrue(pinv.consolidated_invoice, "POS Invoice should auto-consolidate 1:1")
		sinv_branch = frappe.db.get_value("Sales Invoice", pinv.consolidated_invoice, "branch")
		self.assertEqual(sinv_branch, BRANCH_A)

		gles = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Sales Invoice", "voucher_no": pinv.consolidated_invoice, "is_cancelled": 0},
			fields=["account", "branch", "debit", "credit"],
		)
		self.assertGreaterEqual(len(gles), 4)
		for g in gles:
			self.assertEqual(g.branch, BRANCH_A, f"GL Entry on {g.account} missing Branch Alpha")

	def test_03_inter_branch_stock_transfer_balances_both_branch_balance_sheets(self):
		# Seed 10 units @ 250 in WH Alpha (= 2,500 stock asset in Branch Alpha)
		se_in = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": self.posting_date,
				"items": [
					{
						"item_code": self.item_code,
						"t_warehouse": self.wh_a,
						"qty": 10,
						"basic_rate": 250.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_in.insert(ignore_permissions=True)
		se_in.submit()

		# Transfer 4 units (= 1,000) from WH Alpha (Branch A) -> WH Beta (Branch B)
		se_xfer = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Transfer",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": self.posting_date,
				"items": [
					{
						"item_code": self.item_code,
						"s_warehouse": self.wh_a,
						"t_warehouse": self.wh_b,
						"qty": 4,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_xfer.insert(ignore_permissions=True)
		se_xfer.submit()

		gles = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Stock Entry", "voucher_no": se_xfer.name, "is_cancelled": 0},
			fields=["account", "branch", "debit", "credit"],
		)

		# Verify Stock Adjustment was NOT hit (zero P&L distortion)
		stock_adj_entries = [g for g in gles if g.account == STOCK_ADJ_ACC]
		self.assertEqual(len(stock_adj_entries), 0, "Inter-branch transfer must not hit Stock Adjustment P&L")

		# Verify Branch A: Cr Stock A (1000) + Dr Inter-Branch Clearing (1000)
		a_stock = sum(flt(g.credit) - flt(g.debit) for g in gles if g.branch == BRANCH_A and g.account == self.stock_a)
		a_clear = sum(flt(g.debit) - flt(g.credit) for g in gles if g.branch == BRANCH_A and g.account == self.clearing_account)
		self.assertAlmostEqual(a_stock, 1000.0, places=2)
		self.assertAlmostEqual(a_clear, 1000.0, places=2)

		# Verify Branch B: Dr Stock B (1000) + Cr Inter-Branch Clearing (1000)
		b_stock = sum(flt(g.debit) - flt(g.credit) for g in gles if g.branch == BRANCH_B and g.account == self.stock_b)
		b_clear = sum(flt(g.credit) - flt(g.debit) for g in gles if g.branch == BRANCH_B and g.account == self.clearing_account)
		self.assertAlmostEqual(b_stock, 1000.0, places=2)
		self.assertAlmostEqual(b_clear, 1000.0, places=2)

		# Verify Branch Balance Sheet API shows BOTH branches and Consolidated 100% balanced (0.00 variance)
		bs = get_financial_statement(
			statement="balance_sheet",
			company=TEST_COMPANY,
			from_date="2026-01-01",
			to_date=self.posting_date,
			view_mode="comparative",
			branches=[BRANCH_A, BRANCH_B],
		)
		self.assertTrue(bs["kpis"]["is_balanced"])
		self.assertAlmostEqual(bs["kpis"]["total_assets"], 2500.0, places=2)
		self.assertAlmostEqual(bs["kpis"]["inventory_assets"], 2500.0, places=2)
		self.assertAlmostEqual(bs["kpis"]["balance_variance"], 0.0, places=2)
		self.assertAlmostEqual(bs["kpis"]["inter_branch_clearing"], 0.0, places=2)

		var_row = next(r for r in bs["rows"] if r.get("account") == "__BALANCE_VARIANCE__")
		self.assertAlmostEqual(var_row["values"][BRANCH_A], 0.0, places=2)
		self.assertAlmostEqual(var_row["values"][BRANCH_B], 0.0, places=2)
		self.assertAlmostEqual(var_row["values"][CONSOLIDATED_COL_KEY], 0.0, places=2)

		# Verify 100% schema-backed offsetting_account classification (no name guessing)
		self.assertEqual(_get_branch_offsetting_account(TEST_COMPANY), self.clearing_account)
		bs_a = get_financial_statement(
			statement="balance_sheet",
			company=TEST_COMPANY,
			from_date="2026-01-01",
			to_date=self.posting_date,
			view_mode="comparative",
			branches=[BRANCH_A],
		)
		self.assertAlmostEqual(bs_a["kpis"]["total_assets"], 2500.0, places=2)
		self.assertAlmostEqual(bs_a["kpis"]["inventory_assets"], 1500.0, places=2)
		self.assertAlmostEqual(bs_a["kpis"]["inter_branch_clearing"], 1000.0, places=2)
		self.assertIn("Inter-Branch Clearing", bs_a["charts"]["asset_mix"]["labels"])

	def test_04_inter_branch_payment_entry_internal_transfer_balances(self):
		# Seed cash in Branch A via Equity/Opening JE
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 3000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 3000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		pe = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Internal Transfer",
				"company": TEST_COMPANY,
				"posting_date": self.posting_date,
				"paid_from": CASH_ACC_A,
				"paid_to": CASH_ACC_B,
				"paid_amount": 1200.0,
				"received_amount": 1200.0,
				"cost_center": COST_CENTER,
				"reference_no": "BFS-SWEEP-001",
				"reference_date": self.posting_date,
			}
		)
		pe.insert(ignore_permissions=True)
		pe.submit()

		gles = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name, "is_cancelled": 0},
			fields=["account", "branch", "debit", "credit"],
		)
		a_cash_cr = sum(flt(g.credit) for g in gles if g.branch == BRANCH_A and g.account == CASH_ACC_A)
		a_clr_dr = sum(flt(g.debit) for g in gles if g.branch == BRANCH_A and g.account == self.clearing_account)
		b_cash_dr = sum(flt(g.debit) for g in gles if g.branch == BRANCH_B and g.account == CASH_ACC_B)
		b_clr_cr = sum(flt(g.credit) for g in gles if g.branch == BRANCH_B and g.account == self.clearing_account)

		self.assertAlmostEqual(a_cash_cr, 1200.0, places=2)
		self.assertAlmostEqual(a_clr_dr, 1200.0, places=2)
		self.assertAlmostEqual(b_cash_dr, 1200.0, places=2)
		self.assertAlmostEqual(b_clr_cr, 1200.0, places=2)

	def test_05_unassigned_branch_grouping_and_branch_profitability_returns_fix(self):
		# Branch A: Gross Sales 20,000, Sales Return 2,000 (Net Rev 18,000), Expense 3,000 -> Net Profit 15,000
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 20000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 20000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": SALES_ACC, "debit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 3000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 3000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		# Branch B: Sales 15,000, Expense 4,000 -> Net Profit 11,000
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 15000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 15000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 4000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": CASH_ACC_B, "credit_in_account_currency": 4000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)
		# Unassigned Branch (blank branch!): HQ Admin Expense 5,000 -> Net Profit -5,000
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 5000, "branch": None, "cost_center": COST_CENTER},
				{"account": "_Test Bank - TCP1", "credit_in_account_currency": 5000, "branch": None, "cost_center": COST_CENTER},
			],
		)

		pnl = get_financial_statement(
			statement="profit_and_loss",
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			view_mode="comparative",
		)

		col_keys = [c["key"] for c in pnl["columns"]]
		self.assertIn(BRANCH_A, col_keys)
		self.assertIn(BRANCH_B, col_keys)
		self.assertIn(UNASSIGNED_BRANCH_KEY, col_keys)
		self.assertIn(CONSOLIDATED_COL_KEY, col_keys)
		self.assertTrue(pnl["diagnostics"]["has_unassigned_activity"])

		np_row = next(r for r in pnl["rows"] if r.get("account") == "__NET_PROFIT__")
		self.assertAlmostEqual(np_row["values"][BRANCH_A], 15000.0, places=2)
		self.assertAlmostEqual(np_row["values"][BRANCH_B], 11000.0, places=2)
		self.assertAlmostEqual(np_row["values"][UNASSIGNED_BRANCH_KEY], -5000.0, places=2)
		self.assertAlmostEqual(np_row["values"][CONSOLIDATED_COL_KEY], 21000.0, places=2)

		# Verify upgraded Branch Profitability report splits Gross Sales (20,000) vs Sales Returns (2,000)
		_, bp_rows, _, bp_chart = execute_branch_profitability(
			{"company": TEST_COMPANY, "from_date": "2026-06-01", "to_date": "2026-06-30"}
		)
		by_label = {r["branch"]: r for r in bp_rows}
		self.assertAlmostEqual(by_label[BRANCH_A]["gross_sales"], 20000.0, places=2)
		self.assertAlmostEqual(by_label[BRANCH_A]["sales_returns"], 2000.0, places=2)
		self.assertAlmostEqual(by_label[BRANCH_A]["net_sales"], 18000.0, places=2)
		self.assertAlmostEqual(by_label[BRANCH_A]["net_profit"], 15000.0, places=2)
		self.assertIn(UNASSIGNED_BRANCH_LABEL, by_label)
		self.assertAlmostEqual(by_label[UNASSIGNED_BRANCH_LABEL]["net_profit"], -5000.0, places=2)
		self.assertIsNotNone(bp_chart)

	def test_06_user_permission_branch_lock_and_page_access(self):
		# Seed revenue on both branches
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 1000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 1000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 9000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 9000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		# Switch to restricted Branch A user (Accounts User + User Permission Branch=BRANCH_A)
		frappe.set_user(USER_RESTRICTED)
		ctx = get_filter_context(company=TEST_COMPANY)
		self.assertTrue(ctx["is_restricted"])
		self.assertEqual(ctx["permitted_branches"], [BRANCH_A])
		self.assertFalse(ctx["can_view_unassigned"])

		# Forged request for Branch B must throw PermissionError
		with self.assertRaises(frappe.PermissionError):
			get_financial_statement(
				statement="profit_and_loss",
				company=TEST_COMPANY,
				from_date="2026-06-01",
				to_date="2026-06-30",
				branches=[BRANCH_B],
			)

		# Forged request for Unassigned Branch must throw PermissionError
		with self.assertRaises(frappe.PermissionError):
			get_financial_statement(
				statement="profit_and_loss",
				company=TEST_COMPANY,
				from_date="2026-06-01",
				to_date="2026-06-30",
				branches=[UNASSIGNED_BRANCH_KEY],
			)

		# Authorized request returns ONLY Branch A (never leaks Branch B's 9,000)
		pnl_a = get_financial_statement(
			statement="profit_and_loss",
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			view_mode="comparative",
		)
		col_keys = [c["key"] for c in pnl_a["columns"]]
		self.assertEqual(col_keys, [BRANCH_A])
		self.assertAlmostEqual(pnl_a["kpis"]["net_revenue"], 1000.0, places=2)

		# Unprivileged user without page role must throw PermissionError
		frappe.set_user(USER_NO_ACCESS)
		with self.assertRaises(frappe.PermissionError):
			get_filter_context(company=TEST_COMPANY)

	def test_07_cpa_excel_export_formulas_and_injection_sanitization(self):
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 8000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 8000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 2500, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 2500, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		pnl = get_financial_statement(
			statement="profit_and_loss",
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			view_mode="comparative",
			branches=[BRANCH_A, BRANCH_B],
		)
		bs = get_financial_statement(
			statement="balance_sheet",
			company=TEST_COMPANY,
			from_date="2026-01-01",
			to_date="2026-06-30",
			view_mode="comparative",
			branches=[BRANCH_A, BRANCH_B],
		)

		# Formula injection sanitization check
		self.assertEqual(sanitize_excel_text("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
		self.assertEqual(sanitize_excel_text("+SUM(A1:A5)"), "'+SUM(A1:A5)")
		self.assertEqual(sanitize_excel_text("Karte-Parwan"), "Karte-Parwan")

		# 3-sheet CFO Financial Package verification
		pkg_bytes = build_financial_package_xlsx(pnl, bs)
		wb = load_workbook(io.BytesIO(pkg_bytes), data_only=False)
		self.assertEqual(wb.sheetnames, ["Executive Summary", "Profit & Loss", "Balance Sheet"])

		ws_exec = wb["Executive Summary"]
		exec_formulas = [
			cell.value
			for row in ws_exec.iter_rows()
			for cell in row
			if isinstance(cell.value, str) and cell.value.startswith("=")
		]
		self.assertTrue(
			any("'Profit & Loss'!" in f for f in exec_formulas),
			"Executive Summary must link live P&L metrics via cross-sheet formulas",
		)
		self.assertTrue(
			any("'Balance Sheet'!" in f for f in exec_formulas),
			"Executive Summary must link live Balance Sheet metrics via cross-sheet formulas",
		)
		self.assertTrue(
			any("=SUM(" in f for f in exec_formulas),
			"Executive Summary comparative table must include live =SUM() totals",
		)
		self.assertEqual(
			len(ws_exec._charts),
			2,
			"Executive Summary must embed 2 native Excel comparative charts",
		)

		ws_pnl = wb["Profit & Loss"]
		pnl_formulas = [
			cell.value
			for row in ws_pnl.iter_rows()
			for cell in row
			if isinstance(cell.value, str) and cell.value.startswith("=")
		]
		self.assertTrue(any("=SUM(" in f for f in pnl_formulas), "P&L sheet must include live =SUM() formulas")
		self.assertTrue(
			any("IFERROR(" in f for f in pnl_formulas),
			"P&L sheet must include live vertical analysis % formulas",
		)

		ws_bs = wb["Balance Sheet"]
		bs_formulas = [
			cell.value
			for row in ws_bs.iter_rows()
			for cell in row
			if isinstance(cell.value, str) and cell.value.startswith("=")
		]
		self.assertTrue(any("-" in f for f in bs_formulas), "Balance Sheet must include live equation variance formula")
		self.assertTrue(
			any("IFERROR(" in f for f in bs_formulas),
			"Balance Sheet must include live vertical analysis % formulas",
		)

		# Single-sheet builder check
		single_bytes = build_statement_xlsx(pnl)
		wb_single = load_workbook(io.BytesIO(single_bytes), data_only=False)
		self.assertEqual(wb_single.sheetnames, ["Profit & Loss"])
		single_formulas = [
			cell.value
			for row in wb_single["Profit & Loss"].iter_rows()
			for cell in row
			if isinstance(cell.value, str) and cell.value.startswith("=")
		]
		self.assertTrue(any("IFERROR(" in f for f in single_formulas))

	def test_08_dry_run_and_apply_backfill_utility(self):
		# Create a JE tagged with Cash A (linked via Account.custom_branch = BRANCH_A), then blank out GL Entry.branch
		je_name = _make_je(
			TEST_COMPANY,
			self.posting_date,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 750, "branch": None, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 750, "branch": None, "cost_center": COST_CENTER},
			],
		)
		gles = frappe.get_all("GL Entry", filters={"voucher_no": je_name, "is_cancelled": 0}, fields=["name", "account", "branch"])
		cash_gle = next(g for g in gles if g.account == CASH_ACC_A)
		self.assertFalse(cash_gle.branch)

		audit = audit_missing_branch_gl_entries(company=TEST_COMPANY)
		self.assertGreaterEqual(audit["missing_branch_rows"], 2)

		# Dry-run MUST NOT modify DB rows
		dry = backfill_historical_branch(company=TEST_COMPANY, dry_run=True)
		self.assertTrue(dry["dry_run"])
		self.assertEqual(dry["updated_gl_rows"], 0)
		self.assertGreaterEqual(dry["resolvable_gl_rows"], 1)
		self.assertFalse(frappe.db.get_value("GL Entry", cash_gle.name, "branch"))

		# Apply backfill updates resolvable Cash A row to BRANCH_A while leaving unresolvable row blank
		applied = backfill_historical_branch(company=TEST_COMPANY, dry_run=False)
		self.assertFalse(applied["dry_run"])
		self.assertGreaterEqual(applied["updated_gl_rows"], 1)
		self.assertEqual(frappe.db.get_value("GL Entry", cash_gle.name, "branch"), BRANCH_A)
