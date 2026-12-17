from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.api.pos_recent_orders import (
	_get_sync_node_context,
	get_cashier_filter_options,
	get_past_order_list,
)


class TestPOSRecentOrdersCashierFilter(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._has_bsc = bool(frappe.db.exists("DocType", "Branch Sync Config"))
		if self._has_bsc:
			self._orig_is_cloud = frappe.db.get_single_value("Branch Sync Config", "is_cloud")
			self._orig_branch_id = frappe.db.get_single_value("Branch Sync Config", "branch_id")
		self._restored_user_branches: dict[str, object] = {}

	def tearDown(self):
		frappe.set_user("Administrator")
		for user_name, orig_branch in self._restored_user_branches.items():
			frappe.db.set_value("User", user_name, "branch_id", orig_branch, update_modified=False)
		if self._has_bsc:
			frappe.db.set_single_value("Branch Sync Config", "is_cloud", self._orig_is_cloud)
			frappe.db.set_single_value("Branch Sync Config", "branch_id", self._orig_branch_id)
		frappe.set_user(self._orig_user)
		super().tearDown()

	def _set_sync_config(self, is_cloud: int, branch_id: str):
		frappe.db.set_single_value("Branch Sync Config", "is_cloud", is_cloud)
		frappe.db.set_single_value("Branch Sync Config", "branch_id", branch_id)

	def _assign_temp_branch(self, user_name: str, branch_id: str | None):
		if user_name not in self._restored_user_branches:
			self._restored_user_branches[user_name] = frappe.db.get_value("User", user_name, "branch_id")
		frappe.db.set_value("User", user_name, "branch_id", branch_id, update_modified=False)

	def _ensure_branch_test_users(self) -> tuple[str, str, str]:
		"""Ensure 3 enabled System Users (with POS Invoice read permission) exist across 2 branches."""
		candidates = frappe.get_all(
			"User",
			filters={"enabled": 1, "user_type": "System User", "name": ["not in", ["Administrator", "Guest"]]},
			pluck="name",
			order_by="name asc",
		)
		usable: list[str] = []
		for u in candidates:
			if frappe.has_permission("POS Invoice", "read", user=u):
				usable.append(u)
			if len(usable) >= 3:
				break

		while len(usable) < 3:
			idx = len(usable) + 1
			email = f"jk_test_cashier_{idx}@example.com"
			if not frappe.db.exists("User", email):
				user_doc = frappe.get_doc(
					{
						"doctype": "User",
						"email": email,
						"first_name": f"JK Test Cashier {idx}",
						"user_type": "System User",
						"enabled": 1,
						"send_welcome_email": 0,
						"roles": [{"role": "Accounts User"}],
					}
				)
				user_doc.insert(ignore_permissions=True)
			usable.append(email)

		self._assign_temp_branch(usable[0], "TEST-BR-01")
		self._assign_temp_branch(usable[1], "TEST-BR-01")
		self._assign_temp_branch(usable[2], "TEST-BR-02")
		return usable[0], usable[1], usable[2]

	def test_hooks_wired_and_override_dispatches(self):
		overrides = frappe.get_hooks("override_whitelisted_methods")
		self.assertIn(
			"jahan_kodak.api.pos_recent_orders.get_past_order_list",
			overrides.get("erpnext.selling.page.point_of_sale.point_of_sale.get_past_order_list", []),
		)
		page_js = frappe.get_hooks("page_js")
		self.assertIn(
			"public/js/pos_recent_order_cashier_filter.js",
			page_js.get("point-of-sale", []),
		)

		# Verify Frappe's override map resolves the whitelisted ERPNext path to our method
		from frappe.handler import get_attr

		resolved = get_attr(
			frappe.get_hooks("override_whitelisted_methods")[
				"erpnext.selling.page.point_of_sale.point_of_sale.get_past_order_list"
			][-1]
		)
		self.assertIs(resolved, get_past_order_list)

	def test_cloud_mode_lists_all_enabled_system_users(self):
		if not self._has_bsc:
			self.skipTest("Branch Sync Config not installed")

		u1, u2, u3 = self._ensure_branch_test_users()
		self._set_sync_config(1, "CLOUD")
		frappe.set_user("Administrator")

		res = get_cashier_filter_options()
		self.assertTrue(res["is_cloud"])
		self.assertEqual(res["current_user"], "Administrator")

		values = {c["value"] for c in res["cashiers"]}
		expected = set(
			frappe.get_all(
				"User",
				filters={"enabled": 1, "user_type": "System User", "name": ["!=", "Guest"]},
				pluck="name",
				ignore_permissions=True,
			)
		)
		self.assertEqual(values, expected)
		self.assertNotIn("Guest", values)
		self.assertIn("Administrator", values)
		self.assertIn(u1, values)
		self.assertIn(u2, values)
		self.assertIn(u3, values)

		admin_entry = next(c for c in res["cashiers"] if c["value"] == "Administrator")
		self.assertEqual(admin_entry["label"], "Administrator")

		u1_entry = next(c for c in res["cashiers"] if c["value"] == u1)
		self.assertIn("TEST-BR-01", u1_entry["label"])

	def test_local_mode_lists_only_branch_users_for_branch_cashier(self):
		if not self._has_bsc or not frappe.db.has_column("User", "branch_id"):
			self.skipTest("Branch Sync Config / User.branch_id not installed")

		u1, u2, u3 = self._ensure_branch_test_users()
		self._set_sync_config(0, "TEST-BR-01")
		frappe.set_user(u1)

		res = get_cashier_filter_options()
		self.assertFalse(res["is_cloud"])
		self.assertEqual(res["branch_id"], "TEST-BR-01")
		self.assertEqual(res["current_user"], u1)

		returned_values = {c["value"] for c in res["cashiers"]}
		self.assertEqual(returned_values, {u1, u2})
		self.assertNotIn(u3, returned_values)
		self.assertNotIn("Administrator", returned_values)
		self.assertNotIn("Guest", returned_values)

	def test_local_mode_includes_logged_in_admin_without_branch_id(self):
		if not self._has_bsc or not frappe.db.has_column("User", "branch_id"):
			self.skipTest("Branch Sync Config / User.branch_id not installed")

		u1, u2, u3 = self._ensure_branch_test_users()
		self._set_sync_config(0, "TEST-BR-01")
		frappe.set_user("Administrator")

		res = get_cashier_filter_options()
		returned_values = {c["value"] for c in res["cashiers"]}
		self.assertEqual(returned_values, {u1, u2, "Administrator"})
		self.assertNotIn(u3, returned_values)
		self.assertEqual(res["current_user"], "Administrator")

	def test_get_past_order_list_filters_by_cashier_and_enforces_local_branch(self):
		if not self._has_bsc:
			self.skipTest("Branch Sync Config not installed")

		sample_inv = frappe.db.get_value(
			"POS Invoice",
			{"docstatus": ["in", [0, 1]]},
			["name", "owner", "status", "customer_name"],
			as_dict=True,
		)
		if not sample_inv:
			self.skipTest("No POS Invoices present in test DB")

		# Cloud mode: filter by actual invoice owner returns it; filter by another user excludes it
		self._set_sync_config(1, "CLOUD")
		frappe.set_user("Administrator")

		owner_rows = get_past_order_list(
			search_term="",
			status=sample_inv.status,
			limit=20,
			cashier=sample_inv.owner,
		)
		self.assertTrue(any(r["name"] == sample_inv.name for r in owner_rows))
		self.assertTrue(all(r["owner"] == sample_inv.owner for r in owner_rows))

		# Combined search by invoice name (no duplicates)
		search_rows = get_past_order_list(
			search_term=sample_inv.name,
			status=sample_inv.status,
			limit=20,
			cashier=sample_inv.owner,
		)
		matched_names = [r["name"] for r in search_rows]
		self.assertEqual(matched_names.count(sample_inv.name), 1)

		# Combined search by non-existent cashier returns empty
		other_rows = get_past_order_list(
			search_term="",
			status=sample_inv.status,
			limit=20,
			cashier="nonexistent_cashier@example.com",
		)
		self.assertEqual(other_rows, [])

		# Empty status returns empty
		self.assertEqual(
			get_past_order_list(search_term="", status="", limit=20, cashier=sample_inv.owner),
			[],
		)

		# Backward compatibility when cashier is omitted (None)
		compat_rows = get_past_order_list(search_term=sample_inv.name, status=sample_inv.status)
		self.assertTrue(any(r["name"] == sample_inv.name for r in compat_rows))

		# Local mode server-side enforcement: cannot query a cashier from another branch
		u1, u2, u3 = self._ensure_branch_test_users()
		self._set_sync_config(0, "TEST-BR-01")
		frappe.set_user(u1)
		if sample_inv.owner not in {u1, u2}:
			blocked = get_past_order_list(
				search_term="",
				status=sample_inv.status,
				limit=20,
				cashier=sample_inv.owner,
			)
			self.assertEqual(blocked, [])

	def test_guest_permission_denied(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			get_cashier_filter_options()

	def test_fallback_when_branch_sync_config_missing(self):
		with patch.object(frappe.db, "exists", return_value=False):
			is_cloud, branch_id = _get_sync_node_context()
			self.assertTrue(is_cloud)
			self.assertEqual(branch_id, "")
