import io
from datetime import datetime

import frappe
from frappe.tests.utils import FrappeTestCase
from openpyxl import load_workbook

from jahan_kodak.api.pos_closing_summary import (
	PAGE_NAME,
	export_closing_summary_excel,
	get_closing_summary,
	get_filter_context,
)
from jahan_kodak.api.pos_closing_summary_excel import (
	build_closing_summary_xlsx,
	sanitize_excel_text,
)


class TestPOSClosingSummary(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._orig_response = dict(frappe.response)
		self._restored_user_branches: dict[str, object] = {}
		self._restored_wh_branches: dict[str, object] = {}
		self._created_custom_roles: list[str] = []
		self._created_docs: list[tuple[str, str]] = []
		self._orig_custom_role_backup = None

		# Snapshot any pre-existing Custom Role for this page
		existing_cr = frappe.db.get_value("Custom Role", {"page": PAGE_NAME}, "name")
		if existing_cr:
			cr_doc = frappe.get_doc("Custom Role", existing_cr)
			self._orig_custom_role_backup = [r.role for r in cr_doc.roles]

	def tearDown(self):
		frappe.set_user("Administrator")

		# Restore Custom Role state
		existing_cr = frappe.db.get_value("Custom Role", {"page": PAGE_NAME}, "name")
		if self._orig_custom_role_backup is not None and existing_cr:
			cr_doc = frappe.get_doc("Custom Role", existing_cr)
			cr_doc.set("roles", [{"role": r} for r in self._orig_custom_role_backup])
			cr_doc.save(ignore_permissions=True)
		elif self._orig_custom_role_backup is None and existing_cr:
			frappe.delete_doc("Custom Role", existing_cr, force=True, ignore_permissions=True)

		# Clean up temporary shift records in reverse order
		for dt, name in reversed(self._created_docs):
			if frappe.db.exists(dt, name):
				frappe.db.delete(dt, {"name": name})

		for wh_name, orig_b in self._restored_wh_branches.items():
			frappe.db.set_value("Warehouse", wh_name, "branch_id", orig_b, update_modified=False)

		for user_name, orig_b in self._restored_user_branches.items():
			frappe.db.set_value("User", user_name, "branch_id", orig_b, update_modified=False)

		frappe.response.clear()
		frappe.response.update(self._orig_response)
		frappe.set_user(self._orig_user)
		super().tearDown()

	def _set_user_branch(self, user_name: str, branch_id: str | None):
		if not frappe.db.has_column("User", "branch_id"):
			self.skipTest("User.branch_id column not installed")
		if user_name not in self._restored_user_branches:
			self._restored_user_branches[user_name] = frappe.db.get_value("User", user_name, "branch_id")
		frappe.db.set_value("User", user_name, "branch_id", branch_id, update_modified=False)

	def _set_warehouse_branch(self, warehouse_name: str, branch_id: str | None):
		if not frappe.db.has_column("Warehouse", "branch_id"):
			self.skipTest("Warehouse.branch_id column not installed")
		if warehouse_name not in self._restored_wh_branches:
			self._restored_wh_branches[warehouse_name] = frappe.db.get_value(
				"Warehouse", warehouse_name, "branch_id"
			)
		frappe.db.set_value("Warehouse", warehouse_name, "branch_id", branch_id, update_modified=False)

	def _ensure_role(self, role_name: str):
		if not frappe.db.exists("Role", role_name):
			frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": 1}).insert(
				ignore_permissions=True
			)

	def _ensure_user_with_roles(self, email: str, first_name: str, roles: list[str], branch_id: str | None):
		for r in roles:
			self._ensure_role(r)
		if not frappe.db.exists("User", email):
			doc = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": first_name,
					"user_type": "System User",
					"enabled": 1,
					"send_welcome_email": 0,
					"roles": [{"role": r} for r in roles],
				}
			)
			doc.insert(ignore_permissions=True)
		else:
			doc = frappe.get_doc("User", email)
			doc.enabled = 1
			doc.set("roles", [{"role": r} for r in roles])
			doc.save(ignore_permissions=True)
		self._set_user_branch(email, branch_id)
		return email

	def _set_page_custom_roles(self, roles: list[str]):
		existing = frappe.db.get_value("Custom Role", {"page": PAGE_NAME}, "name")
		if existing:
			cr = frappe.get_doc("Custom Role", existing)
			cr.set("roles", [{"role": r} for r in roles])
			cr.save(ignore_permissions=True)
		else:
			cr = frappe.get_doc(
				{
					"doctype": "Custom Role",
					"page": PAGE_NAME,
					"roles": [{"role": r} for r in roles],
				}
			)
			cr.insert(ignore_permissions=True)

	def _seed_synthetic_shifts(self) -> dict:
		"""Insert deterministic submitted POS Opening/Closing/Invoice rows for 2 branches on a test date."""
		profiles = frappe.get_all(
			"POS Profile",
			filters={"disabled": 0},
			fields=["name", "warehouse", "company"],
			limit=2,
			order_by="name asc",
		)
		if len(profiles) < 2:
			self.skipTest("At least 2 POS Profiles are required for multi-branch shift test")

		p_a, p_b = profiles[0], profiles[1]
		self._set_warehouse_branch(p_a["warehouse"], "BR-TEST-A")
		self._set_warehouse_branch(p_b["warehouse"], "BR-TEST-B")

		cashier_a = self._ensure_user_with_roles(
			"jk_pcs_cashier_a@example.com", "Cashier Alpha", ["Accounts User"], "BR-TEST-A"
		)
		cashier_b = self._ensure_user_with_roles(
			"jk_pcs_cashier_b@example.com", "Cashier Beta", ["Accounts User"], "BR-TEST-B"
		)

		test_date = "2026-06-15"
		prev_date = "2026-06-14"

		# 1. Closed shift on BR-TEST-A (2026-06-15): 2 sales (+300, +200 = +500), 1 return (-150) => Net 350
		poe_a = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"name": "JK-TEST-OPE-A1",
				"company": p_a["company"],
				"pos_profile": p_a["name"],
				"user": cashier_a,
				"period_start_date": datetime(2026, 6, 15, 9, 0, 0),
				"posting_date": test_date,
				"status": "Closed",
				"pos_closing_entry": "JK-TEST-CLO-A1",
				"docstatus": 1,
			}
		)
		poe_a.db_insert()
		self._created_docs.append(("POS Opening Entry", poe_a.name))

		pce_a = frappe.get_doc(
			{
				"doctype": "POS Closing Entry",
				"name": "JK-TEST-CLO-A1",
				"company": p_a["company"],
				"pos_profile": p_a["name"],
				"user": cashier_a,
				"pos_opening_entry": poe_a.name,
				"period_start_date": datetime(2026, 6, 15, 9, 0, 0),
				"period_end_date": datetime(2026, 6, 15, 17, 30, 0),
				"posting_date": test_date,
				"posting_time": "17:30:00",
				"grand_total": 350.0,
				"net_total": 350.0,
				"status": "Submitted",
				"docstatus": 1,
			}
		)
		pce_a.db_insert()
		self._created_docs.append(("POS Closing Entry", pce_a.name))

		refs_a = [
			("JK-TEST-INV-A1", 300.0, 0),
			("JK-TEST-INV-A2", 200.0, 0),
			("JK-TEST-INV-A3", -150.0, 1),
		]
		for idx, (inv_name, gt, is_ret) in enumerate(refs_a, start=1):
			ref = frappe.get_doc(
				{
					"doctype": "POS Invoice Reference",
					"name": f"JK-TEST-REF-A{idx}",
					"parent": pce_a.name,
					"parenttype": "POS Closing Entry",
					"parentfield": "pos_transactions",
					"idx": idx,
					"pos_invoice": inv_name,
					"posting_date": test_date,
					"customer": "Walk-in Customer",
					"grand_total": gt,
					"is_return": is_ret,
					"docstatus": 1,
				}
			)
			ref.db_insert()
			self._created_docs.append(("POS Invoice Reference", ref.name))

		# 2. Still-Open shift on BR-TEST-A (2026-06-15) with 1 live sale (+400) via custom_pos_opening_entry
		poe_a_open = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"name": "JK-TEST-OPE-A2",
				"company": p_a["company"],
				"pos_profile": p_a["name"],
				"user": cashier_a,
				"period_start_date": datetime(2026, 6, 15, 18, 0, 0),
				"posting_date": test_date,
				"status": "Open",
				"pos_closing_entry": "",
				"docstatus": 1,
			}
		)
		poe_a_open.db_insert()
		self._created_docs.append(("POS Opening Entry", poe_a_open.name))

		if frappe.db.has_column("POS Invoice", "custom_pos_opening_entry"):
			inv_open = frappe.get_doc(
				{
					"doctype": "POS Invoice",
					"name": "JK-TEST-INV-AOPEN1",
					"company": p_a["company"],
					"pos_profile": p_a["name"],
					"customer": "Walk-in Customer",
					"customer_name": "Walk-in Customer",
					"owner": cashier_a,
					"posting_date": test_date,
					"posting_time": "18:15:00",
					"grand_total": 400.0,
					"net_total": 400.0,
					"is_return": 0,
					"status": "Consolidated",
					"custom_pos_opening_entry": poe_a_open.name,
					"docstatus": 1,
				}
			)
			inv_open.db_insert()
			self._created_docs.append(("POS Invoice", inv_open.name))

		# 3. Closed shift on BR-TEST-B (2026-06-15): 1 sale (+1000), 1 return (-250) => Net 750
		poe_b = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"name": "JK-TEST-OPE-B1",
				"company": p_b["company"],
				"pos_profile": p_b["name"],
				"user": cashier_b,
				"period_start_date": datetime(2026, 6, 15, 10, 0, 0),
				"posting_date": test_date,
				"status": "Closed",
				"pos_closing_entry": "JK-TEST-CLO-B1",
				"docstatus": 1,
			}
		)
		poe_b.db_insert()
		self._created_docs.append(("POS Opening Entry", poe_b.name))

		pce_b = frappe.get_doc(
			{
				"doctype": "POS Closing Entry",
				"name": "JK-TEST-CLO-B1",
				"company": p_b["company"],
				"pos_profile": p_b["name"],
				"user": cashier_b,
				"pos_opening_entry": poe_b.name,
				"period_start_date": datetime(2026, 6, 15, 10, 0, 0),
				"period_end_date": datetime(2026, 6, 15, 19, 0, 0),
				"posting_date": test_date,
				"posting_time": "19:00:00",
				"grand_total": 750.0,
				"net_total": 750.0,
				"status": "Submitted",
				"docstatus": 1,
			}
		)
		pce_b.db_insert()
		self._created_docs.append(("POS Closing Entry", pce_b.name))

		for idx, (inv_name, gt, is_ret) in enumerate(
			[("JK-TEST-INV-B1", 1000.0, 0), ("JK-TEST-INV-B2", -250.0, 1)], start=1
		):
			ref = frappe.get_doc(
				{
					"doctype": "POS Invoice Reference",
					"name": f"JK-TEST-REF-B{idx}",
					"parent": pce_b.name,
					"parenttype": "POS Closing Entry",
					"parentfield": "pos_transactions",
					"idx": idx,
					"pos_invoice": inv_name,
					"posting_date": test_date,
					"customer": "Walk-in Customer",
					"grand_total": gt,
					"is_return": is_ret,
					"docstatus": 1,
				}
			)
			ref.db_insert()
			self._created_docs.append(("POS Invoice Reference", ref.name))

		# 4. Previous-day closed shift on BR-TEST-A (2026-06-14)
		poe_prev = frappe.get_doc(
			{
				"doctype": "POS Opening Entry",
				"name": "JK-TEST-OPE-PREV",
				"company": p_a["company"],
				"pos_profile": p_a["name"],
				"user": cashier_a,
				"period_start_date": datetime(2026, 6, 14, 9, 0, 0),
				"posting_date": prev_date,
				"status": "Closed",
				"pos_closing_entry": "JK-TEST-CLO-PREV",
				"docstatus": 1,
			}
		)
		poe_prev.db_insert()
		self._created_docs.append(("POS Opening Entry", poe_prev.name))

		pce_prev = frappe.get_doc(
			{
				"doctype": "POS Closing Entry",
				"name": "JK-TEST-CLO-PREV",
				"company": p_a["company"],
				"pos_profile": p_a["name"],
				"user": cashier_a,
				"pos_opening_entry": poe_prev.name,
				"period_start_date": datetime(2026, 6, 14, 9, 0, 0),
				"period_end_date": datetime(2026, 6, 14, 16, 0, 0),
				"posting_date": prev_date,
				"posting_time": "16:00:00",
				"grand_total": 120.0,
				"net_total": 120.0,
				"status": "Submitted",
				"docstatus": 1,
			}
		)
		pce_prev.db_insert()
		self._created_docs.append(("POS Closing Entry", pce_prev.name))

		ref_prev = frappe.get_doc(
			{
				"doctype": "POS Invoice Reference",
				"name": "JK-TEST-REF-PREV1",
				"parent": pce_prev.name,
				"parenttype": "POS Closing Entry",
				"parentfield": "pos_transactions",
				"idx": 1,
				"pos_invoice": "JK-TEST-INV-PREV1",
				"posting_date": prev_date,
				"customer": "Walk-in Customer",
				"grand_total": 120.0,
				"is_return": 0,
				"docstatus": 1,
			}
		)
		ref_prev.db_insert()
		self._created_docs.append(("POS Invoice Reference", ref_prev.name))

		return {
			"test_date": test_date,
			"prev_date": prev_date,
			"branch_a": "BR-TEST-A",
			"branch_b": "BR-TEST-B",
			"cashier_a": cashier_a,
			"cashier_b": cashier_b,
		}

	def test_page_permission_control_guest_default_and_custom_role(self):
		# Guest denied on all endpoints
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			get_filter_context()
		with self.assertRaises(frappe.PermissionError):
			get_closing_summary()
		with self.assertRaises(frappe.PermissionError):
			export_closing_summary_excel()

		# User with non-admin role denied by default (only System Manager is in standard Page roles)
		frappe.set_user("Administrator")
		mgr = self._ensure_user_with_roles(
			"jk_pcs_perm_mgr@example.com", "Branch Supervisor", ["Accounts Manager"], "BR-TEST-A"
		)
		frappe.set_user(mgr)
		with self.assertRaises(frappe.PermissionError):
			get_filter_context()
		with self.assertRaises(frappe.PermissionError):
			get_closing_summary()
		with self.assertRaises(frappe.PermissionError):
			export_closing_summary_excel()

		# Grant role via Custom Role (simulating Role Permission for Page and Report)
		frappe.set_user("Administrator")
		self._set_page_custom_roles(["System Manager", "Accounts Manager"])

		frappe.set_user(mgr)
		ctx = get_filter_context()
		self.assertEqual(ctx["locked_branch"], "BR-TEST-A")
		self.assertFalse(ctx["can_select_branch"])

		# Revoke role via Custom Role -> immediately denied again
		frappe.set_user("Administrator")
		self._set_page_custom_roles(["System Manager"])

		frappe.set_user(mgr)
		with self.assertRaises(frappe.PermissionError):
			get_filter_context()
		with self.assertRaises(frappe.PermissionError):
			export_closing_summary_excel()

	def test_branch_bound_user_locked_to_own_branch_on_view_and_export(self):
		seed = self._seed_synthetic_shifts()
		frappe.set_user("Administrator")
		self._set_page_custom_roles(["System Manager", "Accounts Manager"])
		branch_mgr = self._ensure_user_with_roles(
			"jk_pcs_br_a_mgr@example.com", "BR-A Manager", ["Accounts Manager"], seed["branch_a"]
		)

		frappe.set_user(branch_mgr)
		ctx = get_filter_context()
		self.assertEqual(ctx["locked_branch"], seed["branch_a"])
		self.assertFalse(ctx["can_select_branch"])
		self.assertEqual(ctx["available_branches"], [seed["branch_a"]])

		# View own branch: sees BR-TEST-A shifts only (closed + open)
		res = get_closing_summary(from_date=seed["test_date"], to_date=seed["test_date"])
		self.assertEqual(res["meta"]["branch_id"], seed["branch_a"])
		self.assertTrue(res["meta"]["is_branch_locked"])
		self.assertIn("BR-TEST-A", res["meta"]["report_title"])
		self.assertTrue(all(r["branch_id"] == seed["branch_a"] for r in res["rows"]))
		self.assertEqual(res["summary"]["closed_shifts"], 1)
		self.assertEqual(res["summary"]["open_shifts"], 1)

		# Closed-only totals for BR-TEST-A: 2 sales (+500), 1 return (-150), net 350
		closed_only = get_closing_summary(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			branch_id=seed["branch_a"],
			shift_status="Closed",
		)
		self.assertEqual(len(closed_only["rows"]), 1)
		self.assertEqual(closed_only["summary"]["total_sales_invoices"], 2)
		self.assertEqual(closed_only["summary"]["total_return_exchange_invoices"], 1)
		self.assertAlmostEqual(closed_only["summary"]["total_sales"], 500.0)
		self.assertAlmostEqual(closed_only["summary"]["total_return_exchange"], -150.0)
		self.assertAlmostEqual(closed_only["summary"]["net_total"], 350.0)

		# Open-only live shift for BR-TEST-A: 1 sale (+400)
		open_only = get_closing_summary(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			shift_status="Open",
		)
		self.assertEqual(len(open_only["rows"]), 1)
		self.assertEqual(open_only["rows"][0]["shift_status"], "Open")
		self.assertIsNone(open_only["rows"][0]["pos_closing_entry"])
		self.assertEqual(open_only["summary"]["total_sales_invoices"], 1)
		self.assertAlmostEqual(open_only["summary"]["total_sales"], 400.0)

		# Cross-branch view and export strictly rejected (403)
		with self.assertRaises(frappe.PermissionError):
			get_closing_summary(
				from_date=seed["test_date"],
				to_date=seed["test_date"],
				branch_id=seed["branch_b"],
			)
		with self.assertRaises(frappe.PermissionError):
			get_closing_summary(
				from_date=seed["test_date"],
				to_date=seed["test_date"],
				branch_id="ALL",
			)
		with self.assertRaises(frappe.PermissionError):
			export_closing_summary_excel(
				from_date=seed["test_date"],
				to_date=seed["test_date"],
				branch_id=seed["branch_b"],
			)

		# Export own branch succeeds
		export_closing_summary_excel(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			branch_id=seed["branch_a"],
		)
		self.assertEqual(frappe.response.get("type"), "binary")
		self.assertIn("BR-TEST-A", frappe.response.get("filename", ""))

	def test_unrestricted_hq_user_can_filter_any_branch_and_old_dates(self):
		seed = self._seed_synthetic_shifts()
		frappe.set_user("Administrator")
		self._set_user_branch("Administrator", None)

		ctx = get_filter_context()
		self.assertIsNone(ctx["locked_branch"])
		self.assertTrue(ctx["can_select_branch"])
		self.assertIn(seed["branch_a"], ctx["available_branches"])
		self.assertIn(seed["branch_b"], ctx["available_branches"])

		# Filter BR-TEST-B specifically
		res_b = get_closing_summary(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			branch_id=seed["branch_b"],
		)
		self.assertEqual(len(res_b["rows"]), 1)
		self.assertEqual(res_b["rows"][0]["pos_closing_entry"], "JK-TEST-CLO-B1")
		self.assertAlmostEqual(res_b["summary"]["total_sales"], 1000.0)
		self.assertAlmostEqual(res_b["summary"]["total_return_exchange"], -250.0)
		self.assertAlmostEqual(res_b["summary"]["net_total"], 750.0)

		# All branches on test_date: combines BR-TEST-A (closed + open = 900 - 150 = 750) + BR-TEST-B (1000 - 250 = 750) => 1500
		res_all = get_closing_summary(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			branch_id="",
		)
		self.assertEqual(res_all["meta"]["branch_label"], "All Branches")
		self.assertEqual(res_all["summary"]["total_shifts"], 3)
		self.assertAlmostEqual(res_all["summary"]["total_sales"], 1900.0)
		self.assertAlmostEqual(res_all["summary"]["total_return_exchange"], -400.0)
		self.assertAlmostEqual(res_all["summary"]["net_total"], 1500.0)

		# Historical / previous day query
		res_prev = get_closing_summary(
			from_date=seed["prev_date"],
			to_date=seed["prev_date"],
			branch_id=seed["branch_a"],
		)
		self.assertEqual(len(res_prev["rows"]), 1)
		self.assertEqual(res_prev["rows"][0]["pos_closing_entry"], "JK-TEST-CLO-PREV")
		self.assertAlmostEqual(res_prev["summary"]["net_total"], 120.0)

	def test_input_validation_guards(self):
		frappe.set_user("Administrator")
		self._set_user_branch("Administrator", None)

		with self.assertRaises(frappe.ValidationError):
			get_closing_summary(from_date="not-a-date", to_date="2026-06-15")
		with self.assertRaises(frappe.ValidationError):
			get_closing_summary(from_date="2026-06-20", to_date="2026-06-15")
		with self.assertRaises(frappe.ValidationError):
			get_closing_summary(from_date="2026-01-01", to_date="2026-06-01")
		with self.assertRaises(frappe.ValidationError):
			get_closing_summary(from_date="2026-06-15", to_date="2026-06-15", shift_status="Invalid")
		with self.assertRaises(frappe.ValidationError):
			get_closing_summary(
				from_date="2026-06-15", to_date="2026-06-15", branch_id="UNKNOWN_BRANCH_999"
			)

	def test_excel_workbook_structure_formulas_and_sanitization(self):
		seed = self._seed_synthetic_shifts()
		frappe.set_user("Administrator")
		self._set_user_branch("Administrator", None)

		export_closing_summary_excel(
			from_date=seed["test_date"],
			to_date=seed["test_date"],
			branch_id=seed["branch_a"],
			shift_status="Closed",
		)
		content = frappe.response.get("filecontent")
		self.assertIsInstance(content, (bytes, bytearray))
		self.assertTrue(frappe.response.get("filename", "").endswith(".xlsx"))

		wb = load_workbook(io.BytesIO(content))
		ws = wb["Closing Summary"]
		self.assertIn("JAHAN KODAK", str(ws["A1"].value))
		self.assertIn("BR-TEST-A", str(ws["A1"].value))
		self.assertEqual(ws["A7"].value, "#")
		self.assertEqual(ws["C7"].value, "Cashier")
		self.assertEqual(ws["N8"].value, "=L8+M8")
		self.assertEqual(ws["J9"].value, "=SUM(J8:J8)")
		self.assertEqual(ws["N9"].value, "=SUM(N8:N8)")
		self.assertEqual(ws.freeze_panes, "A8")

		# Formula injection sanitization & empty-state workbook safety
		self.assertEqual(sanitize_excel_text("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
		self.assertEqual(sanitize_excel_text("+1+2"), "'+1+2")
		self.assertEqual(sanitize_excel_text("Normal Name"), "Normal Name")

		empty_bytes = build_closing_summary_xlsx(
			{
				"meta": {
					"report_title": "JAHAN KODAK — BR-001 CLOSING REPORT",
					"from_date": "2026-06-15",
					"to_date": "2026-06-15",
					"branch_label": "BR-001",
					"shift_status_label": "All Shifts",
					"currency": "AFN",
					"generated_at": "2026-06-15 12:00:00",
					"generated_by": "Administrator",
				},
				"summary": {"total_shifts": 0, "closed_shifts": 0, "open_shifts": 0},
				"rows": [],
			}
		)
		wb_empty = load_workbook(io.BytesIO(empty_bytes))
		ws_empty = wb_empty["Closing Summary"]
		self.assertIn("No POS openings or closings", str(ws_empty["A8"].value))
		self.assertEqual(ws_empty["J9"].value, 0)
		self.assertEqual(ws_empty["N9"].value, 0.0)
