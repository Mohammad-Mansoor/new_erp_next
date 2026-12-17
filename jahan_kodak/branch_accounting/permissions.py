from __future__ import annotations

from typing import Any

import frappe
from frappe import _

from jahan_kodak.branch_accounting.setup import UNASSIGNED_BRANCH_KEY


def get_all_branches(company: str | None = None) -> list[str]:
	"""Return sorted business ``Branch`` DocType names (optionally filtered by ``custom_company``)."""
	filters: dict[str, Any] = {}
	if company and frappe.db.has_column("Branch", "custom_company"):
		# Include branches matching company or with blank custom_company
		rows = frappe.db.sql(
			"""
			SELECT name
			FROM `tabBranch`
			WHERE custom_company = %s OR custom_company IS NULL OR TRIM(custom_company) = ''
			ORDER BY name ASC
			""",
			(company,),
		)
		return [r[0] for r in rows]

	return frappe.get_all("Branch", pluck="name", order_by="name asc", ignore_permissions=True)


def get_user_branch_scope(
	user: str | None = None,
	*,
	company: str | None = None,
) -> dict[str, Any]:
	"""Resolve authoritative ``Branch`` DocType access scope using Frappe ``User Permission``.

	Intentionally decoupled from ``User.branch_id`` (which is reserved strictly for
	``jk_sync`` POS replication).

	- ``Administrator`` or users with no ``User Permission (allow='Branch')`` may view
	  any branch, all branches comparatively, Unassigned Branch entries, and Consolidated totals.
	- Users with one or more ``User Permission (allow='Branch')`` records are strictly
	  scoped server-side to ONLY those permitted ``Branch`` records.
	"""
	current_user = user or frappe.session.user
	all_branches = get_all_branches(company=company)

	if not current_user or current_user == "Guest":
		frappe.throw(_("Please log in to access branch financial reports."), frappe.PermissionError)

	if current_user == "Administrator":
		return {
			"user": current_user,
			"is_restricted": False,
			"can_view_all": True,
			"can_view_unassigned": True,
			"permitted_branches": all_branches,
			"default_branch": "",
		}

	permitted_raw = frappe.get_all(
		"User Permission",
		filters={"user": current_user, "allow": "Branch"},
		pluck="for_value",
		ignore_permissions=True,
	)
	permitted_clean = sorted({(b or "").strip() for b in permitted_raw if (b or "").strip()})

	if permitted_clean:
		valid_set = set(all_branches)
		permitted_valid = [b for b in permitted_clean if not valid_set or b in valid_set]
		if not permitted_valid:
			frappe.throw(
				_("Your Branch User Permissions do not match any active Branch for this company."),
				frappe.PermissionError,
			)
		return {
			"user": current_user,
			"is_restricted": True,
			"can_view_all": False,
			"can_view_unassigned": False,
			"permitted_branches": permitted_valid,
			"default_branch": permitted_valid[0],
		}

	return {
		"user": current_user,
		"is_restricted": False,
		"can_view_all": True,
		"can_view_unassigned": True,
		"permitted_branches": all_branches,
		"default_branch": "",
	}


def resolve_authorized_branches(
	requested_branches: list[str] | str | None,
	scope: dict[str, Any],
) -> tuple[list[str], bool]:
	"""Validate requested ``Branch`` list against ``scope``.

	Returns ``(effective_branches, include_unassigned)`` where ``effective_branches`` is the
	ordered list of authorized ``Branch`` names to query/display and ``include_unassigned``
	indicates whether blank-branch GL rows should be included.
	"""
	if requested_branches is None or requested_branches == "":
		req_list: list[str] = []
	elif isinstance(requested_branches, str):
		stripped = requested_branches.strip()
		if stripped.startswith("["):
			parsed = frappe.parse_json(stripped)
			req_list = [str(x).strip() for x in (parsed or []) if str(x).strip()]
		else:
			req_list = [stripped] if stripped else []
	else:
		req_list = [str(x).strip() for x in requested_branches if str(x).strip()]

	permitted = scope["permitted_branches"]
	permitted_set = set(permitted)

	if scope["is_restricted"]:
		if not req_list:
			return list(permitted), False

		for b in req_list:
			if b == UNASSIGNED_BRANCH_KEY or b not in permitted_set:
				frappe.throw(
					_("You are only permitted to view financial reports for branch(es): {0}.").format(
						", ".join(permitted)
					),
					frappe.PermissionError,
				)
		return req_list, False

	# Unrestricted user
	if not req_list:
		return list(permitted), True

	include_unassigned = UNASSIGNED_BRANCH_KEY in req_list
	clean_branches: list[str] = []
	for b in req_list:
		if b == UNASSIGNED_BRANCH_KEY:
			continue
		if permitted_set and b not in permitted_set:
			frappe.throw(
				_("Branch {0} is not a valid Branch.").format(frappe.bold(b)),
				frappe.ValidationError,
			)
		if b not in clean_branches:
			clean_branches.append(b)

	return clean_branches, include_unassigned
