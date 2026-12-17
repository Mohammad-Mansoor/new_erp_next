from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import flt

from jahan_kodak.branch_accounting.doc_events import (
	get_account_branch,
	get_pos_profile_branch,
	get_warehouse_branch,
)


def audit_missing_branch_gl_entries(company: str | None = None) -> dict[str, Any]:
	"""Read-only diagnostic report of submitted GL Entries missing ``branch``."""
	if not frappe.db.has_column("GL Entry", "branch"):
		return {"error": "GL Entry does not have a branch column.", "summary": []}

	conditions = ["gle.is_cancelled = 0", "(gle.branch IS NULL OR TRIM(gle.branch) = '')"]
	params: dict[str, Any] = {}
	if company:
		conditions.append("gle.company = %(company)s")
		params["company"] = company

	where_sql = " AND ".join(conditions)
	by_voucher = frappe.db.sql(
		f"""
		SELECT
			gle.company,
			gle.voucher_type,
			acc.root_type,
			COUNT(*) AS gl_row_count,
			COUNT(DISTINCT gle.voucher_no) AS voucher_count,
			SUM(gle.debit) AS total_debit,
			SUM(gle.credit) AS total_credit
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE {where_sql}
		GROUP BY gle.company, gle.voucher_type, acc.root_type
		ORDER BY gl_row_count DESC
		""",
		params,
		as_dict=True,
	)

	totals = frappe.db.sql(
		f"""
		SELECT
			COUNT(*) AS total_gl_rows,
			SUM(CASE WHEN gle.branch IS NULL OR TRIM(gle.branch) = '' THEN 1 ELSE 0 END) AS missing_branch_rows
		FROM `tabGL Entry` gle
		WHERE gle.is_cancelled = 0
		{"AND gle.company = %(company)s" if company else ""}
		""",
		params,
		as_dict=True,
	)[0]

	return {
		"company": company or "ALL",
		"total_gl_rows": int(totals.total_gl_rows or 0),
		"missing_branch_rows": int(totals.missing_branch_rows or 0),
		"tagged_branch_rows": int((totals.total_gl_rows or 0) - (totals.missing_branch_rows or 0)),
		"breakdown": by_voucher,
	}


def _build_cost_center_to_branch_map() -> dict[str, str]:
	"""Build an optional fallback map from ``POS Profile`` (cost_center -> branch)."""
	cc_map: dict[str, set[str]] = {}
	if not frappe.db.has_column("POS Profile", "branch"):
		return {}
	for row in frappe.get_all(
		"POS Profile",
		filters={"disabled": 0},
		fields=["cost_center", "branch"],
		ignore_permissions=True,
	):
		if row.cost_center and row.branch:
			cc_map.setdefault(row.cost_center, set()).add(row.branch)

	# Only use unambiguous 1:1 cost_center -> branch mappings
	return {cc: next(iter(branches)) for cc, branches in cc_map.items() if len(branches) == 1}


def _resolve_voucher_branch(
	voucher_type: str,
	voucher_no: str,
	voucher_cache: dict[tuple[str, str], str | None],
) -> str | None:
	key = (voucher_type, voucher_no)
	if key in voucher_cache:
		return voucher_cache[key]

	resolved: str | None = None
	if not frappe.db.table_exists(voucher_type):
		voucher_cache[key] = None
		return None

	has_branch = frappe.db.has_column(voucher_type, "branch")

	if voucher_type == "Sales Invoice":
		fields = ["pos_profile", "set_warehouse"]
		if has_branch:
			fields.append("branch")
		doc = frappe.db.get_value("Sales Invoice", voucher_no, fields, as_dict=True)
		if doc:
			resolved = (doc.get("branch") or "").strip() or None
			if not resolved and doc.get("pos_profile"):
				resolved = get_pos_profile_branch(doc.get("pos_profile"))
			if not resolved and doc.get("set_warehouse"):
				resolved = get_warehouse_branch(doc.get("set_warehouse"))
	elif voucher_type in ("Purchase Invoice", "Purchase Receipt", "Delivery Note"):
		fields = ["set_warehouse"]
		if has_branch:
			fields.append("branch")
		doc = frappe.db.get_value(voucher_type, voucher_no, fields, as_dict=True)
		if doc:
			resolved = (doc.get("branch") or "").strip() or None
			if not resolved and doc.get("set_warehouse"):
				resolved = get_warehouse_branch(doc.get("set_warehouse"))
	elif voucher_type == "Stock Entry":
		fields = ["from_warehouse", "to_warehouse"]
		if has_branch:
			fields.append("branch")
		doc = frappe.db.get_value("Stock Entry", voucher_no, fields, as_dict=True)
		if doc:
			resolved = (doc.get("branch") or "").strip() or None
			if not resolved:
				b_set = {
					b
					for b in (
						get_warehouse_branch(doc.get("from_warehouse")),
						get_warehouse_branch(doc.get("to_warehouse")),
					)
					if b
				}
				if len(b_set) == 1:
					resolved = next(iter(b_set))
	elif has_branch:
		val = frappe.db.get_value(voucher_type, voucher_no, "branch")
		resolved = (val or "").strip() or None

	voucher_cache[key] = resolved
	return resolved


def _resolve_gle_branch(
	gle: dict[str, Any],
	voucher_cache: dict[tuple[str, str], str | None],
	cc_branch_map: dict[str, str],
	*,
	use_cost_center_fallback: bool = True,
) -> tuple[str | None, str]:
	"""Deterministically resolve the ``Branch`` for a historical GL Entry lacking ``branch``."""
	# 1. Dedicated Account.custom_branch (branch Cash / Stock accounts)
	acc_branch = get_account_branch(gle.get("account"))
	if acc_branch:
		return acc_branch, "account_custom_branch"

	# 2. Source Voucher header / POS Profile / Warehouse
	v_branch = _resolve_voucher_branch(gle["voucher_type"], gle["voucher_no"], voucher_cache)
	if v_branch:
		return v_branch, "voucher_or_pos_profile"

	# 3. Journal Entry Account row branch (if JE had row-level branch entered before dimension was active)
	if gle["voucher_type"] == "Journal Entry" and gle.get("voucher_detail_no"):
		if frappe.db.has_column("Journal Entry Account", "branch"):
			jea_branch = frappe.db.get_value("Journal Entry Account", gle["voucher_detail_no"], "branch")
			if jea_branch:
				return jea_branch, "journal_entry_row"

	# 4. Optional unambiguous Cost Center -> Branch fallback (derived from POS Profiles)
	if use_cost_center_fallback and gle.get("cost_center"):
		cc_branch = cc_branch_map.get(gle["cost_center"])
		if cc_branch:
			return cc_branch, "cost_center_fallback"

	return None, "unresolved_unassigned"


def backfill_historical_branch(
	company: str | None = None,
	*,
	dry_run: bool = True,
	use_cost_center_fallback: bool = True,
	update_vouchers: bool = True,
	limit: int | None = None,
) -> dict[str, Any]:
	"""Audit and optionally backfill ``branch`` on historical ``GL Entry`` rows.

	Defaults to ``dry_run=True`` so administrators always review the proposed mapping
	counts before writing any changes. Leaves genuinely HQ / un-mappable rows blank
	so they group cleanly under ``Unassigned Branch``.
	"""
	if not frappe.db.has_column("GL Entry", "branch"):
		frappe.throw("GL Entry does not have a branch column.")

	conditions = ["is_cancelled = 0", "(branch IS NULL OR TRIM(branch) = '')"]
	params: dict[str, Any] = {}
	if company:
		conditions.append("company = %(company)s")
		params["company"] = company

	limit_sql = f" LIMIT {int(limit)}" if limit else ""
	rows = frappe.db.sql(
		f"""
		SELECT name, company, voucher_type, voucher_no, voucher_detail_no, account, cost_center, debit, credit
		FROM `tabGL Entry`
		WHERE {" AND ".join(conditions)}
		ORDER BY posting_date ASC, name ASC
		{limit_sql}
		""",
		params,
		as_dict=True,
	)

	voucher_cache: dict[tuple[str, str], str | None] = {}
	cc_branch_map = _build_cost_center_to_branch_map() if use_cost_center_fallback else {}

	proposed_gl_updates: list[tuple[str, str]] = []
	proposed_voucher_updates: dict[tuple[str, str], str] = {}
	by_source: dict[str, int] = {}
	by_branch: dict[str, int] = {}
	unresolved_count = 0
	sample_proposals: list[dict[str, Any]] = []

	for gle in rows:
		branch, source = _resolve_gle_branch(
			gle,
			voucher_cache,
			cc_branch_map,
			use_cost_center_fallback=use_cost_center_fallback,
		)
		by_source[source] = by_source.get(source, 0) + 1
		if not branch:
			unresolved_count += 1
			continue

		by_branch[branch] = by_branch.get(branch, 0) + 1
		proposed_gl_updates.append((branch, gle["name"]))
		if update_vouchers and gle["voucher_type"] in (
			"Sales Invoice",
			"Purchase Invoice",
			"Purchase Receipt",
			"Delivery Note",
			"Payment Entry",
		):
			vkey = (gle["voucher_type"], gle["voucher_no"])
			if vkey not in proposed_voucher_updates:
				proposed_voucher_updates[vkey] = branch

		if len(sample_proposals) < 25:
			sample_proposals.append(
				{
					"gl_entry": gle["name"],
					"voucher_type": gle["voucher_type"],
					"voucher_no": gle["voucher_no"],
					"account": gle["account"],
					"debit": flt(gle["debit"]),
					"credit": flt(gle["credit"]),
					"proposed_branch": branch,
					"resolution_source": source,
				}
			)

	updated_gl_count = 0
	updated_voucher_count = 0
	if not dry_run and proposed_gl_updates:
		# Batch update GL Entry.branch directly without altering amounts/posting dates
		batch_size = 500
		for i in range(0, len(proposed_gl_updates), batch_size):
			batch = proposed_gl_updates[i : i + batch_size]
			for branch, gle_name in batch:
				frappe.db.sql(
					"UPDATE `tabGL Entry` SET branch = %s WHERE name = %s AND (branch IS NULL OR TRIM(branch) = '')",
					(branch, gle_name),
				)
				updated_gl_count += 1

		if update_vouchers:
			for (vtype, vno), branch in proposed_voucher_updates.items():
				if frappe.db.has_column(vtype, "branch"):
					frappe.db.sql(
						f"UPDATE `tab{vtype}` SET branch = %s WHERE name = %s AND (branch IS NULL OR TRIM(branch) = '')",
						(branch, vno),
					)
					updated_voucher_count += 1

	return {
		"dry_run": bool(dry_run),
		"company": company or "ALL",
		"scanned_gl_rows": len(rows),
		"resolvable_gl_rows": len(proposed_gl_updates),
		"unresolved_unassigned_rows": unresolved_count,
		"updated_gl_rows": updated_gl_count,
		"updated_vouchers": updated_voucher_count,
		"by_resolution_source": by_source,
		"by_target_branch": by_branch,
		"sample_proposals": sample_proposals,
	}
