from __future__ import annotations

from datetime import date
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime

from jahan_kodak.api.ceo_dashboard.common import (
	ZERO_EPS,
	build_gl_branch_where,
	build_sparkline_buckets,
	compute_delta,
	resolve_comparison_range,
	resolve_date_range,
)
from jahan_kodak.api.ceo_dashboard.permissions import assert_tab_access
from jahan_kodak.branch_accounting.permissions import (
	get_user_branch_scope,
	resolve_authorized_branches,
)
from jahan_kodak.branch_accounting.setup import (
	UNASSIGNED_BRANCH_KEY,
	UNASSIGNED_BRANCH_LABEL,
	get_default_company,
)

NO_POS_PROFILE_KEY = "__DIRECT__"
NO_POS_PROFILE_LABEL = "Direct / No POS Profile"

# Business-week ordering (Saturday through Friday) mapped from MariaDB DAYOFWEEK (1=Sun .. 7=Sat)
WEEKDAY_LABELS = ["Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]


def _get_pos_profile_options(
	company: str,
	effective_branches: list[str],
	include_unassigned: bool,
) -> list[dict[str, Any]]:
	"""Return authorized ``POS Profile`` records for the Company & Branch scope."""
	if not frappe.db.table_exists("POS Profile"):
		return []
	has_pp_branch = frappe.db.has_column("POS Profile", "branch")
	clauses = ["pp.company = %(company)s"]
	params: dict[str, Any] = {"company": company}

	if has_pp_branch:
		b_where, b_params = build_gl_branch_where(
			effective_branches, include_unassigned, alias="pp"
		)
		clauses.append(b_where)
		params.update(b_params)

	branch_col = "pp.branch" if has_pp_branch else "NULL AS branch"
	rows = frappe.db.sql(
		f"""
		SELECT pp.name, {branch_col}, COALESCE(pp.disabled, 0) AS disabled
		FROM `tabPOS Profile` pp
		WHERE {" AND ".join(clauses)}
		ORDER BY pp.disabled ASC, pp.name ASC
		""",
		params,
		as_dict=True,
	)
	return [
		{
			"value": r.name,
			"label": f"{r.name} (Disabled)" if cint(r.disabled) else r.name,
			"branch": (r.branch or "").strip() or UNASSIGNED_BRANCH_KEY,
			"disabled": cint(r.disabled),
		}
		for r in rows
	]


def _get_customer_group_options() -> list[dict[str, Any]]:
	"""Return real ``tabCustomer Group`` hierarchy ordered by nested-set tree."""
	rows = frappe.db.sql(
		"""
		SELECT name, is_group, lft, rgt
		FROM `tabCustomer Group`
		ORDER BY lft ASC
		""",
		as_dict=True,
	)
	return [
		{
			"value": r.name,
			"label": r.name,
			"is_group": cint(r.is_group),
			"lft": cint(r.lft),
			"rgt": cint(r.rgt),
		}
		for r in rows
	]


def _build_channel_where(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> tuple[str, str, dict[str, Any], str, str]:
	"""Build unified non-double-counted WHERE clauses for ``POS Invoice`` and direct ``Sales Invoice``.

	Non-double-counting guarantee:
	- POS Counter channel = all submitted ``POS Invoice`` rows (preserves exact cashier,
	  posting_time, pos_profile, and per-bill ticket count even after POS Closing consolidation).
	- Direct / B2B channel = submitted non-opening ``Sales Invoice`` rows where
	  ``COALESCE(is_consolidated, 0) = 0`` (excludes consolidated POS summary invoices 100%).
	"""
	has_pi_branch = frappe.db.has_column("POS Invoice", "branch")
	has_si_branch = frappe.db.has_column("Sales Invoice", "branch")

	pi_br_where, pi_br_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pi")
		if has_pi_branch
		else ("1 = 1", {})
	)
	si_br_where, si_br_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="si")
		if has_si_branch
		else ("1 = 1", {})
	)

	pi_clauses = [
		"pi.company = %(company)s",
		"pi.docstatus = 1",
		"pi.posting_date BETWEEN %(start_dt)s AND %(end_dt)s",
		pi_br_where,
	]
	si_clauses = [
		"si.company = %(company)s",
		"si.docstatus = 1",
		"COALESCE(si.is_opening, 'No') != 'Yes'",
		"COALESCE(si.is_consolidated, 0) = 0",
		"si.posting_date BETWEEN %(start_dt)s AND %(end_dt)s",
		si_br_where,
	]

	params: dict[str, Any] = {
		**pi_br_params,
		**si_br_params,
		"company": company,
		"start_dt": str(start_dt),
		"end_dt": str(end_dt),
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
		"no_pos_key": NO_POS_PROFILE_KEY,
	}

	if pos_profile:
		pi_clauses.append("pi.pos_profile = %(pos_profile)s")
		si_clauses.append("si.pos_profile = %(pos_profile)s")
		params["pos_profile"] = pos_profile

	if cg_bounds:
		pi_clauses.append("cg.lft >= %(cg_lft)s AND cg.rgt <= %(cg_rgt)s")
		si_clauses.append("cg.lft >= %(cg_lft)s AND cg.rgt <= %(cg_rgt)s")
		params["cg_lft"] = cg_bounds[0]
		params["cg_rgt"] = cg_bounds[1]

	pi_br_expr = (
		"COALESCE(NULLIF(TRIM(pi.branch), ''), %(unassigned_key)s)"
		if has_pi_branch
		else "%(unassigned_key)s"
	)
	si_br_expr = (
		"COALESCE(NULLIF(TRIM(si.branch), ''), %(unassigned_key)s)"
		if has_si_branch
		else "%(unassigned_key)s"
	)

	return (
		" AND ".join(pi_clauses),
		" AND ".join(si_clauses),
		params,
		pi_br_expr,
		si_br_expr,
	)


def _fetch_sales_fact_rows(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	channel: str,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Single batched query returning sales, returns, discounts, and bill counts by date/branch/POS/cashier."""
	pi_where, si_where, params, pi_br_expr, si_br_expr = _build_channel_where(
		company, start_dt, end_dt, effective_branches, include_unassigned, pos_profile, cg_bounds
	)
	cg_join_pi = "LEFT JOIN `tabCustomer Group` cg ON cg.name = pi.customer_group" if cg_bounds else ""
	cg_join_si = "LEFT JOIN `tabCustomer Group` cg ON cg.name = si.customer_group" if cg_bounds else ""

	parts: list[str] = []
	if channel in ("all", "pos"):
		parts.append(
			f"""
			SELECT
				pi.posting_date,
				'pos' AS channel,
				{pi_br_expr} AS branch_key,
				COALESCE(NULLIF(TRIM(pi.pos_profile), ''), %(no_pos_key)s) AS pos_profile_key,
				COALESCE(NULLIF(TRIM(pi.owner), ''), 'Unknown') AS cashier,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_bills,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_bills,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN pi.base_net_total ELSE 0 END) AS gross_sales,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN ABS(pi.base_net_total) ELSE 0 END) AS sales_returns,
				SUM(pi.base_net_total) AS net_sales,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN COALESCE(pi.base_discount_amount, 0) ELSE 0 END) AS discounts
			FROM `tabPOS Invoice` pi
			{cg_join_pi}
			WHERE {pi_where}
			GROUP BY pi.posting_date, branch_key, pos_profile_key, cashier
			"""
		)
	if channel in ("all", "direct"):
		parts.append(
			f"""
			SELECT
				si.posting_date,
				'direct' AS channel,
				{si_br_expr} AS branch_key,
				COALESCE(NULLIF(TRIM(si.pos_profile), ''), %(no_pos_key)s) AS pos_profile_key,
				COALESCE(NULLIF(TRIM(si.owner), ''), 'Unknown') AS cashier,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_bills,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_bills,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN si.base_net_total ELSE 0 END) AS gross_sales,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN ABS(si.base_net_total) ELSE 0 END) AS sales_returns,
				SUM(si.base_net_total) AS net_sales,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN COALESCE(si.base_discount_amount, 0) ELSE 0 END) AS discounts
			FROM `tabSales Invoice` si
			{cg_join_si}
			WHERE {si_where}
			GROUP BY si.posting_date, branch_key, pos_profile_key, cashier
			"""
		)

	if not parts:
		return []

	return frappe.db.sql(" UNION ALL ".join(parts), params, as_dict=True)


def _fetch_hourly_heatmap(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	channel: str,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Batched SQL heatmap across MariaDB ``DAYOFWEEK(posting_date)`` x ``HOUR(posting_time)``."""
	pi_where, si_where, params, _pb, _sb = _build_channel_where(
		company, start_dt, end_dt, effective_branches, include_unassigned, pos_profile, cg_bounds
	)
	cg_join_pi = "LEFT JOIN `tabCustomer Group` cg ON cg.name = pi.customer_group" if cg_bounds else ""
	cg_join_si = "LEFT JOIN `tabCustomer Group` cg ON cg.name = si.customer_group" if cg_bounds else ""

	parts: list[str] = []
	if channel in ("all", "pos"):
		parts.append(
			f"""
			SELECT
				DAYOFWEEK(pi.posting_date) AS dow,
				COALESCE(HOUR(pi.posting_time), 0) AS hr,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN 1 ELSE 0 END) AS bills,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN pi.base_net_total ELSE 0 END) AS gross_sales,
				SUM(pi.base_net_total) AS net_sales
			FROM `tabPOS Invoice` pi
			{cg_join_pi}
			WHERE {pi_where}
			GROUP BY dow, hr
			"""
		)
	if channel in ("all", "direct"):
		parts.append(
			f"""
			SELECT
				DAYOFWEEK(si.posting_date) AS dow,
				COALESCE(HOUR(si.posting_time), 0) AS hr,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN 1 ELSE 0 END) AS bills,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN si.base_net_total ELSE 0 END) AS gross_sales,
				SUM(si.base_net_total) AS net_sales
			FROM `tabSales Invoice` si
			{cg_join_si}
			WHERE {si_where}
			GROUP BY dow, hr
			"""
		)
	if not parts:
		return []

	return frappe.db.sql(
		f"""
		SELECT
			dow,
			hr,
			SUM(bills) AS bills,
			SUM(gross_sales) AS gross_sales,
			SUM(net_sales) AS net_sales
		FROM ({" UNION ALL ".join(parts)}) h
		GROUP BY dow, hr
		""",
		params,
		as_dict=True,
	)


def _fetch_payment_mix(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	channel: str,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Compute net collections by real ``Mode of Payment`` (minus Cash change) + On-Account credit sales."""
	pi_where, si_where, params, _pb, _sb = _build_channel_where(
		company, start_dt, end_dt, effective_branches, include_unassigned, pos_profile, cg_bounds
	)
	cg_join_pi = "LEFT JOIN `tabCustomer Group` cg ON cg.name = pi.customer_group" if cg_bounds else ""
	cg_join_si = "LEFT JOIN `tabCustomer Group` cg ON cg.name = si.customer_group" if cg_bounds else ""

	pay_parts: list[str] = []
	change_parts: list[str] = []

	if channel in ("all", "pos"):
		pay_parts.append(
			f"""
			SELECT
				sip.mode_of_payment,
				COALESCE(sip.type, '') AS payment_type,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN sip.base_amount ELSE 0 END) AS gross_amount,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN ABS(sip.base_amount) ELSE 0 END) AS refund_amount,
				SUM(sip.base_amount) AS net_amount,
				COUNT(DISTINCT pi.name) AS tx_count
			FROM `tabSales Invoice Payment` sip
			INNER JOIN `tabPOS Invoice` pi ON pi.name = sip.parent AND sip.parenttype = 'POS Invoice'
			{cg_join_pi}
			WHERE {pi_where} AND ABS(sip.base_amount) > 0
			GROUP BY sip.mode_of_payment, payment_type
			"""
		)
		change_parts.append(
			f"""
			SELECT SUM(COALESCE(pi.base_change_amount, 0)) AS total_change
			FROM `tabPOS Invoice` pi
			{cg_join_pi}
			WHERE {pi_where} AND COALESCE(pi.is_return, 0) = 0 AND COALESCE(pi.base_change_amount, 0) > 0
			"""
		)

	if channel in ("all", "direct"):
		pay_parts.append(
			f"""
			SELECT
				sip.mode_of_payment,
				COALESCE(sip.type, '') AS payment_type,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN sip.base_amount ELSE 0 END) AS gross_amount,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN ABS(sip.base_amount) ELSE 0 END) AS refund_amount,
				SUM(sip.base_amount) AS net_amount,
				COUNT(DISTINCT si.name) AS tx_count
			FROM `tabSales Invoice Payment` sip
			INNER JOIN `tabSales Invoice` si ON si.name = sip.parent AND sip.parenttype = 'Sales Invoice'
			{cg_join_si}
			WHERE {si_where} AND ABS(sip.base_amount) > 0
			GROUP BY sip.mode_of_payment, payment_type
			"""
		)
		change_parts.append(
			f"""
			SELECT SUM(COALESCE(si.base_change_amount, 0)) AS total_change
			FROM `tabSales Invoice` si
			{cg_join_si}
			WHERE {si_where} AND COALESCE(si.is_return, 0) = 0 AND COALESCE(si.base_change_amount, 0) > 0
			"""
		)

	mode_map: dict[str, dict[str, Any]] = {}
	if pay_parts:
		rows = frappe.db.sql(
			f"""
			SELECT
				mode_of_payment,
				MAX(payment_type) AS payment_type,
				SUM(gross_amount) AS gross_amount,
				SUM(refund_amount) AS refund_amount,
				SUM(net_amount) AS net_amount,
				SUM(tx_count) AS tx_count
			FROM ({" UNION ALL ".join(pay_parts)}) p
			GROUP BY mode_of_payment
			""",
			params,
			as_dict=True,
		)
		for r in rows:
			mode_map[r.mode_of_payment] = {
				"mode_of_payment": r.mode_of_payment,
				"payment_type": r.payment_type or "Other",
				"gross_amount": flt(r.gross_amount, 2),
				"refund_amount": flt(r.refund_amount, 2),
				"net_amount": flt(r.net_amount, 2),
				"tx_count": cint(r.tx_count),
			}

	# Deduct Cash change returned to customers from Cash payment mode(s) so net drawer collection is exact
	total_change = 0.0
	if change_parts:
		chg = frappe.db.sql(
			f"SELECT SUM(COALESCE(total_change, 0)) AS c FROM ({' UNION ALL '.join(change_parts)}) x",
			params,
			as_dict=True,
		)
		total_change = flt(chg[0].c if chg else 0.0, 2)

	if total_change > ZERO_EPS:
		cash_modes = [m for m in mode_map.values() if m["payment_type"] == "Cash"]
		if cash_modes:
			cash_modes.sort(key=lambda x: x["gross_amount"], reverse=True)
			cash_modes[0]["gross_amount"] = flt(cash_modes[0]["gross_amount"] - total_change, 2)
			cash_modes[0]["net_amount"] = flt(cash_modes[0]["net_amount"] - total_change, 2)

	# Include Direct Credit / On-Account invoices (non-POS Sales Invoices billed on receivable terms)
	if channel in ("all", "direct"):
		credit_row = frappe.db.sql(
			f"""
			SELECT
				SUM(GREATEST(si.base_grand_total - COALESCE(si.base_paid_amount, 0), 0)) AS credit_billed,
				COUNT(*) AS credit_bills
			FROM `tabSales Invoice` si
			{cg_join_si}
			WHERE {si_where}
				AND COALESCE(si.is_return, 0) = 0
				AND (si.base_grand_total - COALESCE(si.base_paid_amount, 0)) > 0.005
			""",
			params,
			as_dict=True,
		)[0]
		credit_amt = flt(credit_row.credit_billed, 2)
		if credit_amt > ZERO_EPS:
			mode_map["On Account (Credit)"] = {
				"mode_of_payment": "On Account (Credit)",
				"payment_type": "Receivable",
				"gross_amount": credit_amt,
				"refund_amount": 0.0,
				"net_amount": credit_amt,
				"tx_count": cint(credit_row.credit_bills),
			}

	out = sorted(mode_map.values(), key=lambda x: (x["net_amount"], x["gross_amount"]), reverse=True)
	tot_pos = sum(max(r["net_amount"], 0.0) for r in out)
	for r in out:
		r["share_pct"] = (
			flt((max(r["net_amount"], 0.0) / tot_pos) * 100.0, 1) if tot_pos > ZERO_EPS else 0.0
		)
	return out


def _fetch_top_customers(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	channel: str,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Top 15 customers ranked by non-double-counted net sales in the selected period."""
	pi_where, si_where, params, _pb, _sb = _build_channel_where(
		company, start_dt, end_dt, effective_branches, include_unassigned, pos_profile, cg_bounds
	)
	cg_join_pi = "LEFT JOIN `tabCustomer Group` cg ON cg.name = pi.customer_group" if cg_bounds else ""
	cg_join_si = "LEFT JOIN `tabCustomer Group` cg ON cg.name = si.customer_group" if cg_bounds else ""

	parts: list[str] = []
	if channel in ("all", "pos"):
		parts.append(
			f"""
			SELECT
				pi.customer,
				COALESCE(MAX(pi.customer_name), pi.customer) AS customer_name,
				COALESCE(MAX(pi.customer_group), 'Unspecified') AS customer_group,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_bills,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_bills,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN pi.base_net_total ELSE 0 END) AS gross_sales,
				SUM(pi.base_net_total) AS net_sales
			FROM `tabPOS Invoice` pi
			{cg_join_pi}
			WHERE {pi_where}
			GROUP BY pi.customer
			"""
		)
	if channel in ("all", "direct"):
		parts.append(
			f"""
			SELECT
				si.customer,
				COALESCE(MAX(si.customer_name), si.customer) AS customer_name,
				COALESCE(MAX(si.customer_group), 'Unspecified') AS customer_group,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_bills,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_bills,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN si.base_net_total ELSE 0 END) AS gross_sales,
				SUM(si.base_net_total) AS net_sales
			FROM `tabSales Invoice` si
			{cg_join_si}
			WHERE {si_where}
			GROUP BY si.customer
			"""
		)
	if not parts:
		return []

	rows = frappe.db.sql(
		f"""
		SELECT
			customer,
			MAX(customer_name) AS customer_name,
			MAX(customer_group) AS customer_group,
			SUM(sales_bills) AS sales_bills,
			SUM(return_bills) AS return_bills,
			SUM(gross_sales) AS gross_sales,
			SUM(net_sales) AS net_sales
		FROM ({" UNION ALL ".join(parts)}) c
		GROUP BY customer
		ORDER BY net_sales DESC, gross_sales DESC
		LIMIT 15
		""",
		params,
		as_dict=True,
	)

	out: list[dict[str, Any]] = []
	for r in rows:
		sb = cint(r.sales_bills)
		gs = flt(r.gross_sales, 2)
		ns = flt(r.net_sales, 2)
		if sb == 0 and abs(ns) < ZERO_EPS:
			continue
		out.append(
			{
				"customer": r.customer,
				"customer_name": r.customer_name or r.customer,
				"customer_group": r.customer_group or "Unspecified",
				"sales_bills": sb,
				"return_bills": cint(r.return_bills),
				"gross_sales": gs,
				"net_sales": ns,
				"avg_ticket": flt(gs / sb, 2) if sb > 0 else 0.0,
			}
		)
	return out


def _fetch_sales_by_item_group(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	channel: str,
	pos_profile: str,
	cg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Non-double-counted net sales & net qty sold grouped by real ``Item.item_group``."""
	pi_where, si_where, params, _pb, _sb = _build_channel_where(
		company, start_dt, end_dt, effective_branches, include_unassigned, pos_profile, cg_bounds
	)
	cg_join_pi = "LEFT JOIN `tabCustomer Group` cg ON cg.name = pi.customer_group" if cg_bounds else ""
	cg_join_si = "LEFT JOIN `tabCustomer Group` cg ON cg.name = si.customer_group" if cg_bounds else ""

	parts: list[str] = []
	if channel in ("all", "pos"):
		parts.append(
			f"""
			SELECT
				COALESCE(i.item_group, pii.item_group, 'Uncategorized') AS item_group,
				SUM(pii.stock_qty) AS net_qty,
				SUM(pii.base_net_amount) AS net_sales,
				COUNT(DISTINCT pii.item_code) AS item_count
			FROM `tabPOS Invoice Item` pii
			INNER JOIN `tabPOS Invoice` pi ON pi.name = pii.parent
			LEFT JOIN `tabItem` i ON i.name = pii.item_code
			{cg_join_pi}
			WHERE {pi_where}
			GROUP BY item_group
			"""
		)
	if channel in ("all", "direct"):
		parts.append(
			f"""
			SELECT
				COALESCE(i.item_group, sii.item_group, 'Uncategorized') AS item_group,
				SUM(sii.stock_qty) AS net_qty,
				SUM(sii.base_net_amount) AS net_sales,
				COUNT(DISTINCT sii.item_code) AS item_count
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			LEFT JOIN `tabItem` i ON i.name = sii.item_code
			{cg_join_si}
			WHERE {si_where}
			GROUP BY item_group
			"""
		)
	if not parts:
		return []

	rows = frappe.db.sql(
		f"""
		SELECT
			item_group,
			SUM(net_qty) AS net_qty,
			SUM(net_sales) AS net_sales,
			SUM(item_count) AS item_count
		FROM ({" UNION ALL ".join(parts)}) g
		GROUP BY item_group
		ORDER BY net_sales DESC
		LIMIT 15
		""",
		params,
		as_dict=True,
	)

	tot_pos = sum(max(flt(r.net_sales), 0.0) for r in rows)
	return [
		{
			"item_group": r.item_group,
			"net_qty": flt(r.net_qty, 2),
			"net_sales": flt(r.net_sales, 2),
			"share_pct": (
				flt((max(flt(r.net_sales), 0.0) / tot_pos) * 100.0, 1) if tot_pos > ZERO_EPS else 0.0
			),
		}
		for r in rows
		if abs(flt(r.net_sales)) > ZERO_EPS or abs(flt(r.net_qty)) > ZERO_EPS
	]


def _build_sales_trajectory(
	cur_rows: list[dict[str, Any]],
	start_dt: date,
	end_dt: date,
) -> dict[str, Any]:
	"""Aggregate daily/weekly/monthly POS vs Direct sales and bill volume for ECharts."""
	span_days = (end_dt - start_dt).days + 1
	buckets: list[tuple[str, date, date]] = []

	if span_days <= 35:
		granularity = "Daily"
		cur = start_dt
		while cur <= end_dt:
			buckets.append((cur.strftime("%d %b"), cur, cur))
			cur = add_days(cur, 1)
	elif span_days <= 120:
		granularity = "Weekly"
		cur = start_dt
		while cur <= end_dt:
			w_end = min(add_days(cur, 6), end_dt)
			buckets.append((f"{cur.strftime('%d %b')}", cur, w_end))
			cur = add_days(w_end, 1)
	else:
		granularity = "Monthly"
		cur = date(start_dt.year, start_dt.month, 1)
		while cur <= end_dt:
			if cur.month == 12:
				next_m = date(cur.year + 1, 1, 1)
			else:
				next_m = date(cur.year, cur.month + 1, 1)
			m_end = min(add_days(next_m, -1), end_dt)
			m_start = max(cur, start_dt)
			buckets.append((cur.strftime("%b %Y"), m_start, m_end))
			cur = next_m

	labels: list[str] = []
	pos_sales: list[float] = []
	direct_sales: list[float] = []
	bills: list[int] = []
	return_rates: list[float] = []

	for lbl, bs, be in buckets:
		p_net = 0.0
		d_net = 0.0
		b_cnt = 0
		gross = 0.0
		rets = 0.0
		for r in cur_rows:
			rd = getdate(r.posting_date)
			if bs <= rd <= be:
				if r.channel == "pos":
					p_net += flt(r.net_sales)
				else:
					d_net += flt(r.net_sales)
				b_cnt += cint(r.sales_bills)
				gross += flt(r.gross_sales)
				rets += flt(r.sales_returns)
		labels.append(lbl)
		pos_sales.append(flt(p_net, 2))
		direct_sales.append(flt(d_net, 2))
		bills.append(b_cnt)
		return_rates.append(flt((rets / gross) * 100.0, 1) if gross > ZERO_EPS else 0.0)

	return {
		"granularity": granularity,
		"labels": labels,
		"pos_sales": pos_sales,
		"direct_sales": direct_sales,
		"bills": bills,
		"return_rates": return_rates,
	}


@frappe.whitelist()
def get_branch_sales_and_pos(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	compare_mode: str = "previous_period",
	branches: list[str] | str | None = None,
	channel: str | None = None,
	pos_profile: str | None = None,
	customer_group: str | None = None,
) -> dict[str, Any]:
	"""Dashboard 4 — Branch Sales & POS Operations Intelligence.

	100% schema-backed and strictly non-double-counted:
	- POS Counter = all submitted ``POS Invoice`` documents (preserving exact cashier,
	  posting_time, pos_profile, and per-bill count).
	- Direct / B2B = submitted non-opening ``Sales Invoice`` documents where
	  ``COALESCE(is_consolidated, 0) = 0``.
	"""
	assert_tab_access("branch_sales_pos")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	comp_start, comp_end, comp_label = resolve_comparison_range(start_dt, end_dt, compare_mode)

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)

	selected_channel = (channel or "all").strip().lower()
	if selected_channel not in ("all", "pos", "direct"):
		selected_channel = "all"

	pos_profile_options = _get_pos_profile_options(
		resolved_company, effective_branches, include_unassigned
	)
	valid_pp_names = {o["value"] for o in pos_profile_options}
	pp_branch_lookup = {o["value"]: o["branch"] for o in pos_profile_options}
	selected_pp = (pos_profile or "").strip()
	if selected_pp and selected_pp not in valid_pp_names:
		selected_pp = ""

	customer_group_options = _get_customer_group_options()
	selected_cg = (customer_group or "").strip()
	cg_bounds: tuple[int, int] | None = None
	if selected_cg:
		matched_cg = next((g for g in customer_group_options if g["value"] == selected_cg), None)
		if matched_cg:
			cg_bounds = (matched_cg["lft"], matched_cg["rgt"])
		else:
			selected_cg = ""

	# 1. Batched data fetches (zero N+1)
	cur_rows = _fetch_sales_fact_rows(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)
	prev_rows = _fetch_sales_fact_rows(
		resolved_company,
		comp_start,
		comp_end,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)
	heatmap_rows = _fetch_hourly_heatmap(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)
	payment_mix = _fetch_payment_mix(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)
	top_customers = _fetch_top_customers(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)
	item_groups = _fetch_sales_by_item_group(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		selected_channel,
		selected_pp,
		cg_bounds,
	)

	# 2. Aggregate Current & Prior KPI Totals
	def _rollup(rows: list[dict[str, Any]]) -> dict[str, Any]:
		gross = sum(flt(r.gross_sales) for r in rows)
		rets = sum(flt(r.sales_returns) for r in rows)
		net = sum(flt(r.net_sales) for r in rows)
		disc = sum(flt(r.discounts) for r in rows)
		s_bills = sum(cint(r.sales_bills) for r in rows)
		r_bills = sum(cint(r.return_bills) for r in rows)
		pos_bills = sum(cint(r.sales_bills) for r in rows if r.channel == "pos")
		dir_bills = sum(cint(r.sales_bills) for r in rows if r.channel == "direct")
		pos_gross = sum(flt(r.gross_sales) for r in rows if r.channel == "pos")
		dir_gross = sum(flt(r.gross_sales) for r in rows if r.channel == "direct")
		pos_net = sum(flt(r.net_sales) for r in rows if r.channel == "pos")
		dir_net = sum(flt(r.net_sales) for r in rows if r.channel == "direct")
		return {
			"gross_sales": flt(gross, 2),
			"sales_returns": flt(rets, 2),
			"net_sales": flt(net, 2),
			"discounts": flt(disc, 2),
			"sales_bills": s_bills,
			"return_bills": r_bills,
			"pos_bills": pos_bills,
			"direct_bills": dir_bills,
			"pos_net": flt(pos_net, 2),
			"direct_net": flt(dir_net, 2),
			"avg_ticket": flt(gross / s_bills, 2) if s_bills > 0 else 0.0,
			"pos_avg_ticket": flt(pos_gross / pos_bills, 2) if pos_bills > 0 else 0.0,
			"direct_avg_ticket": flt(dir_gross / dir_bills, 2) if dir_bills > 0 else 0.0,
			"return_rate_pct": flt((rets / gross) * 100.0, 1) if gross > ZERO_EPS else 0.0,
		}

	cur_tot = _rollup(cur_rows)
	prev_tot = _rollup(prev_rows)

	# 14-point sparklines
	spark_buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	sales_spark: list[float] = []
	bills_spark: list[float] = []
	ticket_spark: list[float] = []
	for bs, be in spark_buckets:
		b_net = 0.0
		b_gross = 0.0
		b_bills = 0
		for r in cur_rows:
			rd = getdate(r.posting_date)
			if bs <= rd <= be:
				b_net += flt(r.net_sales)
				b_gross += flt(r.gross_sales)
				b_bills += cint(r.sales_bills)
		sales_spark.append(flt(b_net, 2))
		bills_spark.append(float(b_bills))
		ticket_spark.append(flt(b_gross / b_bills, 2) if b_bills > 0 else 0.0)

	ret_diff_pp = flt(cur_tot["return_rate_pct"] - prev_tot["return_rate_pct"], 1)
	kpis = {
		"net_sales": {
			**compute_delta(cur_tot["net_sales"], prev_tot["net_sales"]),
			"gross_sales": cur_tot["gross_sales"],
			"discounts": cur_tot["discounts"],
			"pos_share_pct": (
				flt((max(cur_tot["pos_net"], 0.0) / cur_tot["net_sales"]) * 100.0, 1)
				if cur_tot["net_sales"] > ZERO_EPS
				else 0.0
			),
			"sparkline": sales_spark,
		},
		"sales_bills": {
			**compute_delta(cur_tot["sales_bills"], prev_tot["sales_bills"]),
			"pos_bills": cur_tot["pos_bills"],
			"direct_bills": cur_tot["direct_bills"],
			"return_bills": cur_tot["return_bills"],
			"sparkline": bills_spark,
		},
		"avg_ticket": {
			**compute_delta(cur_tot["avg_ticket"], prev_tot["avg_ticket"]),
			"pos_avg_ticket": cur_tot["pos_avg_ticket"],
			"direct_avg_ticket": cur_tot["direct_avg_ticket"],
			"sparkline": ticket_spark,
		},
		"return_rate": {
			"current": cur_tot["return_rate_pct"],
			"previous": prev_tot["return_rate_pct"],
			"diff_pp": ret_diff_pp,
			"direction": "up" if ret_diff_pp > 0.05 else ("down" if ret_diff_pp < -0.05 else "flat"),
			"return_bills": cur_tot["return_bills"],
			"return_value": cur_tot["sales_returns"],
		},
	}

	# 3. Ranked Branch Leaderboard
	branch_keys: list[str] = list(effective_branches)
	if include_unassigned:
		branch_keys.append(UNASSIGNED_BRANCH_KEY)
	for r in cur_rows + prev_rows:
		if r.branch_key not in branch_keys:
			branch_keys.append(r.branch_key)

	cur_by_br: dict[str, dict[str, Any]] = {}
	prev_by_br: dict[str, float] = {}
	for r in cur_rows:
		b = cur_by_br.setdefault(
			r.branch_key,
			{
				"gross_sales": 0.0,
				"sales_returns": 0.0,
				"net_sales": 0.0,
				"discounts": 0.0,
				"sales_bills": 0,
				"return_bills": 0,
				"pos_net": 0.0,
				"direct_net": 0.0,
			},
		)
		b["gross_sales"] += flt(r.gross_sales)
		b["sales_returns"] += flt(r.sales_returns)
		b["net_sales"] += flt(r.net_sales)
		b["discounts"] += flt(r.discounts)
		b["sales_bills"] += cint(r.sales_bills)
		b["return_bills"] += cint(r.return_bills)
		if r.channel == "pos":
			b["pos_net"] += flt(r.net_sales)
		else:
			b["direct_net"] += flt(r.net_sales)
	for r in prev_rows:
		prev_by_br[r.branch_key] = prev_by_br.get(r.branch_key, 0.0) + flt(r.net_sales)

	pos_net_total_br = sum(max(v["net_sales"], 0.0) for v in cur_by_br.values())
	branch_ranking: list[dict[str, Any]] = []
	for bk in branch_keys:
		v = cur_by_br.get(bk) or {
			"gross_sales": 0.0,
			"sales_returns": 0.0,
			"net_sales": 0.0,
			"discounts": 0.0,
			"sales_bills": 0,
			"return_bills": 0,
			"pos_net": 0.0,
			"direct_net": 0.0,
		}
		if bk == UNASSIGNED_BRANCH_KEY and v["sales_bills"] == 0 and v["return_bills"] == 0 and abs(v["net_sales"]) < ZERO_EPS:
			continue
		delta = compute_delta(v["net_sales"], prev_by_br.get(bk, 0.0))
		branch_ranking.append(
			{
				"branch_key": bk,
				"branch_label": UNASSIGNED_BRANCH_LABEL if bk == UNASSIGNED_BRANCH_KEY else bk,
				"is_unassigned": bk == UNASSIGNED_BRANCH_KEY,
				"gross_sales": flt(v["gross_sales"], 2),
				"sales_returns": flt(v["sales_returns"], 2),
				"net_sales": flt(v["net_sales"], 2),
				"discounts": flt(v["discounts"], 2),
				"sales_bills": v["sales_bills"],
				"return_bills": v["return_bills"],
				"avg_ticket": flt(v["gross_sales"] / v["sales_bills"], 2) if v["sales_bills"] > 0 else 0.0,
				"return_rate_pct": (
					flt((v["sales_returns"] / v["gross_sales"]) * 100.0, 1)
					if v["gross_sales"] > ZERO_EPS
					else 0.0
				),
				"delta_pct": delta["pct"],
				"delta_dir": delta["direction"],
				"share_pct": (
					flt((max(v["net_sales"], 0.0) / pos_net_total_br) * 100.0, 1)
					if pos_net_total_br > ZERO_EPS
					else 0.0
				),
			}
		)
	branch_ranking.sort(key=lambda x: (x["net_sales"], x["gross_sales"], x["sales_bills"]), reverse=True)
	for idx, row in enumerate(branch_ranking, start=1):
		row["rank"] = idx

	# 4. Ranked POS Profile Leaderboard
	cur_by_pp: dict[str, dict[str, Any]] = {}
	prev_by_pp: dict[str, float] = {}
	for r in cur_rows:
		pk = r.pos_profile_key
		p = cur_by_pp.setdefault(
			pk,
			{
				"branch_key": r.branch_key,
				"gross_sales": 0.0,
				"sales_returns": 0.0,
				"net_sales": 0.0,
				"sales_bills": 0,
				"return_bills": 0,
			},
		)
		p["gross_sales"] += flt(r.gross_sales)
		p["sales_returns"] += flt(r.sales_returns)
		p["net_sales"] += flt(r.net_sales)
		p["sales_bills"] += cint(r.sales_bills)
		p["return_bills"] += cint(r.return_bills)
	for r in prev_rows:
		prev_by_pp[r.pos_profile_key] = prev_by_pp.get(r.pos_profile_key, 0.0) + flt(r.net_sales)

	pos_net_total_pp = sum(max(v["net_sales"], 0.0) for v in cur_by_pp.values())
	pos_profile_ranking: list[dict[str, Any]] = []
	for pk, v in cur_by_pp.items():
		delta = compute_delta(v["net_sales"], prev_by_pp.get(pk, 0.0))
		br_key = pp_branch_lookup.get(pk) or v["branch_key"]
		pos_profile_ranking.append(
			{
				"pos_profile_key": pk,
				"pos_profile_label": NO_POS_PROFILE_LABEL if pk == NO_POS_PROFILE_KEY else pk,
				"is_direct": pk == NO_POS_PROFILE_KEY,
				"branch_label": UNASSIGNED_BRANCH_LABEL if br_key == UNASSIGNED_BRANCH_KEY else br_key,
				"gross_sales": flt(v["gross_sales"], 2),
				"sales_returns": flt(v["sales_returns"], 2),
				"net_sales": flt(v["net_sales"], 2),
				"sales_bills": v["sales_bills"],
				"return_bills": v["return_bills"],
				"avg_ticket": flt(v["gross_sales"] / v["sales_bills"], 2) if v["sales_bills"] > 0 else 0.0,
				"return_rate_pct": (
					flt((v["sales_returns"] / v["gross_sales"]) * 100.0, 1)
					if v["gross_sales"] > ZERO_EPS
					else 0.0
				),
				"delta_pct": delta["pct"],
				"delta_dir": delta["direction"],
				"share_pct": (
					flt((max(v["net_sales"], 0.0) / pos_net_total_pp) * 100.0, 1)
					if pos_net_total_pp > ZERO_EPS
					else 0.0
				),
			}
		)
	pos_profile_ranking.sort(key=lambda x: (x["net_sales"], x["gross_sales"], x["sales_bills"]), reverse=True)
	for idx, row in enumerate(pos_profile_ranking, start=1):
		row["rank"] = idx

	# 5. Cashier / Sales User Activity (1 batched User full_name lookup)
	cur_by_cashier: dict[str, dict[str, Any]] = {}
	for r in cur_rows:
		c = cur_by_cashier.setdefault(
			r.cashier,
			{
				"gross_sales": 0.0,
				"sales_returns": 0.0,
				"net_sales": 0.0,
				"sales_bills": 0,
				"return_bills": 0,
				"pos_bills": 0,
				"direct_bills": 0,
			},
		)
		c["gross_sales"] += flt(r.gross_sales)
		c["sales_returns"] += flt(r.sales_returns)
		c["net_sales"] += flt(r.net_sales)
		c["sales_bills"] += cint(r.sales_bills)
		c["return_bills"] += cint(r.return_bills)
		if r.channel == "pos":
			c["pos_bills"] += cint(r.sales_bills)
		else:
			c["direct_bills"] += cint(r.sales_bills)

	cashier_ids = list(cur_by_cashier.keys())
	user_full_names: dict[str, str] = {}
	if cashier_ids:
		for u in frappe.get_all(
			"User",
			filters={"name": ["in", cashier_ids]},
			fields=["name", "full_name"],
			ignore_permissions=True,
		):
			user_full_names[u.name] = (u.full_name or "").strip() or u.name

	cashiers: list[dict[str, Any]] = []
	for uid, v in cur_by_cashier.items():
		cashiers.append(
			{
				"user": uid,
				"full_name": user_full_names.get(uid, uid),
				"gross_sales": flt(v["gross_sales"], 2),
				"sales_returns": flt(v["sales_returns"], 2),
				"net_sales": flt(v["net_sales"], 2),
				"sales_bills": v["sales_bills"],
				"return_bills": v["return_bills"],
				"pos_bills": v["pos_bills"],
				"direct_bills": v["direct_bills"],
				"avg_ticket": flt(v["gross_sales"] / v["sales_bills"], 2) if v["sales_bills"] > 0 else 0.0,
				"return_rate_pct": (
					flt((v["sales_returns"] / v["gross_sales"]) * 100.0, 1)
					if v["gross_sales"] > ZERO_EPS
					else 0.0
				),
			}
		)
	cashiers.sort(key=lambda x: (x["net_sales"], x["gross_sales"], x["sales_bills"]), reverse=True)
	cashiers = cashiers[:15]

	# 6. Peak Trading Hours Heatmap (Saturday=0 .. Friday=6, Hours 00..23)
	hours_labels = [f"{h:02d}h" for h in range(24)]
	heat_cells_sales: list[list[Any]] = []
	heat_cells_bills: list[list[Any]] = []
	max_heat_sales = 0.0
	max_heat_bills = 0
	peak_slot: dict[str, Any] | None = None

	for r in heatmap_rows:
		dow = cint(r.dow)
		hr = cint(r.hr)
		if not (1 <= dow <= 7 and 0 <= hr <= 23):
			continue
		day_idx = 0 if dow == 7 else dow
		gs = flt(r.gross_sales, 2)
		b_cnt = cint(r.bills)
		heat_cells_sales.append([hr, day_idx, gs])
		heat_cells_bills.append([hr, day_idx, b_cnt])
		if gs > max_heat_sales:
			max_heat_sales = gs
			peak_slot = {
				"day": WEEKDAY_LABELS[day_idx],
				"hour": f"{hr:02d}:00",
				"gross_sales": gs,
				"bills": b_cnt,
			}
		if b_cnt > max_heat_bills:
			max_heat_bills = b_cnt

	return {
		"meta": {
			"company": resolved_company,
			"currency": currency,
			"from_date": str(start_dt),
			"to_date": str(end_dt),
			"compare_from_date": str(comp_start),
			"compare_to_date": str(comp_end),
			"compare_label": comp_label,
			"channel": selected_channel,
			"pos_profile": selected_pp,
			"customer_group": selected_cg,
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		},
		"filters": {
			"pos_profiles": pos_profile_options,
			"customer_groups": customer_group_options,
		},
		"kpis": kpis,
		"trajectory": _build_sales_trajectory(cur_rows, start_dt, end_dt),
		"payment_mix": payment_mix,
		"heatmap": {
			"days": WEEKDAY_LABELS,
			"hours": hours_labels,
			"sales_cells": heat_cells_sales,
			"bills_cells": heat_cells_bills,
			"max_sales": flt(max_heat_sales, 2),
			"max_bills": max_heat_bills,
			"peak_slot": peak_slot,
		},
		"branch_ranking": branch_ranking,
		"pos_profile_ranking": pos_profile_ranking,
		"cashiers": cashiers,
		"top_customers": top_customers,
		"item_groups": item_groups,
	}
