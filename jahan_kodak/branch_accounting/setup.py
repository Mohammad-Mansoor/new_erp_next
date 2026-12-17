from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

INTER_BRANCH_CLEARING_NAME = "Inter-Branch Clearing"
INTER_BRANCH_CLEARING_NUMBER = "1950"
UNASSIGNED_BRANCH_KEY = "__UNASSIGNED__"
UNASSIGNED_BRANCH_LABEL = "Unassigned Branch"


def get_default_company(company: str | None = None) -> str | None:
	"""Resolve an explicit company, user default, Global Defaults default, or first Company."""
	if company and frappe.db.exists("Company", company):
		return company

	default_company = (
		frappe.defaults.get_user_default("Company")
		or frappe.db.get_single_value("Global Defaults", "default_company")
	)
	if default_company and frappe.db.exists("Company", default_company):
		return default_company

	companies = frappe.get_all("Company", pluck="name", order_by="creation asc", limit=1)
	return companies[0] if companies else None


def ensure_branch_custom_fields() -> dict[str, list[str]]:
	"""Ensure idempotent ``Warehouse.branch`` and ``Account.custom_branch`` custom fields exist.

	Does not touch ``User.branch_id`` or any ``jk_sync`` field.
	"""
	custom_fields = {
		"Warehouse": [
			{
				"fieldname": "branch",
				"label": "Branch",
				"fieldtype": "Link",
				"options": "Branch",
				"insert_after": "company",
				"module": "Jahan Kodak",
				"description": "Business Branch (Branch DocType) owning this warehouse for financial reporting.",
			}
		],
		"Account": [
			{
				"fieldname": "custom_branch",
				"label": "Branch",
				"fieldtype": "Link",
				"options": "Branch",
				"insert_after": "company",
				"module": "Jahan Kodak",
				"description": (
					"Optional dedicated Branch (Branch DocType) for branch-specific Cash, Bank, "
					"or Stock Asset accounts. Leave blank for company-wide shared accounts."
				),
			}
		],
	}

	created: dict[str, list[str]] = {}
	to_create: dict[str, list[dict[str, Any]]] = {}
	for dt, fields in custom_fields.items():
		if not frappe.db.exists("DocType", dt):
			continue
		missing = []
		for df in fields:
			if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": df["fieldname"]}):
				missing.append(df)
		if missing:
			to_create[dt] = missing
			created[dt] = [df["fieldname"] for df in missing]

	if to_create:
		create_custom_fields(to_create, update=True)
		for dt in to_create:
			frappe.clear_cache(doctype=dt)

	return created


def _find_current_assets_parent(company: str) -> str | None:
	"""Find the best Asset group account (preferring Current Assets) under ``company``."""
	candidates = frappe.get_all(
		"Account",
		filters={"company": company, "is_group": 1, "root_type": "Asset"},
		fields=["name", "account_name", "parent_account", "lft"],
		order_by="lft asc",
		ignore_permissions=True,
	)
	if not candidates:
		return None

	for acc in candidates:
		if "current assets" in (acc.account_name or "").lower():
			return acc.name

	# Fallback to the root Asset group
	for acc in candidates:
		if not acc.parent_account:
			return acc.name

	return candidates[0].name


def ensure_inter_branch_clearing_account(company: str) -> str:
	"""Idempotently ensure the Inter-Branch Clearing offsetting account exists for ``company``."""
	existing = frappe.db.get_value(
		"Account",
		{"company": company, "account_name": INTER_BRANCH_CLEARING_NAME, "is_group": 0},
		"name",
	)
	if existing:
		return existing

	parent_account = _find_current_assets_parent(company)
	if not parent_account:
		frappe.throw(
			_("Could not find an Asset group account for Company {0} to create Inter-Branch Clearing.").format(
				frappe.bold(company)
			)
		)

	currency = frappe.get_cached_value("Company", company, "default_currency") or "AFN"
	acc_number = INTER_BRANCH_CLEARING_NUMBER
	if frappe.db.exists("Account", {"company": company, "account_number": acc_number}):
		acc_number = ""

	acc = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": INTER_BRANCH_CLEARING_NAME,
			"account_number": acc_number or None,
			"parent_account": parent_account,
			"company": company,
			"is_group": 0,
			"root_type": "Asset",
			"report_type": "Balance Sheet",
			"account_currency": currency,
		}
	)
	acc.flags.ignore_permissions = True
	acc.insert(ignore_permissions=True)
	return acc.name


def ensure_branch_accounting_dimension(
	company: str,
	*,
	offsetting_account: str | None = None,
	mandatory_for_pl: int = 0,
	mandatory_for_bs: int = 0,
	automatically_post_balancing: int = 1,
	sync_dimension_fields: bool = False,
) -> dict[str, Any]:
	"""Idempotently ensure ``Accounting Dimension`` for ``Branch`` and its company detail row exist.

	Starts non-mandatory (``mandatory_for_pl=0``, ``mandatory_for_bs=0``) with blank
	``default_dimension`` so un-tagged entries group cleanly under Unassigned Branch,
	while enabling ERPNext's built-in automatic inter-branch balancing via ``offsetting_account``.
	"""
	if not offsetting_account and automatically_post_balancing:
		offsetting_account = ensure_inter_branch_clearing_account(company)

	dim_name = frappe.db.get_value("Accounting Dimension", {"document_type": "Branch"}, "name")
	created = False

	if dim_name:
		dim = frappe.get_doc("Accounting Dimension", dim_name)
	else:
		created = True
		dim = frappe.get_doc(
			{
				"doctype": "Accounting Dimension",
				"document_type": "Branch",
				"label": "Branch",
				"fieldname": "branch",
				"disabled": 0,
			}
		)

	dim.disabled = 0

	company_row = None
	for row in dim.get("dimension_defaults") or []:
		if row.company == company:
			company_row = row
			break

	if company_row is None:
		company_row = dim.append(
			"dimension_defaults",
			{
				"company": company,
				"reference_document": "Branch",
				"default_dimension": None,
				"mandatory_for_pl": int(bool(mandatory_for_pl)),
				"mandatory_for_bs": int(bool(mandatory_for_bs)),
				"automatically_post_balancing_accounting_entry": int(bool(automatically_post_balancing)),
				"offsetting_account": offsetting_account if automatically_post_balancing else None,
			},
		)
	else:
		# Preserve existing mandatory toggles if user later enabled them; ensure balancing is wired
		if automatically_post_balancing and not company_row.offsetting_account:
			company_row.automatically_post_balancing_accounting_entry = 1
			company_row.offsetting_account = offsetting_account
		company_row.reference_document = "Branch"

	dim.flags.ignore_permissions = True
	# Avoid kicking off a redundant long-queue job when all 56 dimension columns already exist,
	# unless explicitly requested or missing on GL Entry.
	needs_field_sync = sync_dimension_fields or not frappe.db.has_column("GL Entry", "branch")
	if created:
		if needs_field_sync:
			dim.insert(ignore_permissions=True)
		else:
			# Insert and bypass enqueueing the long job only when columns are already present
			prev_in_test = getattr(frappe.flags, "in_test", False)
			frappe.flags.in_test = True
			try:
				dim.insert(ignore_permissions=True)
			finally:
				frappe.flags.in_test = prev_in_test
	else:
		prev_in_test = getattr(frappe.flags, "in_test", False)
		frappe.flags.in_test = True
		try:
			dim.save(ignore_permissions=True)
		finally:
			frappe.flags.in_test = prev_in_test

	# Clear in-process ERPNext accounting dimension caches immediately
	frappe.flags.accounting_dimensions = None
	frappe.flags.accounting_dimensions_details = None

	return {
		"dimension": dim.name,
		"created": created,
		"company": company,
		"offsetting_account": company_row.offsetting_account,
		"mandatory_for_pl": int(company_row.mandatory_for_pl or 0),
		"mandatory_for_bs": int(company_row.mandatory_for_bs or 0),
		"automatically_post_balancing_accounting_entry": int(
			company_row.automatically_post_balancing_accounting_entry or 0
		),
	}


def setup_branch_accounting(company: str | None = None) -> dict[str, Any]:
	"""Idempotent entry point to configure Branch-based financial accounting for a site.

	Safe to invoke via ``after_migrate`` or ``bench execute``:
	- Ensures ``Warehouse.branch`` and ``Account.custom_branch`` custom fields
	- Ensures ``Inter-Branch Clearing`` account exists for the target company
	- Ensures ``Accounting Dimension`` (``Branch``) exists (non-mandatory, auto-offsetting ON)
	"""
	created_fields = ensure_branch_custom_fields()

	resolved_company = get_default_company(company)
	if not resolved_company:
		return {
			"custom_fields_created": created_fields,
			"dimension": None,
			"skipped_reason": "No Company found yet.",
		}

	dim_result = ensure_branch_accounting_dimension(
		resolved_company,
		mandatory_for_pl=0,
		mandatory_for_bs=0,
		automatically_post_balancing=1,
	)

	return {
		"custom_fields_created": created_fields,
		"dimension": dim_result,
	}


def audit_pos_profile_branch_hygiene() -> list[dict[str, Any]]:
	"""Read-only audit checking POS Profiles for missing or warehouse-mismatched ``branch``."""
	if not frappe.db.has_column("POS Profile", "branch"):
		return []

	has_wh_branch = frappe.db.has_column("Warehouse", "branch")
	profiles = frappe.get_all(
		"POS Profile",
		filters={"disabled": 0},
		fields=["name", "branch", "warehouse", "cost_center"],
		order_by="name asc",
		ignore_permissions=True,
	)

	wh_branches: dict[str, str | None] = {}
	if has_wh_branch:
		for wh in frappe.get_all("Warehouse", fields=["name", "branch"], ignore_permissions=True):
			wh_branches[wh.name] = wh.branch

	issues: list[dict[str, Any]] = []
	for p in profiles:
		wh_branch = wh_branches.get(p.warehouse) if p.warehouse else None
		if not p.branch:
			issues.append(
				{
					"pos_profile": p.name,
					"issue": "missing_branch",
					"pos_profile_branch": None,
					"warehouse": p.warehouse,
					"warehouse_branch": wh_branch,
					"cost_center": p.cost_center,
				}
			)
		elif wh_branch and p.branch != wh_branch:
			issues.append(
				{
					"pos_profile": p.name,
					"issue": "warehouse_branch_mismatch",
					"pos_profile_branch": p.branch,
					"warehouse": p.warehouse,
					"warehouse_branch": wh_branch,
					"cost_center": p.cost_center,
				}
			)

	return issues
