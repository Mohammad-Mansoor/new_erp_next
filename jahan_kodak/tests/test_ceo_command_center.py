from __future__ import annotations

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.api.ceo_dashboard.branch_sales_pos import get_branch_sales_and_pos
from jahan_kodak.api.ceo_dashboard.cash_treasury import get_cash_and_treasury
from jahan_kodak.api.ceo_dashboard.common import get_command_center_context
from jahan_kodak.api.ceo_dashboard.inventory_warehouses import get_inventory_and_warehouses
from jahan_kodak.api.ceo_dashboard.overview import get_executive_overview
from jahan_kodak.api.ceo_dashboard.permissions import ALL_TAB_KEYS, PAGE_NAME, extend_bootinfo
from jahan_kodak.api.ceo_dashboard.pnl_expenses import get_pnl_and_expenses
from jahan_kodak.api.ceo_dashboard.procurement_workforce import get_procurement_and_workforce
from jahan_kodak.branch_accounting.setup import (
	UNASSIGNED_BRANCH_KEY,
	setup_branch_accounting,
)
from jahan_kodak.tests.test_branch_financial_statements import (
	ADMIN_EXP_ACC,
	BRANCH_A,
	BRANCH_B,
	CASH_ACC_A,
	CASH_ACC_B,
	COGS_ACC,
	COST_CENTER,
	ITEM_CODE,
	SALES_ACC,
	STOCK_ADJ_ACC,
	TEST_COMPANY,
	_ensure_branch,
	_ensure_item,
	_ensure_stock_account,
	_ensure_user,
	_ensure_warehouse,
	_make_je,
	_purge_test_company_ledgers,
)

USER_SYS_MGR = "ceo_test_sysmgr@example.com"
USER_PROCUREMENT = "ceo_test_procurement@example.com"
USER_FINANCE_BRANCH_A = "ceo_test_branch_mgr@example.com"
USER_NO_TABS = "ceo_test_notabs@example.com"


class TestCEOCommandCenter(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		_purge_test_company_ledgers(TEST_COMPANY)
		setup_branch_accounting(company=TEST_COMPANY)

		_ensure_branch(BRANCH_A, TEST_COMPANY)
		_ensure_branch(BRANCH_B, TEST_COMPANY)
		cls.stock_a = _ensure_stock_account("_Test BFS Stock Alpha", TEST_COMPANY, BRANCH_A)
		cls.stock_b = _ensure_stock_account("_Test BFS Stock Beta", TEST_COMPANY, BRANCH_B)
		cls.wh_a1 = _ensure_warehouse("_Test CEO Warehouse Alpha One", TEST_COMPANY, cls.stock_a, BRANCH_A)
		cls.wh_a2 = _ensure_warehouse("_Test CEO Warehouse Alpha Two", TEST_COMPANY, cls.stock_a, BRANCH_A)
		cls.wh_b1 = _ensure_warehouse("_Test CEO Warehouse Beta One", TEST_COMPANY, cls.stock_b, BRANCH_B)
		cls.item_code = _ensure_item(ITEM_CODE)
		cls.slow_item_code = _ensure_item("_Test CEO Slow Item")

		_ensure_user(USER_SYS_MGR, ["System Manager"])
		_ensure_user(USER_PROCUREMENT, ["Purchase User"])
		_ensure_user(USER_FINANCE_BRANCH_A, ["Accounts User"])
		_ensure_user(USER_NO_TABS, ["Accounts Manager"])

		# Clean Custom Role & CEO Dashboard Access & User Permissions
		frappe.db.delete("Custom Role", {"page": PAGE_NAME})
		frappe.db.delete("CEO Dashboard Tab Permission", {"parent": "CEO Dashboard Access"})
		frappe.db.delete(
			"User Permission",
			{"user": ["in", [USER_SYS_MGR, USER_PROCUREMENT, USER_FINANCE_BRANCH_A, USER_NO_TABS]]},
		)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": USER_FINANCE_BRANCH_A,
				"allow": "Branch",
				"for_value": BRANCH_A,
				"apply_to_all_doctypes": 1,
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		frappe.flags.accounting_dimensions = None
		frappe.flags.accounting_dimensions_details = None

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")
		super().tearDown()

	def test_01_default_system_manager_only_access(self):
		# System Manager gets all 6 tabs out of the box
		frappe.set_user(USER_SYS_MGR)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertTrue(ctx["is_admin"])
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ALL_TAB_KEYS)

		# Non-System Manager (even Accounts Manager or Purchase User) is denied by default
		frappe.set_user(USER_NO_TABS)
		with self.assertRaises(frappe.PermissionError):
			get_command_center_context(company=TEST_COMPANY)

		frappe.set_user(USER_PROCUREMENT)
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)

	def test_02_per_tab_role_and_user_permission_isolation(self):
		# Admin grants page access to System Manager + Purchase User + Accounts Manager via Custom Role
		cr = frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [
					{"role": "System Manager"},
					{"role": "Purchase User"},
					{"role": "Accounts Manager"},
					{"role": "Accounts User"},
				],
			}
		)
		cr.insert(ignore_permissions=True)

		# Configure per-tab access:
		# - Purchase User role -> ONLY Procurement & Workforce
		# - USER_FINANCE_BRANCH_A (User-specific) -> ONLY Executive Overview
		# - Accounts Manager (USER_NO_TABS) -> NO row added (must still be denied!)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Procurement & Workforce",
					"assign_by": "Role",
					"role": "Purchase User",
					"enabled": 1,
				},
				{
					"tab": "Executive Overview",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				},
			],
		)
		access_doc.save(ignore_permissions=True)

		# 1. Purchase User sees ONLY procurement_workforce tab and is BLOCKED from executive_overview API
		frappe.set_user(USER_PROCUREMENT)
		p_ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertFalse(p_ctx["is_admin"])
		self.assertEqual([t["key"] for t in p_ctx["allowed_tabs"]], ["procurement_workforce"])
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)

		# 2. User with Page access but 0 assigned tabs is still denied cleanly
		frappe.set_user(USER_NO_TABS)
		with self.assertRaises(frappe.PermissionError):
			get_command_center_context(company=TEST_COMPANY)

		# 3. Specific user granted Executive Overview sees ONLY executive_overview and succeeds
		frappe.set_user(USER_FINANCE_BRANCH_A)
		f_ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in f_ctx["allowed_tabs"]], ["executive_overview"])
		ov = get_executive_overview(company=TEST_COMPANY, from_date="2026-06-01", to_date="2026-06-30")
		self.assertIn("kpis", ov)

	def test_03_executive_overview_kpis_deltas_waterfall_ranking_and_inventory(self):
		# Previous Period (May 2026): Branch A Net Revenue = 10,000
		_make_je(
			TEST_COMPANY,
			"2026-05-15",
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 10000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 10000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# Current Period (June 2026):
		# Branch B (top seller): Sales 50,000, COGS 20,000, OpEx 5,000 -> Net Profit 25,000
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 50000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 50000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": COGS_ACC, "debit_in_account_currency": 20000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": CASH_ACC_B, "credit_in_account_currency": 20000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-12",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 5000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": CASH_ACC_B, "credit_in_account_currency": 5000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		# Branch A (#2 seller): Gross Sales 25,000, Return 5,000 (Net 20,000), OpEx 4,000 -> Net Profit 16,000
		_make_je(
			TEST_COMPANY,
			"2026-06-14",
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 25000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 25000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-15",
			[
				{"account": SALES_ACC, "debit_in_account_currency": 5000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 5000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-16",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 4000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 4000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# Unassigned HQ Expense: 6,000
		_make_je(
			TEST_COMPANY,
			"2026-06-18",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 6000, "branch": None, "cost_center": COST_CENTER},
				{"account": "_Test Bank - TCP1", "credit_in_account_currency": 6000, "branch": None, "cost_center": COST_CENTER},
			],
		)

		# Inventory: 10 units @ 100 in Warehouse One (=1,000) + 5 units @ 100 in Warehouse Two (=500)
		for wh, qty in ((self.wh_a1, 10), (self.wh_a2, 5)):
			se = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"stock_entry_type": "Material Receipt",
					"company": TEST_COMPANY,
					"posting_date": "2026-06-05",
					"items": [
						{
							"item_code": self.item_code,
							"t_warehouse": wh,
							"qty": qty,
							"basic_rate": 100.0,
							"cost_center": COST_CENTER,
							"expense_account": STOCK_ADJ_ACC,
						}
					],
				}
			)
			se.insert(ignore_permissions=True)
			se.submit()

		ov = get_executive_overview(
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			compare_mode="previous_period",
		)

		k = ov["kpis"]
		# Total Net Revenue = 50,000 + 20,000 = 70,000 (vs 10,000 prev -> +600.0%)
		self.assertAlmostEqual(k["net_revenue"]["current"], 70000.0, places=2)
		self.assertAlmostEqual(k["net_revenue"]["gross_sales"], 75000.0, places=2)
		self.assertAlmostEqual(k["net_revenue"]["sales_returns"], 5000.0, places=2)
		self.assertAlmostEqual(k["net_revenue"]["pct"], 600.0, places=1)
		# Gross Profit = 70,000 - 20,000 = 50,000
		self.assertAlmostEqual(k["gross_profit"]["current"], 50000.0, places=2)
		self.assertAlmostEqual(k["net_profit"]["current"], k["gross_profit"]["current"] - k["operating_expenses"]["current"], places=2)

		# Cash sparkline populated with exact 14 points ending at current Cash On Hand
		self.assertEqual(len(k["cash_on_hand"]["sparkline"]), 14)
		self.assertAlmostEqual(k["cash_on_hand"]["sparkline"][-1], k["cash_on_hand"]["current"], places=2)

		# Exact schema-backed Bin Inventory metrics (zero name-guessed fields!)
		inv = k["available_inventory"]
		self.assertAlmostEqual(inv["current"], 1500.0, places=2)
		self.assertAlmostEqual(inv["available_qty"], 15.0, places=2)
		self.assertEqual(inv["stocked_skus"], 1)
		self.assertEqual(inv["active_warehouses"], 2)
		self.assertNotIn("saleable_value", inv)
		self.assertNotIn("labeling_value", inv)

		# Ranked Top-to-Bottom Leaderboard: #1 = Branch B (50,000), #2 = Branch A (20,000)
		lb = ov["branch_leaderboard"]
		self.assertEqual(lb[0]["branch_key"], BRANCH_B)
		self.assertEqual(lb[0]["rank"], 1)
		self.assertEqual(lb[1]["branch_key"], BRANCH_A)
		self.assertEqual(lb[1]["rank"], 2)

		# Watchlist must contain only schema-backed keys (zero labeling_stock heuristic)
		watch_keys = {w["key"] for w in ov["watchlist"]}
		self.assertIn("unassigned_branch_gl", watch_keys)
		self.assertNotIn("labeling_stock", watch_keys)

	def test_04_branch_user_permission_isolates_overview_data(self):
		# Seed revenue on both branches
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 12000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 12000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 88000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 88000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[{"tab": "Executive Overview", "assign_by": "User", "user": USER_FINANCE_BRANCH_A, "enabled": 1}],
		)
		access_doc.save(ignore_permissions=True)

		frappe.set_user(USER_FINANCE_BRANCH_A)
		ov = get_executive_overview(company=TEST_COMPANY, from_date="2026-06-01", to_date="2026-06-30")
		self.assertAlmostEqual(ov["kpis"]["net_revenue"]["current"], 12000.0, places=2)
		self.assertEqual([r["branch_key"] for r in ov["branch_leaderboard"]], [BRANCH_A])

		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(
				company=TEST_COMPANY,
				from_date="2026-06-01",
				to_date="2026-06-30",
				branches=[BRANCH_B],
			)

	def test_05_pnl_expenses_metrics_cogs_toggle_group_filter_and_variance(self):
		ent_exp_acc = "Entertainment Expenses - TCP1"

		# Previous period (May 2026): Admin Expense 2,000 on Branch A
		_make_je(
			TEST_COMPANY,
			"2026-05-15",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# Current period (June 2026):
		# Branch A: Revenue 40,000, COGS 15,000, Admin Exp 6,000, Entertainment Exp 2,000 -> Net Profit 17,000
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 40000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 40000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": COGS_ACC, "debit_in_account_currency": 15000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 15000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-12",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 6000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 6000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-14",
			[
				{"account": ent_exp_acc, "debit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 2000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# Branch B: Revenue 30,000, Admin Exp 3,000 -> Net Profit 27,000 (Rank #1 by Net Profit!)
		_make_je(
			TEST_COMPANY,
			"2026-06-15",
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 30000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 30000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-15",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 3000, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": CASH_ACC_B, "credit_in_account_currency": 3000, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		# 1. Default Operating Expenses Only (include_cogs=0)
		res_opex = get_pnl_and_expenses(
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			include_cogs=0,
		)
		k = res_opex["kpis"]
		self.assertAlmostEqual(k["gross_profit"]["current"], 55000.0, places=2)  # 70,000 - 15,000
		self.assertAlmostEqual(k["operating_expenses"]["current"], 11000.0, places=2)  # 6,000 + 2,000 + 3,000
		self.assertAlmostEqual(k["net_profit"]["current"], 44000.0, places=2)  # 55,000 - 11,000

		# COGS must be excluded from expense_ledger when include_cogs=0
		ledger_accs = {r["account"]: r for r in res_opex["expense_ledger"]}
		self.assertNotIn(COGS_ACC, ledger_accs)
		self.assertAlmostEqual(ledger_accs[ADMIN_EXP_ACC]["current"], 9000.0, places=2)
		self.assertAlmostEqual(ledger_accs[ADMIN_EXP_ACC]["previous"], 2000.0, places=2)
		self.assertAlmostEqual(ledger_accs[ADMIN_EXP_ACC]["diff"], 7000.0, places=2)
		self.assertEqual(k["top_driver"]["top_expense_account"]["account"], ADMIN_EXP_ACC)

		# Branch Matrix ranked by Net Profit: #1 = Branch B (27,000), #2 = Branch A (17,000)
		bm = res_opex["branch_matrix"]
		self.assertEqual(bm[0]["branch_key"], BRANCH_B)
		self.assertEqual(bm[0]["rank"], 1)
		self.assertAlmostEqual(bm[0]["opex_per_100_sales"], 10.0, places=1)  # 3,000 / 30,000 * 100
		self.assertEqual(bm[1]["branch_key"], BRANCH_A)
		self.assertAlmostEqual(bm[1]["opex_per_100_sales"], 20.0, places=1)  # 8,000 / 40,000 * 100

		# 2. Include COGS (include_cogs=1): COGS appears and becomes #1 cost driver (15,000)
		res_all = get_pnl_and_expenses(
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			include_cogs=1,
		)
		ledger_all = {r["account"]: r for r in res_all["expense_ledger"]}
		self.assertIn(COGS_ACC, ledger_all)
		self.assertAlmostEqual(ledger_all[COGS_ACC]["current"], 15000.0, places=2)
		self.assertEqual(res_all["kpis"]["top_driver"]["top_expense_account"]["account"], COGS_ACC)

		# 3. Filter by real COA Expense Group (Indirect Expenses - TCP1): excludes Stock Expenses/COGS even with include_cogs=1
		res_grp = get_pnl_and_expenses(
			company=TEST_COMPANY,
			from_date="2026-06-01",
			to_date="2026-06-30",
			expense_group="Indirect Expenses - TCP1",
			include_cogs=1,
		)
		grp_accs = {r["account"] for r in res_grp["expense_ledger"]}
		self.assertIn(ADMIN_EXP_ACC, grp_accs)
		self.assertNotIn(COGS_ACC, grp_accs)

	def test_06_pnl_expenses_per_tab_and_branch_permission_isolation(self):
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 3500, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": CASH_ACC_A, "credit_in_account_currency": 3500, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-06-10",
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 9500, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": CASH_ACC_B, "credit_in_account_currency": 9500, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[{"tab": "Profit, Loss & Expenses", "assign_by": "User", "user": USER_FINANCE_BRANCH_A, "enabled": 1}],
		)
		access_doc.save(ignore_permissions=True)

		# Accountant assigned ONLY P&L & Expenses + Branch A User Permission
		frappe.set_user(USER_FINANCE_BRANCH_A)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ["pnl_expenses"])

		# Blocked from Executive Overview tab
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)

		# Allowed on P&L & Expenses tab — sees ONLY Branch A's 3,500 (never Branch B's 9,500)
		res = get_pnl_and_expenses(company=TEST_COMPANY, from_date="2026-06-01", to_date="2026-06-30")
		self.assertAlmostEqual(res["kpis"]["operating_expenses"]["current"], 3500.0, places=2)
		self.assertEqual([r["branch_key"] for r in res["branch_matrix"]], [BRANCH_A])

		# Blocked from querying Branch B
		with self.assertRaises(frappe.PermissionError):
			get_pnl_and_expenses(
				company=TEST_COMPANY,
				from_date="2026-06-01",
				to_date="2026-06-30",
				branches=[BRANCH_B],
			)

	def test_07_inventory_warehouses_metrics_filters_aging_velocity_and_exceptions(self):
		from frappe.utils import add_days, today

		ref_today = today()
		old_date = str(add_days(ref_today, -110))
		recent_date = str(add_days(ref_today, -3))
		period_start = str(add_days(ref_today, -15))

		# Ensure Warehouse Type 'Transit' exists and assign it strictly to wh_a2
		if not frappe.db.exists("Warehouse Type", "Transit"):
			frappe.get_doc({"doctype": "Warehouse Type", "name": "Transit"}).insert(ignore_permissions=True)
		frappe.db.set_value("Warehouse", self.wh_a2, "warehouse_type", "Transit")

		# Link wh_a1 to a real active POS Profile (schema link, zero text guessing)
		if not frappe.db.exists("Mode of Payment", "Cash"):
			frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": "Cash", "type": "Cash"}).insert(
				ignore_permissions=True
			)
		pos_prof = frappe.get_doc(
			{
				"doctype": "POS Profile",
				"name": "_Test CEO Inv POS Profile",
				"company": TEST_COMPANY,
				"currency": "INR",
				"warehouse": self.wh_a1,
				"write_off_account": ADMIN_EXP_ACC,
				"write_off_cost_center": COST_CENTER,
				"payments": [{"mode_of_payment": "Cash", "default": 1}],
			}
		)
		pos_prof.insert(ignore_permissions=True)

		# 1. Material Receipt (recent): 20 units @ 100 (=2,000) of fast item into wh_a1 (Branch A)
		se_fast = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": recent_date,
				"items": [
					{
						"item_code": self.item_code,
						"t_warehouse": self.wh_a1,
						"qty": 20,
						"basic_rate": 100.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_fast.insert(ignore_permissions=True)
		se_fast.submit()

		# 2. Material Receipt (aged 110 days): 10 units @ 250 (=2,500) of slow item into wh_a2 (Transit, Branch A)
		se_aged = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": old_date,
				"items": [
					{
						"item_code": self.slow_item_code,
						"t_warehouse": self.wh_a2,
						"qty": 10,
						"basic_rate": 250.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_aged.insert(ignore_permissions=True)
		se_aged.submit()

		# 3. Material Receipt into Branch B warehouse: 5 units @ 300 (=1,500)
		se_b = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": recent_date,
				"items": [
					{
						"item_code": self.item_code,
						"t_warehouse": self.wh_b1,
						"qty": 5,
						"basic_rate": 300.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se_b.insert(ignore_permissions=True)
		se_b.submit()

		# 4. Submit Sales Invoice selling 4 units @ 180 (=720) of fast item from wh_a1 (leaves 16 avail in wh_a1 = 1,600)
		cust_name = "_Test CEO Inv INR Customer"
		if not frappe.db.exists("Customer", cust_name):
			leaf_cg = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Individual"
			leaf_terr = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "Rest Of The World"
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": cust_name,
					"customer_type": "Individual",
					"customer_group": leaf_cg,
					"territory": leaf_terr,
					"default_currency": "INR",
				}
			).insert(ignore_permissions=True)

		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"set_posting_time": 1,
				"posting_date": recent_date,
				"update_stock": 1,
				"branch": BRANCH_A,
				"debit_to": "Debtors - TCP1",
				"items": [
					{
						"item_code": self.item_code,
						"qty": 4,
						"rate": 180.0,
						"warehouse": self.wh_a1,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
			}
		)
		si.insert(ignore_permissions=True)
		si.submit()

		# 5. Configure a real ERPNext Item Reorder rule on wh_b1 (reorder level 10 > actual 5 -> triggers Below Reorder)
		item_doc = frappe.get_doc("Item", self.item_code)
		item_doc.append(
			"reorder_levels",
			{
				"warehouse": self.wh_b1,
				"warehouse_reorder_level": 10,
				"warehouse_reorder_qty": 15,
				"material_request_type": "Purchase",
			},
		)
		item_doc.save(ignore_permissions=True)

		# Verify Full Consolidated View
		res = get_inventory_and_warehouses(
			company=TEST_COMPANY,
			from_date=period_start,
			to_date=ref_today,
		)
		k = res["kpis"]
		# Stock Value: wh_a1 (16*100=1600) + wh_a2 (10*250=2500) + wh_b1 (5*300=1500) = 5,600
		self.assertAlmostEqual(k["total_valuation"]["current"], 5600.0, places=2)
		self.assertAlmostEqual(k["available_stock"]["available_qty"], 31.0, places=2)
		self.assertEqual(k["total_valuation"]["stocked_skus"], 2)
		self.assertEqual(k["total_valuation"]["active_warehouses"], 3)
		self.assertEqual(len(k["total_valuation"]["sparkline"]), 14)

		# Aged 90+ Days Capital = 2,500 (slow_item_code received 110 days ago)
		self.assertAlmostEqual(k["aged_stock_90d"]["stock_value"], 2500.0, places=2)
		self.assertEqual(k["aged_stock_90d"]["sku_count"], 1)

		# Stock Health Exceptions: 1 below reorder bin (wh_b1 has 5 < 10)
		self.assertEqual(k["stock_health"]["below_reorder_bins"], 1)
		self.assertEqual(res["exceptions"][0]["exception_type"], "below_reorder")
		self.assertEqual(res["exceptions"][0]["warehouse"], self.wh_b1)

		# Fast Movers & Slow Movers
		self.assertEqual(res["fast_movers"][0]["item_code"], self.item_code)
		self.assertAlmostEqual(res["fast_movers"][0]["qty_sold"], 4.0, places=2)
		self.assertAlmostEqual(res["fast_movers"][0]["net_sales"], 720.0, places=2)
		self.assertIsNotNone(res["fast_movers"][0]["days_of_cover"])

		slow_codes = [r["item_code"] for r in res["slow_movers"]]
		self.assertIn(self.slow_item_code, slow_codes)
		slow_rec = next(r for r in res["slow_movers"] if r["item_code"] == self.slow_item_code)
		self.assertGreaterEqual(slow_rec["days_idle"], 100)

		# Schema-backed POS-Linked filter includes wh_a1, excludes non-POS wh_a2 & wh_b1, and totals 1,600
		res_pos = get_inventory_and_warehouses(
			company=TEST_COMPANY,
			from_date=period_start,
			to_date=ref_today,
			pos_scope="pos_linked",
		)
		pos_wh_names = {r["warehouse"] for r in res_pos["warehouse_matrix"]}
		self.assertIn(self.wh_a1, pos_wh_names)
		self.assertNotIn(self.wh_a2, pos_wh_names)
		self.assertNotIn(self.wh_b1, pos_wh_names)
		self.assertTrue(all(r["is_pos_linked"] for r in res_pos["warehouse_matrix"]))
		self.assertAlmostEqual(res_pos["kpis"]["total_valuation"]["current"], 1600.0, places=2)

		# Schema-backed Warehouse Type filter ('Transit') includes wh_a2, excludes wh_a1 & wh_b1, and totals 2,500
		res_transit = get_inventory_and_warehouses(
			company=TEST_COMPANY,
			from_date=period_start,
			to_date=ref_today,
			warehouse_type="Transit",
		)
		transit_wh_names = {r["warehouse"] for r in res_transit["warehouse_matrix"]}
		self.assertIn(self.wh_a2, transit_wh_names)
		self.assertNotIn(self.wh_a1, transit_wh_names)
		self.assertNotIn(self.wh_b1, transit_wh_names)
		self.assertTrue(all(r["warehouse_type"] == "Transit" for r in res_transit["warehouse_matrix"]))
		self.assertAlmostEqual(res_transit["kpis"]["total_valuation"]["current"], 2500.0, places=2)

	def test_08_inventory_warehouses_per_tab_and_branch_permission_isolation(self):
		from frappe.utils import today

		ref_today = today()
		for wh, qty, rate in ((self.wh_a1, 10, 100.0), (self.wh_b1, 8, 500.0)):
			se = frappe.get_doc(
				{
					"doctype": "Stock Entry",
					"stock_entry_type": "Material Receipt",
					"company": TEST_COMPANY,
					"posting_date": ref_today,
					"items": [
						{
							"item_code": self.item_code,
							"t_warehouse": wh,
							"qty": qty,
							"basic_rate": rate,
							"cost_center": COST_CENTER,
							"expense_account": STOCK_ADJ_ACC,
						}
					],
				}
			)
			se.insert(ignore_permissions=True)
			se.submit()

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Inventory & Warehouses",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				}
			],
		)
		access_doc.save(ignore_permissions=True)

		# User assigned ONLY Inventory & Warehouses + Branch A User Permission
		frappe.set_user(USER_FINANCE_BRANCH_A)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ["inventory_warehouses"])

		# Blocked from Overview & P&L tabs
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_pnl_and_expenses(company=TEST_COMPANY)

		# Allowed on Inventory & Warehouses — sees ONLY Branch A stock (1,000), never Branch B's (4,000)
		res = get_inventory_and_warehouses(company=TEST_COMPANY, preset="mtd")
		self.assertAlmostEqual(res["kpis"]["total_valuation"]["current"], 1000.0, places=2)
		wh_names = {r["warehouse"] for r in res["warehouse_matrix"]}
		self.assertIn(self.wh_a1, wh_names)
		self.assertNotIn(self.wh_b1, wh_names)

		# Blocked from querying Branch B explicitly
		with self.assertRaises(frappe.PermissionError):
			get_inventory_and_warehouses(company=TEST_COMPANY, preset="mtd", branches=[BRANCH_B])

	def _ensure_inr_customer_and_pos_setup(self, pos_name: str, wh: str, branch: str) -> tuple[str, str]:
		"""Ensure INR Customer, INR Price List, Mode of Payment Cash, POS Profile, and open POS shift."""
		cust_name = "_Test CEO Sales INR Customer"
		if not frappe.db.exists("Customer", cust_name):
			leaf_cg = frappe.db.get_value("Customer Group", {"is_group": 0}, "name") or "Individual"
			leaf_terr = frappe.db.get_value("Territory", {"is_group": 0}, "name") or "Rest Of The World"
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": cust_name,
					"customer_type": "Individual",
					"customer_group": leaf_cg,
					"territory": leaf_terr,
					"default_currency": "INR",
				}
			).insert(ignore_permissions=True)

		pl_name = "_Test CEO INR Selling"
		if not frappe.db.exists("Price List", pl_name):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": pl_name,
					"currency": "INR",
					"selling": 1,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

		if not frappe.db.exists("Mode of Payment", "Cash"):
			frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": "Cash", "type": "Cash"}).insert(
				ignore_permissions=True
			)

		if not frappe.db.exists("POS Profile", pos_name):
			frappe.get_doc(
				{
					"doctype": "POS Profile",
					"name": pos_name,
					"company": TEST_COMPANY,
					"currency": "INR",
					"selling_price_list": pl_name,
					"warehouse": wh,
					"branch": branch,
					"income_account": SALES_ACC,
					"expense_account": COGS_ACC,
					"cost_center": COST_CENTER,
					"write_off_account": ADMIN_EXP_ACC,
					"write_off_cost_center": COST_CENTER,
					"payments": [{"mode_of_payment": "Cash", "default": 1}],
				}
			).insert(ignore_permissions=True)

		# Ensure open POS Opening Entry for Administrator on this POS Profile
		poe = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"company": TEST_COMPANY,
				"pos_profile": pos_name,
				"user": "Administrator",
				"period_start_date": "2026-07-01 08:00:00",
				"balance_details": [{"mode_of_payment": "Cash", "opening_amount": 0}],
			}
		)
		poe.insert(ignore_permissions=True)
		poe.submit()
		return cust_name, pl_name

	def test_09_branch_sales_pos_non_double_counted_channels_heatmap_payments_and_rankings(self):
		pos_name = "_Test CEO Sales POS Alpha"
		cust_name, pl_name = self._ensure_inr_customer_and_pos_setup(pos_name, self.wh_a1, BRANCH_A)

		# Ensure stock exists in wh_a1 so POS Invoice submission succeeds cleanly
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Receipt",
				"company": TEST_COMPANY,
				"set_posting_time": 1,
				"posting_date": "2026-07-01",
				"items": [
					{
						"item_code": self.item_code,
						"t_warehouse": self.wh_a1,
						"qty": 50,
						"basic_rate": 50.0,
						"cost_center": COST_CENTER,
						"expense_account": STOCK_ADJ_ACC,
					}
				],
			}
		)
		se.insert(ignore_permissions=True)
		se.submit()

		# 1. POS Invoice Sale on Branch A at 14:15: 5 units @ 200 = 1,000 paid Cash
		pi_sale = frappe.get_doc(
			{
				"doctype": "POS Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": pl_name,
				"is_pos": 1,
				"pos_profile": pos_name,
				"branch": BRANCH_A,
				"set_posting_time": 1,
				"posting_date": "2026-07-10",
				"posting_time": "14:15:00",
				"debit_to": "Debtors - TCP1",
				"paid_amount": 1000.0,
				"items": [
					{
						"item_code": self.item_code,
						"qty": 5,
						"rate": 200.0,
						"warehouse": self.wh_a1,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
				"payments": [{"mode_of_payment": "Cash", "amount": 1000.0}],
			}
		)
		pi_sale.insert(ignore_permissions=True)
		pi_sale.submit()

		# 2. POS Invoice Return on Branch A at 15:10: -1 unit @ 200 = -200 Cash refund
		pi_ret = frappe.get_doc(
			{
				"doctype": "POS Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": pl_name,
				"is_pos": 1,
				"pos_profile": pos_name,
				"branch": BRANCH_A,
				"is_return": 1,
				"return_against": pi_sale.name,
				"set_posting_time": 1,
				"posting_date": "2026-07-10",
				"posting_time": "15:10:00",
				"debit_to": "Debtors - TCP1",
				"paid_amount": -200.0,
				"items": [
					{
						"item_code": self.item_code,
						"qty": -1,
						"rate": 200.0,
						"warehouse": self.wh_a1,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
				"payments": [{"mode_of_payment": "Cash", "amount": -200.0}],
			}
		)
		pi_ret.insert(ignore_permissions=True)
		pi_ret.submit()

		# 3. Simulate consolidated POS Sales Invoice (is_consolidated = 1) — MUST NOT be double-counted!
		si_cons = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": pl_name,
				"is_pos": 1,
				"pos_profile": pos_name,
				"branch": BRANCH_A,
				"set_posting_time": 1,
				"posting_date": "2026-07-10",
				"posting_time": "14:15:00",
				"update_stock": 0,
				"debit_to": "Debtors - TCP1",
				"items": [
					{
						"item_code": self.item_code,
						"qty": 5,
						"rate": 200.0,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
				"payments": [{"mode_of_payment": "Cash", "amount": 1000.0}],
			}
		)
		si_cons.insert(ignore_permissions=True)
		si_cons.submit()
		si_cons.db_set("is_consolidated", 1)

		# 4. Direct / B2B Sales Invoice on Branch B at 10:30: 10 units @ 250 = 2,500 on Credit (Receivable)
		si_b2b = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": pl_name,
				"is_pos": 0,
				"is_consolidated": 0,
				"branch": BRANCH_B,
				"set_posting_time": 1,
				"posting_date": "2026-07-10",
				"posting_time": "10:30:00",
				"update_stock": 0,
				"debit_to": "Debtors - TCP1",
				"items": [
					{
						"item_code": self.item_code,
						"qty": 10,
						"rate": 250.0,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_B,
					}
				],
			}
		)
		si_b2b.insert(ignore_permissions=True)
		si_b2b.submit()

		# Verify Consolidated View (All Channels): zero double-counting of si_cons!
		res = get_branch_sales_and_pos(
			company=TEST_COMPANY,
			from_date="2026-07-01",
			to_date="2026-07-31",
		)
		k = res["kpis"]
		self.assertAlmostEqual(k["net_sales"]["gross_sales"], 3500.0, places=2)  # 1,000 + 2,500
		self.assertAlmostEqual(k["net_sales"]["current"], 3300.0, places=2)  # 3,500 - 200
		self.assertEqual(k["sales_bills"]["current"], 2)  # 1 POS + 1 Direct
		self.assertEqual(k["sales_bills"]["pos_bills"], 1)
		self.assertEqual(k["sales_bills"]["direct_bills"], 1)
		self.assertEqual(k["return_rate"]["return_bills"], 1)
		self.assertAlmostEqual(k["return_rate"]["return_value"], 200.0, places=2)
		self.assertAlmostEqual(k["avg_ticket"]["current"], 1750.0, places=2)  # 3,500 / 2

		# Branch Ranking: #1 Branch B (2,500), #2 Branch A (800)
		br_rank = res["branch_ranking"]
		self.assertEqual(br_rank[0]["branch_key"], BRANCH_B)
		self.assertAlmostEqual(br_rank[0]["net_sales"], 2500.0, places=2)
		self.assertEqual(br_rank[1]["branch_key"], BRANCH_A)
		self.assertAlmostEqual(br_rank[1]["net_sales"], 800.0, places=2)

		# Payment Mix includes Cash (800 net) + On Account (Credit) (2,500)
		pay_map = {p["mode_of_payment"]: p for p in res["payment_mix"]}
		self.assertIn("Cash", pay_map)
		self.assertAlmostEqual(pay_map["Cash"]["net_amount"], 800.0, places=2)
		self.assertIn("On Account (Credit)", pay_map)
		self.assertAlmostEqual(pay_map["On Account (Credit)"]["net_amount"], 2500.0, places=2)

		# Heatmap Peak Slot = 10:00 (2,500 B2B invoice), and hour 14 also present (1,000 POS invoice)
		hm = res["heatmap"]
		self.assertEqual(hm["peak_slot"]["hour"], "10:00")
		self.assertAlmostEqual(hm["peak_slot"]["gross_sales"], 2500.0, places=2)
		heat_hours = {cell[0] for cell in hm["sales_cells"] if cell[2] > 0}
		self.assertIn(14, heat_hours)
		self.assertIn(10, heat_hours)

		# Cashiers, Customers & Item Groups populated cleanly
		self.assertTrue(any(c["user"] == "Administrator" for c in res["cashiers"]))
		self.assertEqual(res["top_customers"][0]["customer"], cust_name)
		self.assertAlmostEqual(res["top_customers"][0]["net_sales"], 3300.0, places=2)
		self.assertTrue(len(res["item_groups"]) >= 1)

		# Channel Filter: POS only -> 800 net; Direct only -> 2,500 net
		res_pos = get_branch_sales_and_pos(
			company=TEST_COMPANY, from_date="2026-07-01", to_date="2026-07-31", channel="pos"
		)
		self.assertAlmostEqual(res_pos["kpis"]["net_sales"]["current"], 800.0, places=2)
		self.assertEqual(res_pos["kpis"]["sales_bills"]["current"], 1)

		res_dir = get_branch_sales_and_pos(
			company=TEST_COMPANY, from_date="2026-07-01", to_date="2026-07-31", channel="direct"
		)
		self.assertAlmostEqual(res_dir["kpis"]["net_sales"]["current"], 2500.0, places=2)
		self.assertEqual(res_dir["kpis"]["sales_bills"]["current"], 1)

		# POS Profile Filter -> 800 net strictly on pos_name
		res_pp = get_branch_sales_and_pos(
			company=TEST_COMPANY, from_date="2026-07-01", to_date="2026-07-31", pos_profile=pos_name
		)
		self.assertAlmostEqual(res_pp["kpis"]["net_sales"]["current"], 800.0, places=2)

	def test_10_branch_sales_pos_per_tab_and_branch_permission_isolation(self):
		cust_name, pl_name = self._ensure_inr_customer_and_pos_setup(
			"_Test CEO Sales POS Iso", self.wh_a1, BRANCH_A
		)
		for br, rate in ((BRANCH_A, 1200.0), (BRANCH_B, 4800.0)):
			si = frappe.get_doc(
				{
					"doctype": "Sales Invoice",
					"company": TEST_COMPANY,
					"customer": cust_name,
					"currency": "INR",
					"conversion_rate": 1,
					"selling_price_list": pl_name,
					"is_pos": 0,
					"is_consolidated": 0,
					"branch": br,
					"set_posting_time": 1,
					"posting_date": "2026-07-12",
					"update_stock": 0,
					"debit_to": "Debtors - TCP1",
					"items": [
						{
							"item_code": self.item_code,
							"qty": 1,
							"rate": rate,
							"income_account": SALES_ACC,
							"expense_account": COGS_ACC,
							"cost_center": COST_CENTER,
							"branch": br,
						}
					],
				}
			)
			si.insert(ignore_permissions=True)
			si.submit()

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Branch Sales & POS",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				}
			],
		)
		access_doc.save(ignore_permissions=True)

		# User assigned ONLY Branch Sales & POS + Branch A User Permission
		frappe.set_user(USER_FINANCE_BRANCH_A)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ["branch_sales_pos"])

		# Blocked from Overview, P&L, and Inventory tabs
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_pnl_and_expenses(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_inventory_and_warehouses(company=TEST_COMPANY)

		# Allowed on Branch Sales & POS — sees ONLY Branch A's 1,200 (never Branch B's 4,800)
		res = get_branch_sales_and_pos(
			company=TEST_COMPANY, from_date="2026-07-01", to_date="2026-07-31"
		)
		self.assertAlmostEqual(res["kpis"]["net_sales"]["current"], 1200.0, places=2)
		self.assertEqual([r["branch_key"] for r in res["branch_ranking"]], [BRANCH_A])

		# Explicitly querying Branch B is blocked
		with self.assertRaises(frappe.PermissionError):
			get_branch_sales_and_pos(
				company=TEST_COMPANY,
				from_date="2026-07-01",
				to_date="2026-07-31",
				branches=[BRANCH_B],
			)

	def test_11_cash_treasury_liquidity_multicurrency_cashflow_and_arap_aging(self):
		from frappe.utils import add_days, today

		ref_today = today()
		open_dt = str(add_days(ref_today, -40))
		period_start = str(add_days(ref_today, -15))
		mid_dt = str(add_days(ref_today, -5))
		ar_due = str(add_days(ref_today, -45))  # 45 days overdue -> 31-60 Days bucket (index 2)
		ap_due = str(add_days(ref_today, -100))  # 100 days overdue -> 90+ Days bucket (index 4)

		# Create a real USD Cash Safe account under Cash In Hand on TEST_COMPANY
		cash_parent = frappe.db.get_value("Account", CASH_ACC_A, "parent_account")
		usd_safe = frappe.db.get_value(
			"Account",
			{"company": TEST_COMPANY, "account_name": "_Test CEO Safe USD"},
			"name",
		)
		if not usd_safe:
			acc_doc = frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "_Test CEO Safe USD",
					"parent_account": cash_parent,
					"company": TEST_COMPANY,
					"account_type": "Cash",
					"account_currency": "USD",
					"is_group": 0,
				}
			)
			acc_doc.insert(ignore_permissions=True)
			usd_safe = acc_doc.name

		bank_acc = "_Test Bank - TCP1"

		# 1. Opening balances prior to period_start: INR Cash = 10,000, Bank = 25,000
		_make_je(
			TEST_COMPANY,
			open_dt,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 10000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": bank_acc, "debit_in_account_currency": 25000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 35000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# 2. Period movements: Cash inflow +8,000, Bank outflow -5,000
		_make_je(
			TEST_COMPANY,
			mid_dt,
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 8000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 8000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			mid_dt,
			[
				{"account": ADMIN_EXP_ACC, "debit_in_account_currency": 5000, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": bank_acc, "credit_in_account_currency": 5000, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)

		# 3. Multi-currency USD Safe inflow: $100 USD @ 80 INR = 8,000 INR
		je_usd = frappe.get_doc(
			{
				"doctype": "Journal Entry",
				"company": TEST_COMPANY,
				"posting_date": mid_dt,
				"multi_currency": 1,
				"accounts": [
					{
						"account": usd_safe,
						"account_currency": "USD",
						"exchange_rate": 80.0,
						"debit_in_account_currency": 100.0,
						"debit": 8000.0,
						"branch": BRANCH_A,
						"cost_center": COST_CENTER,
					},
					{
						"account": SALES_ACC,
						"account_currency": "INR",
						"exchange_rate": 1.0,
						"credit_in_account_currency": 8000.0,
						"credit": 8000.0,
						"branch": BRANCH_A,
						"cost_center": COST_CENTER,
					},
				],
			}
		)
		je_usd.insert(ignore_permissions=True)
		je_usd.submit()

		# 4. Unpaid Overdue Sales Invoice (AR = 1,500, 45d overdue -> 31-60d bucket)
		cust_name, pl_name = self._ensure_inr_customer_and_pos_setup(
			"_Test CEO Treasury POS", self.wh_a1, BRANCH_A
		)
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": TEST_COMPANY,
				"customer": cust_name,
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": pl_name,
				"is_pos": 0,
				"is_consolidated": 0,
				"branch": BRANCH_A,
				"set_posting_time": 1,
				"posting_date": ar_due,
				"due_date": ar_due,
				"update_stock": 0,
				"debit_to": "Debtors - TCP1",
				"items": [
					{
						"item_code": self.item_code,
						"qty": 1,
						"rate": 1500.0,
						"income_account": SALES_ACC,
						"expense_account": COGS_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
			}
		)
		si.insert(ignore_permissions=True)
		si.submit()

		# 5. Unpaid Overdue Purchase Invoice (AP = 2,200, 100d overdue -> 90+d bucket)
		supp_name = "_Test CEO Treasury INR Supplier"
		if not frappe.db.exists("Supplier", supp_name):
			leaf_sg = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name") or "All Supplier Groups"
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": supp_name,
					"supplier_group": leaf_sg,
					"default_currency": "INR",
				}
			).insert(ignore_permissions=True)

		buy_pl = "_Test CEO INR Buying"
		if not frappe.db.exists("Price List", buy_pl):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": buy_pl,
					"currency": "INR",
					"buying": 1,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

		creditors_acc = frappe.db.get_value(
			"Account",
			{
				"company": TEST_COMPANY,
				"root_type": "Liability",
				"account_type": "Payable",
				"account_currency": "INR",
				"is_group": 0,
			},
			"name",
		)
		pi = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": TEST_COMPANY,
				"supplier": supp_name,
				"currency": "INR",
				"conversion_rate": 1,
				"buying_price_list": buy_pl,
				"branch": BRANCH_A,
				"set_posting_time": 1,
				"posting_date": ap_due,
				"due_date": ap_due,
				"update_stock": 0,
				"credit_to": creditors_acc,
				"items": [
					{
						"item_code": self.item_code,
						"qty": 1,
						"rate": 2200.0,
						"expense_account": ADMIN_EXP_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
			}
		)
		pi.insert(ignore_permissions=True)
		pi.submit()

		# Verify Full Treasury Snapshot
		res = get_cash_and_treasury(
			company=TEST_COMPANY,
			from_date=period_start,
			to_date=ref_today,
		)
		k = res["kpis"]
		# Opening = 35,000; Inflows = 8,000 + 8,000 = 16,000; Outflows = 5,000 -> Net = +11,000; Closing = 46,000
		self.assertAlmostEqual(k["total_liquidity"]["previous"], 35000.0, places=2)
		self.assertAlmostEqual(k["total_liquidity"]["current"], 46000.0, places=2)
		self.assertAlmostEqual(k["total_liquidity"]["cash_total"], 26000.0, places=2)  # 18,000 INR + 8,000 USD eq
		self.assertAlmostEqual(k["total_liquidity"]["bank_total"], 20000.0, places=2)  # 25,000 - 5,000
		self.assertAlmostEqual(k["net_cash_flow"]["current"], 11000.0, places=2)
		self.assertEqual(len(k["total_liquidity"]["sparkline"]), 14)
		self.assertAlmostEqual(k["total_liquidity"]["sparkline"][-1], 46000.0, places=2)

		# Multi-currency holding verification: USD = 100 native / 8,000 base
		curr_map = {c["currency"]: c for c in res["currency_holdings"]}
		self.assertIn("USD", curr_map)
		self.assertAlmostEqual(curr_map["USD"]["native_balance"], 100.0, places=2)
		self.assertAlmostEqual(curr_map["USD"]["base_balance"], 8000.0, places=2)

		# Account Type Filter: Bank Only = 20,000
		res_bank = get_cash_and_treasury(
			company=TEST_COMPANY, from_date=period_start, to_date=ref_today, account_type="Bank"
		)
		self.assertAlmostEqual(res_bank["kpis"]["total_liquidity"]["current"], 20000.0, places=2)

		# Account Currency Filter: USD Only = 8,000 base / 100 native
		res_usd = get_cash_and_treasury(
			company=TEST_COMPANY, from_date=period_start, to_date=ref_today, account_currency="USD"
		)
		self.assertAlmostEqual(res_usd["kpis"]["total_liquidity"]["current"], 8000.0, places=2)
		self.assertAlmostEqual(res_usd["currency_holdings"][0]["native_balance"], 100.0, places=2)

		# AR / AP Aging verification
		ag = res["aging_chart"]
		self.assertAlmostEqual(ag["ar_values"][2], 1500.0, places=2)  # 31-60 Days
		self.assertAlmostEqual(ag["ap_values"][4], 2200.0, places=2)  # 90+ Days
		self.assertEqual(res["top_receivables"][0]["party"], cust_name)
		self.assertGreaterEqual(res["top_receivables"][0]["max_overdue_days"], 45)
		self.assertEqual(res["top_payables"][0]["party"], supp_name)
		self.assertGreaterEqual(res["top_payables"][0]["max_overdue_days"], 100)

	def test_12_cash_treasury_per_tab_and_branch_permission_isolation(self):
		_make_je(
			TEST_COMPANY,
			"2026-08-10",
			[
				{"account": CASH_ACC_A, "debit_in_account_currency": 4500, "branch": BRANCH_A, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 4500, "branch": BRANCH_A, "cost_center": COST_CENTER},
			],
		)
		_make_je(
			TEST_COMPANY,
			"2026-08-10",
			[
				{"account": CASH_ACC_B, "debit_in_account_currency": 9900, "branch": BRANCH_B, "cost_center": COST_CENTER},
				{"account": SALES_ACC, "credit_in_account_currency": 9900, "branch": BRANCH_B, "cost_center": COST_CENTER},
			],
		)

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Cash & Treasury",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				}
			],
		)
		access_doc.save(ignore_permissions=True)

		# User granted ONLY Cash & Treasury + Branch A User Permission
		frappe.set_user(USER_FINANCE_BRANCH_A)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ["cash_treasury"])

		# Blocked from all other tabs
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_pnl_and_expenses(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_inventory_and_warehouses(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_branch_sales_and_pos(company=TEST_COMPANY)

		# Allowed on Cash & Treasury — sees ONLY Branch A's 4,500 (never Branch B's 9,900)
		res = get_cash_and_treasury(
			company=TEST_COMPANY, from_date="2026-08-01", to_date="2026-08-31"
		)
		self.assertAlmostEqual(res["kpis"]["total_liquidity"]["current"], 4500.0, places=2)

		# Explicitly requesting Branch B is blocked
		with self.assertRaises(frappe.PermissionError):
			get_cash_and_treasury(
				company=TEST_COMPANY,
				from_date="2026-08-01",
				to_date="2026-08-31",
				branches=[BRANCH_B],
			)

	def _ensure_inr_buying_masters(self) -> tuple[str, str, str]:
		supp_name = "_Test CEO Proc INR Supplier"
		if not frappe.db.exists("Supplier", supp_name):
			leaf_sg = frappe.db.get_value("Supplier Group", {"is_group": 0}, "name") or "All Supplier Groups"
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": supp_name,
					"supplier_group": leaf_sg,
					"default_currency": "INR",
				}
			).insert(ignore_permissions=True)

		buy_pl = "_Test CEO INR Buying"
		if not frappe.db.exists("Price List", buy_pl):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": buy_pl,
					"currency": "INR",
					"buying": 1,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

		creditors_acc = frappe.db.get_value(
			"Account",
			{
				"company": TEST_COMPANY,
				"root_type": "Liability",
				"account_type": "Payable",
				"account_currency": "INR",
				"is_group": 0,
			},
			"name",
		)
		return supp_name, buy_pl, creditors_acc

	def test_13_procurement_workforce_spend_cargo_po_mr_and_hrms(self):
		from frappe.utils import add_days, today

		ref_today = today()
		period_start = str(add_days(ref_today, -15))
		po_tx_dt = str(add_days(ref_today, -10))
		po_due_dt = str(add_days(ref_today, -3))  # 3 days delayed!

		supp_name, buy_pl, creditors_acc = self._ensure_inr_buying_masters()

		# 1. Submitted Purchase Invoice (3,200 INR on Branch A)
		pi = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": TEST_COMPANY,
				"supplier": supp_name,
				"currency": "INR",
				"conversion_rate": 1,
				"buying_price_list": buy_pl,
				"branch": BRANCH_A,
				"set_posting_time": 1,
				"posting_date": str(add_days(ref_today, -2)),
				"update_stock": 0,
				"credit_to": creditors_acc,
				"items": [
					{
						"item_code": self.item_code,
						"qty": 4,
						"rate": 800.0,
						"expense_account": ADMIN_EXP_ACC,
						"cost_center": COST_CENTER,
						"branch": BRANCH_A,
					}
				],
			}
		)
		pi.insert(ignore_permissions=True)
		pi.submit()

		# 2. Submitted Open Delayed Purchase Order (5,000 INR on Branch A + Cargo fields if present)
		po_dict = {
			"doctype": "Purchase Order",
			"company": TEST_COMPANY,
			"supplier": supp_name,
			"currency": "INR",
			"conversion_rate": 1,
			"buying_price_list": buy_pl,
			"branch": BRANCH_A,
			"transaction_date": po_tx_dt,
			"schedule_date": po_due_dt,
			"items": [
				{
					"item_code": self.item_code,
					"qty": 10,
					"rate": 500.0,
					"schedule_date": po_due_dt,
					"warehouse": self.wh_a1,
					"cost_center": COST_CENTER,
					"branch": BRANCH_A,
				}
			],
		}
		has_cargo = frappe.db.has_column("Purchase Order", "cargo_company")
		if has_cargo:
			po_dict["cargo_company"] = "Kabul Express Cargo"
			po_dict["cargo_tracking_number"] = "KEC-99812"
			po_dict["expected_arrival_date"] = po_due_dt

		po = frappe.get_doc(po_dict)
		po.insert(ignore_permissions=True)
		po.submit()

		# 3. Submitted Open Material Request (Material Transfer to wh_a1 on Branch A)
		mr_dict = {
			"doctype": "Material Request",
			"company": TEST_COMPANY,
			"material_request_type": "Material Transfer",
			"transaction_date": str(add_days(ref_today, -2)),
			"schedule_date": str(add_days(ref_today, 4)),
			"set_warehouse": self.wh_a1,
			"items": [
				{
					"item_code": self.item_code,
					"qty": 5,
					"schedule_date": str(add_days(ref_today, 4)),
					"warehouse": self.wh_a1,
				}
			],
		}
		if frappe.db.has_column("Material Request", "branch"):
			mr_dict["branch"] = BRANCH_A
		mr = frappe.get_doc(mr_dict)
		mr.insert(ignore_permissions=True)
		mr.submit()

		# 4. HRMS Active Employee + Present Attendance on Branch A (if HRMS tables installed)
		emp_created = False
		if frappe.db.table_exists("Employee") and frappe.db.table_exists("Attendance"):
			gender = frappe.db.get_value("Gender", {}, "name") or "Male"
			emp = frappe.get_doc(
				{
					"doctype": "Employee",
					"employee_number": "CEO-TEST-EMP-001",
					"first_name": "CEO Test Staff",
					"company": TEST_COMPANY,
					"gender": gender,
					"date_of_birth": "1992-05-01",
					"date_of_joining": "2024-01-01",
					"status": "Active",
					"branch": BRANCH_A,
				}
			)
			emp.insert(ignore_permissions=True)
			att = frappe.get_doc(
				{
					"doctype": "Attendance",
					"employee": emp.name,
					"company": TEST_COMPANY,
					"attendance_date": str(add_days(ref_today, -1)),
					"status": "Present",
				}
			)
			att.insert(ignore_permissions=True)
			att.submit()
			emp_created = True

		res = get_procurement_and_workforce(
			company=TEST_COMPANY,
			from_date=period_start,
			to_date=ref_today,
		)
		k = res["kpis"]
		self.assertAlmostEqual(k["purchase_spend"]["current"], 3200.0, places=2)
		self.assertEqual(k["purchase_spend"]["bill_count"], 1)
		self.assertEqual(len(k["purchase_spend"]["sparkline"]), 14)
		self.assertEqual(res["top_suppliers"][0]["supplier"], supp_name)
		self.assertAlmostEqual(res["top_suppliers"][0]["net_spend"], 3200.0, places=2)

		# Open PO pipeline & delayed check
		self.assertGreaterEqual(k["open_po_pipeline"]["open_po_count"], 1)
		self.assertGreaterEqual(k["open_po_pipeline"]["delayed_count"], 1)
		po_rec = next((r for r in res["open_pos"] if r["name"] == po.name), None)
		self.assertIsNotNone(po_rec)
		self.assertTrue(po_rec["is_delayed"])
		self.assertAlmostEqual(po_rec["pending_receipt_value"], 5000.0, places=2)
		if has_cargo:
			self.assertTrue(po_rec["has_cargo"])
			self.assertEqual(po_rec["cargo_company"], "Kabul Express Cargo")

		# Pending Material Request Transfer check
		self.assertTrue(any(r["name"] == mr.name and r["request_type"] == "Material Transfer" for r in res["pending_mrs"]))

		# HRMS Workforce & Attendance check
		if emp_created:
			self.assertGreaterEqual(k["active_workforce"]["active_employees"], 1)
			self.assertAlmostEqual(k["active_workforce"]["attendance_rate_pct"], 100.0, places=1)
			self.assertTrue(any(b["branch_key"] == BRANCH_A and b["headcount"] >= 1 for b in res["workforce"]["branch_summary"]))

	def test_14_procurement_workforce_per_tab_and_branch_permission_isolation(self):
		from frappe.utils import today

		ref_today = today()
		supp_name, buy_pl, creditors_acc = self._ensure_inr_buying_masters()

		for br, rate in ((BRANCH_A, 2100.0), (BRANCH_B, 7900.0)):
			pi = frappe.get_doc(
				{
					"doctype": "Purchase Invoice",
					"company": TEST_COMPANY,
					"supplier": supp_name,
					"currency": "INR",
					"conversion_rate": 1,
					"buying_price_list": buy_pl,
					"branch": br,
					"set_posting_time": 1,
					"posting_date": ref_today,
					"update_stock": 0,
					"credit_to": creditors_acc,
					"items": [
						{
							"item_code": self.item_code,
							"qty": 1,
							"rate": rate,
							"expense_account": ADMIN_EXP_ACC,
							"cost_center": COST_CENTER,
							"branch": br,
						}
					],
				}
			)
			pi.insert(ignore_permissions=True)
			pi.submit()

		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [{"role": "System Manager"}, {"role": "Accounts User"}],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Procurement & Workforce",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				}
			],
		)
		access_doc.save(ignore_permissions=True)

		# User granted ONLY Procurement & Workforce + Branch A User Permission
		frappe.set_user(USER_FINANCE_BRANCH_A)
		ctx = get_command_center_context(company=TEST_COMPANY)
		self.assertEqual([t["key"] for t in ctx["allowed_tabs"]], ["procurement_workforce"])

		# Blocked from Dashboards 1-5
		with self.assertRaises(frappe.PermissionError):
			get_executive_overview(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_pnl_and_expenses(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_inventory_and_warehouses(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_branch_sales_and_pos(company=TEST_COMPANY)
		with self.assertRaises(frappe.PermissionError):
			get_cash_and_treasury(company=TEST_COMPANY)

		# Allowed on Procurement & Workforce — sees ONLY Branch A's 2,100 (never Branch B's 7,900)
		res = get_procurement_and_workforce(company=TEST_COMPANY, preset="mtd")
		self.assertAlmostEqual(res["kpis"]["purchase_spend"]["current"], 2100.0, places=2)
		self.assertIsNone(res["sync_health"])  # Admin-only read-only sync chip hidden from non-admins

		# Explicitly querying Branch B raises PermissionError
		with self.assertRaises(frappe.PermissionError):
			get_procurement_and_workforce(company=TEST_COMPANY, preset="mtd", branches=[BRANCH_B])

	def test_15_sidebar_bootinfo_permission_visibility_and_sub_tabs(self):
		# 1. System Manager gets full sidebar access with all 6 sub-tabs
		frappe.set_user(USER_SYS_MGR)
		boot_admin = frappe._dict()
		extend_bootinfo(boot_admin)
		cfg = boot_admin["ceo_command_center"]
		self.assertTrue(cfg["can_access"])
		self.assertTrue(cfg["is_admin"])
		self.assertEqual([t["key"] for t in cfg["allowed_tabs"]], ALL_TAB_KEYS)
		self.assertEqual(cfg["default_tab"], "executive_overview")
		self.assertTrue(all(t.get("icon") for t in cfg["allowed_tabs"]))

		# 2. Unauthorized user (no Page Role) gets can_access=False & ZERO error popup messages
		frappe.clear_messages()
		frappe.set_user(USER_NO_TABS)
		boot_denied = frappe._dict()
		extend_bootinfo(boot_denied)
		self.assertFalse(boot_denied["ceo_command_center"]["can_access"])
		self.assertEqual(boot_denied["ceo_command_center"]["allowed_tabs"], [])
		self.assertEqual(frappe.local.message_log, [])

		# 3. Grant Layer 1 Page Role to Accounts Manager, Purchase User, Accounts User
		#    but configure Layer 2 tabs ONLY for Purchase User & USER_FINANCE_BRANCH_A
		frappe.set_user("Administrator")
		frappe.get_doc(
			{
				"doctype": "Custom Role",
				"page": PAGE_NAME,
				"roles": [
					{"role": "System Manager"},
					{"role": "Accounts Manager"},
					{"role": "Purchase User"},
					{"role": "Accounts User"},
				],
			}
		).insert(ignore_permissions=True)
		access_doc = frappe.get_single("CEO Dashboard Access")
		access_doc.set(
			"tab_permissions",
			[
				{
					"tab": "Procurement & Workforce",
					"assign_by": "Role",
					"role": "Purchase User",
					"enabled": 1,
				},
				{
					"tab": "Profit, Loss & Expenses",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				},
				{
					"tab": "Cash & Treasury",
					"assign_by": "User",
					"user": USER_FINANCE_BRANCH_A,
					"enabled": 1,
				},
			],
		)
		access_doc.save(ignore_permissions=True)

		# 3a. USER_NO_TABS (Accounts Manager: has Layer 1 role, 0 Layer 2 tabs) -> STILL hidden in sidebar!
		frappe.set_user(USER_NO_TABS)
		boot_zero = frappe._dict()
		extend_bootinfo(boot_zero)
		self.assertFalse(boot_zero["ceo_command_center"]["can_access"])
		self.assertEqual(boot_zero["ceo_command_center"]["allowed_tabs"], [])

		# 3b. Procurement Officer sees ONLY Procurement & HR sub-link in sidebar
		frappe.set_user(USER_PROCUREMENT)
		boot_proc = frappe._dict()
		extend_bootinfo(boot_proc)
		p_cfg = boot_proc["ceo_command_center"]
		self.assertTrue(p_cfg["can_access"])
		self.assertFalse(p_cfg["is_admin"])
		self.assertEqual(p_cfg["default_tab"], "procurement_workforce")
		self.assertEqual([t["key"] for t in p_cfg["allowed_tabs"]], ["procurement_workforce"])

		# 3c. Finance user sees ONLY P&L & Expenses and Cash & Treasury sub-links in sidebar
		frappe.set_user(USER_FINANCE_BRANCH_A)
		boot_fin = frappe._dict()
		extend_bootinfo(boot_fin)
		f_cfg = boot_fin["ceo_command_center"]
		self.assertTrue(f_cfg["can_access"])
		self.assertEqual(f_cfg["default_tab"], "pnl_expenses")
		self.assertEqual([t["key"] for t in f_cfg["allowed_tabs"]], ["pnl_expenses", "cash_treasury"])






