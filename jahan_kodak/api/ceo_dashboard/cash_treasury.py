from __future__ import annotations

from datetime import date
from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, today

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

AGING_BUCKETS: list[tuple[str, str, int | None, int | None]] = [
	("current", "Current (Not Due)", None, 0),
	("1_30", "1–30 Days", 1, 30),
	("31_60", "31–60 Days", 31, 60),
	("61_90", "61–90 Days", 61, 90),
	("90_plus", "90+ Days", 91, None),
]


def _format_acc_label(account_number: str | None, account_name: str | None, fallback: str) -> str:
	name = (account_name or fallback or "").strip()
	num = (account_number or "").strip()
	if num and not name.startswith(num):
		return f"{num} - {name}"
	return name


def _fetch_liquid_accounts_and_groups(
	company: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
	"""Return all leaf Cash/Bank accounts and group Cash/Bank accounts from ``tabAccount``."""
	rows = frappe.db.sql(
		"""
		SELECT
			a.name,
			a.account_number,
			a.account_name,
			a.parent_account,
			COALESCE(pa.account_number, '') AS parent_number,
			COALESCE(pa.account_name, a.parent_account, '') AS parent_name,
			a.account_type,
			COALESCE(NULLIF(TRIM(a.account_currency), ''), '') AS account_currency,
			a.is_group,
			a.disabled,
			a.lft,
			a.rgt
		FROM `tabAccount` a
		LEFT JOIN `tabAccount` pa ON pa.name = a.parent_account
		WHERE a.company = %s
			AND a.account_type IN ('Cash', 'Bank')
		ORDER BY a.lft ASC
		""",
		(company,),
		as_dict=True,
	)

	groups: list[dict[str, Any]] = []
	leaves: list[dict[str, Any]] = []
	for r in rows:
		rec = {
			"name": r.name,
			"label": _format_acc_label(r.account_number, r.account_name, r.name),
			"parent_account": r.parent_account or "",
			"parent_label": _format_acc_label(r.parent_number, r.parent_name, r.parent_account or "Root"),
			"account_type": r.account_type,
			"account_currency": r.account_currency,
			"disabled": cint(r.disabled),
			"lft": cint(r.lft),
			"rgt": cint(r.rgt),
		}
		if cint(r.is_group):
			groups.append(
				{
					"value": rec["name"],
					"label": rec["label"],
					"account_type": rec["account_type"],
					"lft": rec["lft"],
					"rgt": rec["rgt"],
				}
			)
		else:
			leaves.append(rec)

	return leaves, groups


def _fetch_liquid_opening_gl(
	company: str,
	account_names: list[str],
	prior_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> list[dict[str, Any]]:
	"""Batched opening balances (both base currency & account currency) per (account, branch)."""
	if not account_names:
		return []
	return frappe.db.sql(
		f"""
		SELECT
			gle.account,
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(gle.debit - gle.credit) AS base_bal,
			SUM(gle.debit_in_account_currency - gle.credit_in_account_currency) AS native_bal
		FROM `tabGL Entry` gle
		WHERE gle.company = %(company)s
			AND gle.is_cancelled = 0
			AND gle.posting_date <= %(prior_dt)s
			AND gle.account IN %(accounts)s
			AND {branch_where}
		GROUP BY gle.account, branch_key
		""",
		{
			**branch_params,
			"company": company,
			"prior_dt": str(prior_dt),
			"accounts": tuple(account_names),
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
		},
		as_dict=True,
	)


def _fetch_liquid_period_gl(
	company: str,
	account_names: list[str],
	start_dt: date,
	end_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> list[dict[str, Any]]:
	"""Batched period inflows/outflows (base & native currency) by (account, posting_date, branch)."""
	if not account_names:
		return []
	return frappe.db.sql(
		f"""
		SELECT
			gle.account,
			gle.posting_date,
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(gle.debit) AS base_inflow,
			SUM(gle.credit) AS base_outflow,
			SUM(gle.debit_in_account_currency) AS native_inflow,
			SUM(gle.credit_in_account_currency) AS native_outflow
		FROM `tabGL Entry` gle
		WHERE gle.company = %(company)s
			AND gle.is_cancelled = 0
			AND gle.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
			AND gle.account IN %(accounts)s
			AND {branch_where}
		GROUP BY gle.account, gle.posting_date, branch_key
		ORDER BY gle.posting_date ASC
		""",
		{
			**branch_params,
			"company": company,
			"start_dt": str(start_dt),
			"end_dt": str(end_dt),
			"accounts": tuple(account_names),
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
		},
		as_dict=True,
	)


def _fetch_ar_ap_gl_balances(
	company: str,
	end_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> tuple[float, float]:
	"""Return closing GL AR (Asset Receivable) and AP (Liability Payable) balances as of ``end_dt``."""
	row = frappe.db.sql(
		f"""
		SELECT
			SUM(
				CASE
					WHEN acc.root_type = 'Asset' AND acc.account_type = 'Receivable'
					THEN gle.debit - gle.credit
					ELSE 0
				END
			) AS ar_balance,
			SUM(
				CASE
					WHEN acc.root_type = 'Liability' AND acc.account_type = 'Payable'
					THEN gle.credit - gle.debit
					ELSE 0
				END
			) AS ap_balance
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.is_cancelled = 0
			AND gle.posting_date <= %(end_dt)s
			AND acc.account_type IN ('Receivable', 'Payable')
			AND {branch_where}
		""",
		{**branch_params, "company": company, "end_dt": str(end_dt)},
		as_dict=True,
	)[0]
	return flt(row.ar_balance, 2), flt(row.ap_balance, 2)


def _classify_overdue_bucket(overdue_days: int) -> str:
	if overdue_days <= 0:
		return "current"
	if overdue_days <= 30:
		return "1_30"
	if overdue_days <= 60:
		return "31_60"
	if overdue_days <= 90:
		return "61_90"
	return "90_plus"


def _fetch_open_invoices_aging(
	doctype: str,
	party_field: str,
	party_name_field: str,
	company: str,
	as_of_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
) -> dict[str, Any]:
	"""Compute invoice-level overdue aging buckets and Top 15 parties from live ``outstanding_amount``."""
	has_branch = frappe.db.has_column(doctype, "branch")
	b_where, b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="inv")
		if has_branch
		else ("1 = 1", {})
	)
	extra_where = ""
	if doctype == "Sales Invoice":
		extra_where = " AND COALESCE(inv.is_consolidated, 0) = 0"

	rows = frappe.db.sql(
		f"""
		SELECT
			inv.name,
			inv.{party_field} AS party,
			COALESCE(inv.{party_name_field}, inv.{party_field}) AS party_name,
			inv.posting_date,
			COALESCE(inv.due_date, inv.posting_date) AS due_date,
			inv.outstanding_amount
		FROM `tab{doctype}` inv
		WHERE inv.company = %(company)s
			AND inv.docstatus = 1
			AND inv.outstanding_amount > 0.005
			{extra_where}
			AND {b_where}
		""",
		{**b_params, "company": company},
		as_dict=True,
	)

	buckets: dict[str, float] = {k: 0.0 for k, _lbl, _lo, _hi in AGING_BUCKETS}
	party_map: dict[str, dict[str, Any]] = {}
	total_open = 0.0
	total_overdue = 0.0
	open_count = 0
	overdue_count = 0

	for r in rows:
		amt = flt(r.outstanding_amount, 2)
		if amt <= ZERO_EPS:
			continue
		due_dt = getdate(r.due_date or r.posting_date)
		overdue_days = (as_of_dt - due_dt).days
		b_key = _classify_overdue_bucket(overdue_days)
		buckets[b_key] += amt

		total_open += amt
		open_count += 1
		if overdue_days > 0:
			total_overdue += amt
			overdue_count += 1

		p = party_map.setdefault(
			r.party,
			{
				"party": r.party,
				"party_name": r.party_name or r.party,
				"open_invoices": 0,
				"overdue_invoices": 0,
				"overdue_amount": 0.0,
				"outstanding_amount": 0.0,
				"max_overdue_days": 0,
			},
		)
		p["open_invoices"] += 1
		p["outstanding_amount"] += amt
		if overdue_days > 0:
			p["overdue_invoices"] += 1
			p["overdue_amount"] += amt
			if overdue_days > p["max_overdue_days"]:
				p["max_overdue_days"] = overdue_days

	top_parties = sorted(
		party_map.values(),
		key=lambda x: (x["outstanding_amount"], x["overdue_amount"]),
		reverse=True,
	)[:15]
	for p in top_parties:
		p["outstanding_amount"] = flt(p["outstanding_amount"], 2)
		p["overdue_amount"] = flt(p["overdue_amount"], 2)

	return {
		"total_open": flt(total_open, 2),
		"total_overdue": flt(total_overdue, 2),
		"open_count": open_count,
		"overdue_count": overdue_count,
		"overdue_pct": flt((total_overdue / total_open) * 100.0, 1) if total_open > ZERO_EPS else 0.0,
		"buckets": {k: flt(v, 2) for k, v in buckets.items()},
		"top_parties": top_parties,
	}


def _build_cashflow_trajectory(
	period_rows: list[dict[str, Any]],
	opening_total: float,
	start_dt: date,
	end_dt: date,
) -> dict[str, Any]:
	"""Build Daily / Weekly / Monthly Inflows, Outflows, and Closing Balance trajectory."""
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
			buckets.append((cur.strftime("%d %b"), cur, w_end))
			cur = add_days(w_end, 1)
	else:
		granularity = "Monthly"
		cur = date(start_dt.year, start_dt.month, 1)
		while cur <= end_dt:
			next_m = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)
			m_end = min(add_days(next_m, -1), end_dt)
			m_start = max(cur, start_dt)
			buckets.append((cur.strftime("%b %Y"), m_start, m_end))
			cur = next_m

	labels: list[str] = []
	inflows: list[float] = []
	outflows: list[float] = []
	closing_balances: list[float] = []
	running = opening_total

	for lbl, bs, be in buckets:
		b_in = 0.0
		b_out = 0.0
		for r in period_rows:
			rd = getdate(r.posting_date)
			if bs <= rd <= be:
				b_in += flt(r.base_inflow)
				b_out += flt(r.base_outflow)
		running += b_in - b_out
		labels.append(lbl)
		inflows.append(flt(b_in, 2))
		outflows.append(flt(b_out, 2))
		closing_balances.append(flt(running, 2))

	return {
		"granularity": granularity,
		"labels": labels,
		"inflows": inflows,
		"outflows": outflows,
		"closing_balances": closing_balances,
	}


@frappe.whitelist()
def get_cash_and_treasury(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	compare_mode: str = "previous_period",
	branches: list[str] | str | None = None,
	account_type: str | None = None,
	account_currency: str | None = None,
	account_group: str | None = None,
) -> dict[str, Any]:
	"""Dashboard 5 — Cash, Liquidity & Treasury Intelligence (Multi-Currency & Branch-Wise).

	100% schema-backed via ``tabAccount`` (``account_type``, ``account_currency``,
	``lft..rgt``), ``tabGL Entry`` (both base currency and native account currency,
	scoped by ``Branch`` Accounting Dimension), and open ``Sales Invoice`` /
	``Purchase Invoice`` overdue aging.
	"""
	assert_tab_access("cash_treasury")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	base_currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	comp_start, comp_end, comp_label = resolve_comparison_range(start_dt, end_dt, compare_mode)
	prior_dt = add_days(start_dt, -1)
	as_of_dt = getdate(today())

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)
	branch_where, branch_params = build_gl_branch_where(effective_branches, include_unassigned)

	# 1. Load real Cash & Bank COA leaves and groups
	all_leaves, group_options = _fetch_liquid_accounts_and_groups(resolved_company)
	for leaf in all_leaves:
		if not leaf["account_currency"]:
			leaf["account_currency"] = base_currency

	currency_options = sorted({leaf["account_currency"] for leaf in all_leaves})

	selected_type = (account_type or "all").strip()
	if selected_type not in ("all", "Cash", "Bank"):
		selected_type = "all"

	selected_curr = (account_currency or "").strip()
	if selected_curr and selected_curr not in currency_options:
		selected_curr = ""

	selected_group = (account_group or "").strip()
	group_bounds: tuple[int, int] | None = None
	if selected_group:
		matched_grp = next((g for g in group_options if g["value"] == selected_group), None)
		if matched_grp:
			group_bounds = (matched_grp["lft"], matched_grp["rgt"])
		else:
			selected_group = ""

	# Filter leaf accounts strictly against real COA fields
	filtered_leaves: list[dict[str, Any]] = []
	for leaf in all_leaves:
		if selected_type != "all" and leaf["account_type"] != selected_type:
			continue
		if selected_curr and leaf["account_currency"] != selected_curr:
			continue
		if group_bounds:
			if not (group_bounds[0] <= leaf["lft"] and leaf["rgt"] <= group_bounds[1]):
				continue
		filtered_leaves.append(leaf)

	leaf_by_name = {a["name"]: a for a in filtered_leaves}
	leaf_names = list(leaf_by_name.keys())

	# 2. Batched data fetches (zero N+1)
	opening_rows = _fetch_liquid_opening_gl(
		resolved_company, leaf_names, prior_dt, branch_where, branch_params
	)
	period_rows = _fetch_liquid_period_gl(
		resolved_company, leaf_names, start_dt, end_dt, branch_where, branch_params
	)
	comp_period_rows = _fetch_liquid_period_gl(
		resolved_company, leaf_names, comp_start, comp_end, branch_where, branch_params
	)
	ar_gl_balance, ap_gl_balance = _fetch_ar_ap_gl_balances(
		resolved_company, end_dt, branch_where, branch_params
	)
	ar_aging = _fetch_open_invoices_aging(
		"Sales Invoice",
		"customer",
		"customer_name",
		resolved_company,
		as_of_dt,
		effective_branches,
		include_unassigned,
	)
	ap_aging = _fetch_open_invoices_aging(
		"Purchase Invoice",
		"supplier",
		"supplier_name",
		resolved_company,
		as_of_dt,
		effective_branches,
		include_unassigned,
	)

	# 3. Single-pass aggregation across accounts, currencies, branches, groups, and Cash vs Bank
	acc_ledger: dict[str, dict[str, Any]] = {}
	for a in filtered_leaves:
		acc_ledger[a["name"]] = {
			"account": a["name"],
			"label": a["label"],
			"parent_account": a["parent_account"],
			"parent_label": a["parent_label"],
			"account_type": a["account_type"],
			"account_currency": a["account_currency"],
			"disabled": a["disabled"],
			"opening_base": 0.0,
			"inflow_base": 0.0,
			"outflow_base": 0.0,
			"closing_base": 0.0,
			"opening_native": 0.0,
			"inflow_native": 0.0,
			"outflow_native": 0.0,
			"closing_native": 0.0,
		}

	by_branch_bal: dict[str, float] = {}

	for r in opening_rows:
		entry = acc_ledger.get(r.account)
		if not entry:
			continue
		b_val = flt(r.base_bal)
		n_val = flt(r.native_bal)
		entry["opening_base"] += b_val
		entry["closing_base"] += b_val
		entry["opening_native"] += n_val
		entry["closing_native"] += n_val
		by_branch_bal[r.branch_key] = by_branch_bal.get(r.branch_key, 0.0) + b_val

	total_inflow = 0.0
	total_outflow = 0.0
	for r in period_rows:
		entry = acc_ledger.get(r.account)
		if not entry:
			continue
		b_in = flt(r.base_inflow)
		b_out = flt(r.base_outflow)
		n_in = flt(r.native_inflow)
		n_out = flt(r.native_outflow)
		entry["inflow_base"] += b_in
		entry["outflow_base"] += b_out
		entry["closing_base"] += b_in - b_out
		entry["inflow_native"] += n_in
		entry["outflow_native"] += n_out
		entry["closing_native"] += n_in - n_out
		total_inflow += b_in
		total_outflow += b_out
		by_branch_bal[r.branch_key] = by_branch_bal.get(r.branch_key, 0.0) + (b_in - b_out)

	comp_net_flow = sum(flt(r.base_inflow) - flt(r.base_outflow) for r in comp_period_rows)
	cur_net_flow = flt(total_inflow - total_outflow, 2)

	opening_total = flt(sum(e["opening_base"] for e in acc_ledger.values()), 2)
	closing_total = flt(sum(e["closing_base"] for e in acc_ledger.values()), 2)
	cash_total = flt(
		sum(e["closing_base"] for e in acc_ledger.values() if e["account_type"] == "Cash"), 2
	)
	bank_total = flt(
		sum(e["closing_base"] for e in acc_ledger.values() if e["account_type"] == "Bank"), 2
	)

	# 14-point sparklines (Closing Balance & Net Cash Flow)
	spark_buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	running_bal = opening_total
	bal_spark: list[float] = []
	flow_spark: list[float] = []
	for bs, be in spark_buckets:
		b_net = sum(
			flt(r.base_inflow) - flt(r.base_outflow)
			for r in period_rows
			if bs <= getdate(r.posting_date) <= be
		)
		running_bal += b_net
		bal_spark.append(flt(running_bal, 2))
		flow_spark.append(flt(b_net, 2))

	# 4. Multi-Currency Holdings Summary & Liquidity Breakdowns
	curr_summary_map: dict[str, dict[str, Any]] = {}
	group_bal_map: dict[str, float] = {}
	type_bal_map: dict[str, float] = {"Cash": 0.0, "Bank": 0.0}

	pos_total_bal = sum(max(e["closing_base"], 0.0) for e in acc_ledger.values())
	account_matrix: list[dict[str, Any]] = []

	for e in acc_ledger.values():
		cb = flt(e["closing_base"], 2)
		cn = flt(e["closing_native"], 2)
		curr = e["account_currency"]

		cs = curr_summary_map.setdefault(
			curr,
			{"currency": curr, "native_balance": 0.0, "base_balance": 0.0, "account_count": 0},
		)
		cs["native_balance"] += cn
		cs["base_balance"] += cb
		cs["account_count"] += 1

		if cb > ZERO_EPS:
			group_bal_map[e["parent_label"]] = group_bal_map.get(e["parent_label"], 0.0) + cb
			type_bal_map[e["account_type"]] = type_bal_map.get(e["account_type"], 0.0) + cb

		is_active = (
			abs(e["opening_base"]) > ZERO_EPS
			or abs(e["inflow_base"]) > ZERO_EPS
			or abs(e["outflow_base"]) > ZERO_EPS
			or abs(cb) > ZERO_EPS
		)
		account_matrix.append(
			{
				"account": e["account"],
				"label": e["label"],
				"parent_label": e["parent_label"],
				"account_type": e["account_type"],
				"account_currency": curr,
				"opening_base": flt(e["opening_base"], 2),
				"inflow_base": flt(e["inflow_base"], 2),
				"outflow_base": flt(e["outflow_base"], 2),
				"closing_base": cb,
				"closing_native": cn,
				"is_active": is_active,
				"share_pct": (
					flt((max(cb, 0.0) / pos_total_bal) * 100.0, 1) if pos_total_bal > ZERO_EPS else 0.0
				),
			}
		)

	account_matrix.sort(
		key=lambda r: (1 if r["is_active"] else 0, r["closing_base"], r["inflow_base"]), reverse=True
	)

	currency_holdings = sorted(
		[
			{
				"currency": v["currency"],
				"native_balance": flt(v["native_balance"], 2),
				"base_balance": flt(v["base_balance"], 2),
				"account_count": v["account_count"],
				"share_pct": (
					flt((max(v["base_balance"], 0.0) / pos_total_bal) * 100.0, 1)
					if pos_total_bal > ZERO_EPS
					else 0.0
				),
			}
			for v in curr_summary_map.values()
		],
		key=lambda x: x["base_balance"],
		reverse=True,
	)

	breakdowns = {
		"currency": [
			{"label": c["currency"], "value": max(c["base_balance"], 0.0), "native": c["native_balance"]}
			for c in currency_holdings
			if c["base_balance"] > ZERO_EPS
		],
		"account_group": [
			{"label": k, "value": flt(v, 2)}
			for k, v in sorted(group_bal_map.items(), key=lambda kv: kv[1], reverse=True)
			if v > ZERO_EPS
		],
		"branch": [
			{
				"label": UNASSIGNED_BRANCH_LABEL if bk == UNASSIGNED_BRANCH_KEY else bk,
				"value": flt(val, 2),
			}
			for bk, val in sorted(by_branch_bal.items(), key=lambda kv: kv[1], reverse=True)
			if val > ZERO_EPS
		],
		"account_type": [
			{"label": k, "value": flt(v, 2)}
			for k, v in type_bal_map.items()
			if v > ZERO_EPS
		],
	}

	# 5. KPIs & Aging Chart Payload
	kpis = {
		"total_liquidity": {
			**compute_delta(closing_total, opening_total),
			"cash_total": cash_total,
			"bank_total": bank_total,
			"active_accounts": sum(1 for a in account_matrix if a["is_active"]),
			"total_accounts": len(account_matrix),
			"sparkline": bal_spark,
		},
		"net_cash_flow": {
			**compute_delta(cur_net_flow, comp_net_flow),
			"inflows": flt(total_inflow, 2),
			"outflows": flt(total_outflow, 2),
			"sparkline": flow_spark,
		},
		"accounts_receivable": {
			"gl_balance": ar_gl_balance,
			"open_invoices_total": ar_aging["total_open"],
			"overdue_amount": ar_aging["total_overdue"],
			"overdue_pct": ar_aging["overdue_pct"],
			"open_count": ar_aging["open_count"],
			"overdue_count": ar_aging["overdue_count"],
		},
		"accounts_payable": {
			"gl_balance": ap_gl_balance,
			"open_bills_total": ap_aging["total_open"],
			"overdue_amount": ap_aging["total_overdue"],
			"overdue_pct": ap_aging["overdue_pct"],
			"open_count": ap_aging["open_count"],
			"overdue_count": ap_aging["overdue_count"],
			"net_ar_ap_gap": flt(ar_gl_balance - ap_gl_balance, 2),
		},
	}

	aging_chart = {
		"labels": [lbl for _k, lbl, _lo, _hi in AGING_BUCKETS],
		"ar_values": [ar_aging["buckets"][k] for k, _lbl, _lo, _hi in AGING_BUCKETS],
		"ap_values": [ap_aging["buckets"][k] for k, _lbl, _lo, _hi in AGING_BUCKETS],
		"ar_total": ar_aging["total_open"],
		"ap_total": ap_aging["total_open"],
		"net_open_gap": flt(ar_aging["total_open"] - ap_aging["total_open"], 2),
	}

	return {
		"meta": {
			"company": resolved_company,
			"currency": base_currency,
			"from_date": str(start_dt),
			"to_date": str(end_dt),
			"as_of_date": str(as_of_dt),
			"compare_from_date": str(comp_start),
			"compare_to_date": str(comp_end),
			"compare_label": comp_label,
			"account_type": selected_type,
			"account_currency": selected_curr,
			"account_group": selected_group,
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		},
		"filters": {
			"currencies": currency_options,
			"account_groups": group_options,
		},
		"kpis": kpis,
		"currency_holdings": currency_holdings,
		"cashflow_trajectory": _build_cashflow_trajectory(
			period_rows, opening_total, start_dt, end_dt
		),
		"breakdowns": breakdowns,
		"account_matrix": account_matrix,
		"aging_chart": aging_chart,
		"top_receivables": ar_aging["top_parties"],
		"top_payables": ap_aging["top_parties"],
	}
