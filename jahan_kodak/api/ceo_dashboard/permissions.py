from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.core.doctype.custom_role.custom_role import get_custom_allowed_roles
from frappe.utils import cint, has_common

PAGE_NAME = "ceo-command-center"

TAB_DEFINITIONS: list[dict[str, Any]] = [
	{
		"key": "executive_overview",
		"label": "Executive Overview",
		"short_label": "Overview",
		"description": "Company-wide KPI brief, P&L waterfall, branch sales ranking, and executive risk watchlist.",
		"ready": True,
	},
	{
		"key": "pnl_expenses",
		"label": "Profit, Loss & Expenses",
		"short_label": "P&L & Expenses",
		"description": "General & branch-wise profitability, expense account intelligence, overhead efficiency, and budget variance.",
		"ready": True,
	},
	{
		"key": "inventory_warehouses",
		"label": "Inventory & Warehouses",
		"short_label": "Stock & Warehouses",
		"description": "Total & warehouse-wise available stock, valuation by Warehouse & Warehouse Type, stock aging, fast sellers, and slow-moving items.",
		"ready": True,
	},
	{
		"key": "branch_sales_pos",
		"label": "Branch Sales & POS",
		"short_label": "Sales & POS",
		"description": "Ranked branch & POS Profile sales activity, peak trading hours heatmap, returns monitor, payment mix, and cashiers.",
		"ready": True,
	},
	{
		"key": "cash_treasury",
		"label": "Cash & Treasury",
		"short_label": "Cash & Treasury",
		"description": "Live branch safe balances (AFN & USD), bank liquidity, cash flow trends, and AR/AP aging.",
		"ready": True,
	},
	{
		"key": "procurement_workforce",
		"label": "Procurement & Workforce",
		"short_label": "Procurement & HR",
		"description": "Incoming cargo shipments, supplier spend, transfer requests, staff productivity, payroll, and branch sync health.",
		"ready": True,
	},
]

TAB_LABEL_TO_KEY: dict[str, str] = {t["label"]: t["key"] for t in TAB_DEFINITIONS}
ALL_TAB_KEYS: list[str] = [t["key"] for t in TAB_DEFINITIONS]


def _get_effective_page_roles() -> list[str]:
	"""Return authoritative roles allowed on ``ceo-command-center`` (defaults strictly to System Manager)."""
	custom_role_name = frappe.db.get_value("Custom Role", {"page": PAGE_NAME}, "name")
	if custom_role_name:
		return get_custom_allowed_roles("page", PAGE_NAME)

	if frappe.db.exists("Page", PAGE_NAME):
		standard_roles = frappe.get_all(
			"Has Role",
			filters={"parent": PAGE_NAME, "parenttype": "Page"},
			pluck="role",
			ignore_permissions=True,
		)
		if standard_roles:
			return standard_roles

	return ["System Manager"]


def is_ceo_admin(user: str | None = None) -> bool:
	"""Return True for Administrator or System Manager (full unrestricted tab access)."""
	current_user = user or frappe.session.user
	if not current_user or current_user == "Guest":
		return False
	if current_user == "Administrator":
		return True
	return "System Manager" in (frappe.get_roles(current_user) or [])


def has_ceo_page_access(user: str | None = None) -> bool:
	"""Silent Layer 1 check: True iff user passes Page Role Permission on ``ceo-command-center``."""
	current_user = user or frappe.session.user
	if not current_user or current_user == "Guest":
		return False
	if current_user == "Administrator":
		return True
	allowed_roles = _get_effective_page_roles()
	user_roles = frappe.get_roles(current_user) or []
	return bool(allowed_roles and has_common(user_roles, allowed_roles))


def assert_ceo_page_access(user: str | None = None) -> None:
	"""Layer 1 security: enforce Page Role Permission on ``ceo-command-center``."""
	current_user = user or frappe.session.user
	if not current_user or current_user == "Guest":
		frappe.throw(
			_("Please log in to access the Dashboards."),
			frappe.PermissionError,
		)
	if not has_ceo_page_access(current_user):
		frappe.throw(
			_("You do not have permission to access these Dashboards."),
			frappe.PermissionError,
		)


def get_allowed_tabs(user: str | None = None) -> list[dict[str, Any]]:
	"""Layer 2 security: resolve per-tab access from ``CEO Dashboard Access``.

	- ``Administrator`` and ``System Manager`` always receive all tabs.
	- Other users (who first passed Layer 1 Page Role Permission) receive ONLY tabs
	  explicitly enabled for their User or Roles in ``CEO Dashboard Access``.
	- Zero matching rules results in an empty list (and ``assert_tab_access`` denies).
	"""
	current_user = user or frappe.session.user
	if is_ceo_admin(current_user):
		return [dict(t) for t in TAB_DEFINITIONS]

	if not frappe.db.table_exists("CEO Dashboard Tab Permission"):
		return []

	user_roles = set(frappe.get_roles(current_user) or [])
	rows = frappe.get_all(
		"CEO Dashboard Tab Permission",
		filters={"parent": "CEO Dashboard Access", "enabled": 1},
		fields=["tab", "assign_by", "role", "user"],
		ignore_permissions=True,
	)

	allowed_keys: set[str] = set()
	for r in rows:
		matched = (
			(r.assign_by == "User" and r.user == current_user)
			or (r.assign_by == "Role" and r.role in user_roles)
		)
		if not matched:
			continue

		if r.tab == "All Tabs":
			allowed_keys.update(ALL_TAB_KEYS)
			break
		mapped_key = TAB_LABEL_TO_KEY.get(r.tab)
		if mapped_key:
			allowed_keys.add(mapped_key)

	return [dict(t) for t in TAB_DEFINITIONS if t["key"] in allowed_keys]


def assert_tab_access(tab_key: str, user: str | None = None) -> list[dict[str, Any]]:
	"""Enforce BOTH Page-level and Tab-level access for every CEO Dashboard endpoint."""
	assert_ceo_page_access(user)
	allowed = get_allowed_tabs(user)
	allowed_keys = {t["key"] for t in allowed}
	if tab_key not in allowed_keys:
		frappe.throw(
			_("You do not have permission to view this dashboard tab."),
			frappe.PermissionError,
		)
	return allowed


TAB_SIDEBAR_ICONS: dict[str, str] = {
	"executive_overview": "chart",
	"pnl_expenses": "income",
	"inventory_warehouses": "stock",
	"branch_sales_pos": "retail",
	"cash_treasury": "accounting",
	"procurement_workforce": "buying",
}


def get_sidebar_access_info(user: str | None = None) -> dict[str, Any]:
	"""Compute silent, server-authoritative Desk sidebar visibility & allowed sub-tabs.

	Returns ``can_access = True`` ONLY when the user satisfies BOTH:
	1. Layer 1 Page Role Permission on ``ceo-command-center``, AND
	2. Layer 2 at least one ready & enabled tab in ``CEO Dashboard Access``
	   (System Manager & Administrator receive all ready tabs automatically).
	"""
	current_user = user or frappe.session.user
	if not has_ceo_page_access(current_user):
		return {
			"can_access": False,
			"is_admin": False,
			"default_tab": None,
			"allowed_tabs": [],
		}

	allowed_tabs = [t for t in get_allowed_tabs(current_user) if t.get("ready")]
	if not allowed_tabs:
		return {
			"can_access": False,
			"is_admin": False,
			"default_tab": None,
			"allowed_tabs": [],
		}

	return {
		"can_access": True,
		"is_admin": is_ceo_admin(current_user),
		"default_tab": allowed_tabs[0]["key"],
		"allowed_tabs": [
			{
				"key": t["key"],
				"label": t["label"],
				"short_label": t["short_label"],
				"icon": TAB_SIDEBAR_ICONS.get(t["key"], "chart"),
			}
			for t in allowed_tabs
		],
	}


def extend_bootinfo(bootinfo: dict[str, Any]) -> None:
	"""Attach server-computed dashboard sidebar permissions to Frappe Desk bootinfo."""
	try:
		bootinfo["ceo_command_center"] = get_sidebar_access_info()
	except Exception:
		bootinfo["ceo_command_center"] = {
			"can_access": False,
			"is_admin": False,
			"default_tab": None,
			"allowed_tabs": [],
		}


def clear_dashboard_boot_cache(doc=None, method=None) -> None:
	"""Clear cached Desk bootinfo when dashboard or page role permissions change."""
	if doc and getattr(doc, "doctype", None) == "Custom Role" and getattr(doc, "page", None) != PAGE_NAME:
		return
	frappe.cache.delete_key("bootinfo")

