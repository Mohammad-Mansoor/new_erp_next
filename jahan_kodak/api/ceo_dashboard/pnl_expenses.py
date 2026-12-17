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


def _get_expense_groups(company: str) -> list[dict[str, Any]]:
	"""Return real Expense group accounts from ``tabAccount`` ordered by COA tree (``lft``)."""
	rows = frappe.db.sql(
		"""
		SELECT name, account_number, account_name, parent_account, lft, rgt
		FROM `tabAccount`
		WHERE company = %s AND root_type = 'Expense' AND is_group = 1
		ORDER BY lft ASC
		""",
		(company,),
		as_dict=True,
	)
	out: list[dict[str, Any]] = []
	for r in rows:
		label = (
			f"{r.account_number} - {r.account_name}"
			if r.account_number and not (r.account_name or "").startswith(str(r.account_number))
			else (r.account_name or r.name)
		)
		out.append({"value": r.name, "label": label, "lft": cint(r.lft), "rgt": cint(r.rgt)})
	return out


def _fetch_pnl_account_gl(
	company: str,
	start_dt: date,
	end_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> list[dict[str, Any]]:
	"""Single batched GL query across Income and Expense accounts by account, date, and branch."""
	return frappe.db.sql(
		f"""
		SELECT
			gle.account,
			acc.account_number,
			acc.account_name,
			acc.parent_account,
			acc.root_type,
			COALESCE(acc.account_type, '') AS account_type,
			acc.lft,
			acc.rgt,
			gle.posting_date,
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(gle.debit) AS debit,
			SUM(gle.credit) AS credit
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
			AND gle.is_cancelled = 0
			AND gle.voucher_type != 'Period Closing Voucher'
			AND acc.root_type IN ('Income', 'Expense')
			AND {branch_where}
		GROUP BY
			gle.account, acc.account_number, acc.account_name, acc.parent_account,
			acc.root_type, acc.account_type, acc.lft, acc.rgt, gle.posting_date, branch_key
		ORDER BY gle.posting_date ASC
		""",
		{
			**branch_params,
			"company": company,
			"start_dt": str(start_dt),
			"end_dt": str(end_dt),
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
		},
		as_dict=True,
	)


def _fetch_annual_budgets_by_account(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	is_branch_restricted: bool,
) -> dict[str, float]:
	"""Return submitted ERPNext ``Budget`` amounts per Expense account for overlapping Fiscal Years."""
	if not frappe.db.table_exists("Budget") or not frappe.db.table_exists("Budget Account"):
		return {}

	fys = frappe.db.sql(
		"""
		SELECT name
		FROM `tabFiscal Year`
		WHERE disabled = 0
			AND year_start_date <= %s
			AND year_end_date >= %s
		""",
		(str(end_dt), str(start_dt)),
		pluck="name",
	)
	if not fys:
		return {}

	has_budget_branch = frappe.db.has_column("Budget", "branch")
	conditions = [
		"b.company = %(company)s",
		"b.docstatus = 1",
		"b.fiscal_year IN %(fys)s",
	]
	params: dict[str, Any] = {"company": company, "fys": tuple(fys)}

	if has_budget_branch and (is_branch_restricted or not include_unassigned):
		if effective_branches:
			conditions.append("b.budget_against = 'Branch'")
			conditions.append("b.branch IN %(branches)s")
			params["branches"] = tuple(effective_branches)
		else:
			return {}

	rows = frappe.db.sql(
		f"""
		SELECT ba.account, SUM(ba.budget_amount) AS budget_amount
		FROM `tabBudget` b
		INNER JOIN `tabBudget Account` ba ON ba.parent = b.name
		WHERE {" AND ".join(conditions)}
		GROUP BY ba.account
		""",
		params,
		as_dict=True,
	)
	return {r.account: flt(r.budget_amount, 2) for r in rows if flt(r.budget_amount) > 0}


def _build_time_buckets(start_dt: date, end_dt: date) -> tuple[str, list[tuple[str, str, date, date]]]:
	"""Auto-select Daily / Weekly / Monthly buckets matching Executive Overview cadence."""
	span_days = (end_dt - start_dt).days + 1
	if span_days <= 35:
		granularity = "Daily"
		buckets: list[tuple[str, str, date, date]] = []
		cur = start_dt
		while cur <= end_dt:
			buckets.append((str(cur), cur.strftime("%d %b"), cur, cur))
			cur = add_days(cur, 1)
		return granularity, buckets

	if span_days <= 120:
		granularity = "Weekly"
		buckets = []
		cur = start_dt
		idx = 1
		while cur <= end_dt:
			wend = min(add_days(cur, 6), end_dt)
			buckets.append((f"w_{idx}", cur.strftime("%d %b"), cur, wend))
			cur = add_days(wend, 1)
			idx += 1
		return granularity, buckets

	granularity = "Monthly"
	buckets = []
	cur = date(start_dt.year, start_dt.month, 1)
	while cur <= end_dt:
		next_m = date(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1)
		mend = min(add_days(next_m, -1), end_dt)
		mstart = max(cur, start_dt)
		buckets.append((cur.strftime("%Y-%m"), cur.strftime("%b %Y"), mstart, mend))
		cur = next_m
	return granularity, buckets


def _format_account_display(account_number: str | None, account_name: str | None, account: str) -> str:
	name = account_name or account
	if account_number and not name.startswith(str(account_number)):
		return f"{account_number} - {name}"
	return name


@frappe.whitelist()
def get_pnl_and_expenses(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	compare_mode: str = "previous_period",
	branches: list[str] | str | None = None,
	expense_group: str | None = None,
	include_cogs: int | bool = 0,
) -> dict[str, Any]:
	"""Dashboard 2 — Profit, Loss & Expense Intelligence (General & Branch-Wise).

	100% schema-backed via ``tabGL Entry``, ``tabAccount`` (COA nested-set ``lft``/``rgt``),
	``Branch`` Accounting Dimension, and optional ERPNext ``tabBudget`` records.
	"""
	assert_tab_access("pnl_expenses")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	comp_start, comp_end, comp_label = resolve_comparison_range(start_dt, end_dt, compare_mode)

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)
	branch_where, branch_params = build_gl_branch_where(effective_branches, include_unassigned)

	expense_groups = _get_expense_groups(resolved_company)
	selected_group = (expense_group or "").strip()
	group_bounds: tuple[int, int] | None = None
	if selected_group:
		matched = next((g for g in expense_groups if g["value"] == selected_group), None)
		if matched:
			group_bounds = (matched["lft"], matched["rgt"])
		else:
			selected_group = ""

	include_cogs_flag = bool(cint(include_cogs))

	# Fetch Current & Comparison Period GL rows in 2 single batched queries
	cur_rows = _fetch_pnl_account_gl(resolved_company, start_dt, end_dt, branch_where, branch_params)
	prev_rows = _fetch_pnl_account_gl(resolved_company, comp_start, comp_end, branch_where, branch_params)

	# Lookup map for clean parent group labels (no extra SQL per row)
	parent_names = {
		r["name"]: _format_account_display(r["account_number"], r["account_name"], r["name"])
		for r in frappe.get_all(
			"Account",
			filters={"company": resolved_company, "root_type": "Expense", "is_group": 1},
			fields=["name", "account_number", "account_name"],
			ignore_permissions=True,
		)
	}

	def _is_in_expense_filter(row: dict[str, Any]) -> bool:
		if row["root_type"] != "Expense":
			return False
		if not include_cogs_flag and row["account_type"] == "Cost of Goods Sold":
			return False
		if group_bounds is not None:
			lft = cint(row["lft"])
			rgt = cint(row["rgt"])
			if not (group_bounds[0] <= lft and rgt <= group_bounds[1]):
				return False
		return True

	# Aggregate P&L Totals + Branch Matrix + Account Expense Ledger
	def _aggregate_period(rows: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
		totals = {
			"gross_sales": 0.0,
			"sales_returns": 0.0,
			"net_revenue": 0.0,
			"cogs": 0.0,
			"opex": 0.0,
			"total_expense": 0.0,
			"filtered_expense": 0.0,
		}
		by_branch: dict[str, dict[str, float]] = {}
		by_exp_acc: dict[str, dict[str, Any]] = {}

		for r in rows:
			debit = flt(r.debit)
			credit = flt(r.credit)
			bk = r.branch_key
			b = by_branch.setdefault(
				bk,
				{"net_revenue": 0.0, "cogs": 0.0, "opex": 0.0, "total_expense": 0.0},
			)

			if r.root_type == "Income":
				net_inc = credit - debit
				totals["gross_sales"] += credit
				totals["sales_returns"] += debit
				totals["net_revenue"] += net_inc
				b["net_revenue"] += net_inc
			else:
				exp_amt = debit - credit
				totals["total_expense"] += exp_amt
				b["total_expense"] += exp_amt
				if r.account_type == "Cost of Goods Sold":
					totals["cogs"] += exp_amt
					b["cogs"] += exp_amt
				else:
					totals["opex"] += exp_amt
					b["opex"] += exp_amt

				if _is_in_expense_filter(r):
					totals["filtered_expense"] += exp_amt
					acc_entry = by_exp_acc.setdefault(
						r.account,
						{
							"account": r.account,
							"account_number": r.account_number or "",
							"account_name": r.account_name or r.account,
							"display_name": _format_account_display(r.account_number, r.account_name, r.account),
							"parent_account": r.parent_account or "",
							"parent_label": parent_names.get(r.parent_account or "", r.parent_account or ""),
							"account_type": r.account_type or "",
							"amount": 0.0,
						},
					)
					acc_entry["amount"] += exp_amt

		totals["gross_profit"] = flt(totals["net_revenue"] - totals["cogs"], 2)
		totals["net_profit"] = flt(totals["net_revenue"] - totals["total_expense"], 2)
		rev = totals["net_revenue"]
		totals["gross_margin_pct"] = flt((totals["gross_profit"] / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0
		totals["opex_ratio_pct"] = flt((totals["opex"] / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0
		totals["net_margin_pct"] = flt((totals["net_profit"] / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0
		return totals, by_branch, by_exp_acc

	cur_totals, cur_by_branch, cur_exp_accs = _aggregate_period(cur_rows)
	prev_totals, prev_by_branch, prev_exp_accs = _aggregate_period(prev_rows)

	# Sparklines for Gross Profit, Operating Expenses, and Net Profit
	spark_buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	n_sp = len(spark_buckets)
	gp_spark = [0.0] * n_sp
	opex_spark = [0.0] * n_sp
	np_spark = [0.0] * n_sp
	for r in cur_rows:
		pdate = getdate(r.posting_date)
		inc = (flt(r.credit) - flt(r.debit)) if r.root_type == "Income" else 0.0
		cogs = (flt(r.debit) - flt(r.credit)) if r.account_type == "Cost of Goods Sold" else 0.0
		opex = (
			(flt(r.debit) - flt(r.credit))
			if (r.root_type == "Expense" and r.account_type != "Cost of Goods Sold")
			else 0.0
		)
		tot_exp = (flt(r.debit) - flt(r.credit)) if r.root_type == "Expense" else 0.0
		for i, (bs, be) in enumerate(spark_buckets):
			if bs <= pdate <= be:
				gp_spark[i] += inc - cogs
				opex_spark[i] += opex
				np_spark[i] += inc - tot_exp
				break

	# Branch Profitability & Overhead Efficiency Matrix
	branch_keys = list(effective_branches)
	unassigned_cur = cur_by_branch.get(UNASSIGNED_BRANCH_KEY) or {}
	if include_unassigned and (
		abs(flt(unassigned_cur.get("net_revenue"))) >= ZERO_EPS
		or abs(flt(unassigned_cur.get("total_expense"))) >= ZERO_EPS
	):
		branch_keys.append(UNASSIGNED_BRANCH_KEY)

	total_pos_profit = sum(
		max(flt((cur_by_branch.get(k) or {}).get("net_revenue", 0.0)) - flt((cur_by_branch.get(k) or {}).get("total_expense", 0.0)), 0.0)
		for k in branch_keys
	)

	branch_matrix: list[dict[str, Any]] = []
	for bk in branch_keys:
		c = cur_by_branch.get(bk) or {}
		p = prev_by_branch.get(bk) or {}
		rev = flt(c.get("net_revenue", 0.0), 2)
		cogs = flt(c.get("cogs", 0.0), 2)
		opex = flt(c.get("opex", 0.0), 2)
		tot_exp = flt(c.get("total_expense", 0.0), 2)
		gp = flt(rev - cogs, 2)
		np = flt(rev - tot_exp, 2)
		prev_np = flt(flt(p.get("net_revenue", 0.0)) - flt(p.get("total_expense", 0.0)), 2)
		np_delta = compute_delta(np, prev_np)

		branch_matrix.append(
			{
				"branch_key": bk,
				"branch_label": UNASSIGNED_BRANCH_LABEL if bk == UNASSIGNED_BRANCH_KEY else bk,
				"is_unassigned": bk == UNASSIGNED_BRANCH_KEY,
				"net_revenue": rev,
				"cogs": cogs,
				"gross_profit": gp,
				"gross_margin_pct": flt((gp / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
				"opex": opex,
				"opex_per_100_sales": flt((opex / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
				"total_expense": tot_exp,
				"net_profit": np,
				"net_margin_pct": flt((np / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
				"prior_net_profit": prev_np,
				"profit_delta_pct": np_delta["pct"],
				"profit_delta_dir": np_delta["direction"],
				"profit_share_pct": flt((max(np, 0.0) / total_pos_profit) * 100.0, 1) if total_pos_profit > ZERO_EPS else 0.0,
			}
		)

	# Rank Branch Matrix Top-to-Bottom by Net Profit
	branch_matrix.sort(key=lambda x: (x["net_profit"], x["net_revenue"]), reverse=True)
	for idx, row in enumerate(branch_matrix, start=1):
		row["rank"] = idx

	top_profit_branch = None
	non_unassigned = [b for b in branch_matrix if not b["is_unassigned"] and (abs(b["net_profit"]) >= ZERO_EPS or abs(b["net_revenue"]) >= ZERO_EPS)]
	if non_unassigned:
		top_profit_branch = {
			"branch": non_unassigned[0]["branch_label"],
			"net_profit": non_unassigned[0]["net_profit"],
			"net_margin_pct": non_unassigned[0]["net_margin_pct"],
		}

	# Complete Expense Ledger Variance + Budget Table
	budgets = _fetch_annual_budgets_by_account(
		resolved_company, start_dt, end_dt, effective_branches, include_unassigned, scope["is_restricted"]
	)
	all_exp_keys = set(cur_exp_accs.keys()) | set(prev_exp_accs.keys())
	total_filtered_exp = flt(cur_totals["filtered_expense"], 2)
	cur_rev = flt(cur_totals["net_revenue"], 2)

	expense_ledger: list[dict[str, Any]] = []
	for acc in all_exp_keys:
		info = cur_exp_accs.get(acc) or prev_exp_accs[acc]
		cur_amt = flt((cur_exp_accs.get(acc) or {}).get("amount", 0.0), 2)
		prev_amt = flt((prev_exp_accs.get(acc) or {}).get("amount", 0.0), 2)
		if abs(cur_amt) < ZERO_EPS and abs(prev_amt) < ZERO_EPS:
			continue
		delta = compute_delta(cur_amt, prev_amt)
		ann_budget = flt(budgets.get(acc, 0.0), 2)
		budget_pct = flt((cur_amt / ann_budget) * 100.0, 1) if ann_budget > ZERO_EPS else None

		expense_ledger.append(
			{
				"account": info["account"],
				"account_number": info["account_number"],
				"account_name": info["account_name"],
				"display_name": info["display_name"],
				"parent_label": info["parent_label"],
				"account_type": info["account_type"],
				"current": cur_amt,
				"previous": prev_amt,
				"diff": delta["diff"],
				"delta_pct": delta["pct"],
				"delta_dir": delta["direction"],
				"share_pct": flt((cur_amt / total_filtered_exp) * 100.0, 1) if abs(total_filtered_exp) >= ZERO_EPS else 0.0,
				"pct_of_revenue": flt((cur_amt / cur_rev) * 100.0, 1) if abs(cur_rev) >= ZERO_EPS else 0.0,
				"annual_budget": ann_budget if ann_budget > ZERO_EPS else None,
				"budget_utilization_pct": budget_pct,
			}
		)

	expense_ledger.sort(key=lambda x: (x["current"], abs(x["previous"])), reverse=True)
	has_any_budget = any(e["annual_budget"] is not None for e in expense_ledger)

	positive_expenses = [e for e in expense_ledger if e["current"] > ZERO_EPS]
	top_expense_account = (
		{
			"account": positive_expenses[0]["account"],
			"display_name": positive_expenses[0]["display_name"],
			"amount": positive_expenses[0]["current"],
			"share_pct": positive_expenses[0]["share_pct"],
		}
		if positive_expenses
		else None
	)

	# Top 8 Expense Accounts for horizontal breakdown chart
	top_expense_chart = [
		{
			"account": e["account"],
			"label": e["account_name"],
			"display_name": e["display_name"],
			"amount": e["current"],
			"share_pct": e["share_pct"],
			"delta_pct": e["delta_pct"],
		}
		for e in positive_expenses[:8]
	]
	if len(positive_expenses) > 8:
		rest_sum = flt(sum(e["current"] for e in positive_expenses[8:]), 2)
		if rest_sum > ZERO_EPS:
			top_expense_chart.append(
				{
					"account": "",
					"label": "Other Expense Accounts",
					"display_name": "Other Expense Accounts",
					"amount": rest_sum,
					"share_pct": flt((rest_sum / total_filtered_exp) * 100.0, 1) if abs(total_filtered_exp) >= ZERO_EPS else 0.0,
					"delta_pct": 0.0,
				}
			)

	# Stacked Expense Composition (Top 5 real accounts + Other) & Net Margin % Trend Over Time
	granularity, buckets = _build_time_buckets(start_dt, end_dt)
	top5_accs = [e["account"] for e in positive_expenses[:5]]
	top5_labels = {e["account"]: e["account_name"] for e in positive_expenses[:5]}
	has_other_series = len(positive_expenses) > 5

	series_keys = list(top5_accs) + (["__OTHER__"] if has_other_series else [])
	exp_buckets: dict[str, list[float]] = {k: [0.0] * len(buckets) for k in series_keys}
	rev_buckets = [0.0] * len(buckets)
	tot_exp_buckets = [0.0] * len(buckets)

	for r in cur_rows:
		pdate = getdate(r.posting_date)
		b_idx = None
		for i, (_, _, bs, be) in enumerate(buckets):
			if bs <= pdate <= be:
				b_idx = i
				break
		if b_idx is None:
			continue

		if r.root_type == "Income":
			rev_buckets[b_idx] += flt(r.credit) - flt(r.debit)
		else:
			amt = flt(r.debit) - flt(r.credit)
			tot_exp_buckets[b_idx] += amt
			if _is_in_expense_filter(r):
				if r.account in top5_labels:
					exp_buckets[r.account][b_idx] += amt
				elif has_other_series:
					exp_buckets["__OTHER__"][b_idx] += amt

	margin_pct_buckets: list[float] = []
	for i in range(len(buckets)):
		rv = rev_buckets[i]
		np_i = rv - tot_exp_buckets[i]
		margin_pct_buckets.append(flt((np_i / rv) * 100.0, 1) if abs(rv) >= ZERO_EPS else 0.0)

	expense_trend = {
		"granularity": granularity,
		"labels": [b[1] for b in buckets],
		"expense_series": [
			{
				"key": k,
				"name": "Other Expenses" if k == "__OTHER__" else top5_labels[k],
				"values": [flt(v, 2) for v in exp_buckets[k]],
			}
			for k in series_keys
		],
		"net_margin_pct": margin_pct_buckets,
	}

	kpis = {
		"gross_profit": {
			**compute_delta(cur_totals["gross_profit"], prev_totals["gross_profit"]),
			"margin_pct": cur_totals["gross_margin_pct"],
			"margin_delta_pp": flt(cur_totals["gross_margin_pct"] - prev_totals["gross_margin_pct"], 1),
			"cogs": flt(cur_totals["cogs"], 2),
			"net_revenue": flt(cur_totals["net_revenue"], 2),
			"sparkline": [flt(x, 2) for x in gp_spark],
		},
		"operating_expenses": {
			**compute_delta(cur_totals["opex"], prev_totals["opex"]),
			"opex_ratio_pct": cur_totals["opex_ratio_pct"],
			"filtered_expense": total_filtered_exp,
			"total_expense": flt(cur_totals["total_expense"], 2),
			"sparkline": [flt(x, 2) for x in opex_spark],
		},
		"net_profit": {
			**compute_delta(cur_totals["net_profit"], prev_totals["net_profit"]),
			"margin_pct": cur_totals["net_margin_pct"],
			"margin_delta_pp": flt(cur_totals["net_margin_pct"] - prev_totals["net_margin_pct"], 1),
			"sparkline": [flt(x, 2) for x in np_spark],
		},
		"top_driver": {
			"top_expense_account": top_expense_account,
			"top_profit_branch": top_profit_branch,
			"active_expense_accounts": len(positive_expenses),
		},
	}

	return {
		"meta": {
			"company": resolved_company,
			"currency": currency,
			"from_date": str(start_dt),
			"to_date": str(end_dt),
			"compare_from_date": str(comp_start),
			"compare_to_date": str(comp_end),
			"compare_label": comp_label,
			"expense_group": selected_group,
			"include_cogs": include_cogs_flag,
			"has_any_budget": has_any_budget,
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		},
		"expense_groups": expense_groups,
		"kpis": kpis,
		"branch_matrix": branch_matrix,
		"top_expense_chart": top_expense_chart,
		"expense_trend": expense_trend,
		"expense_ledger": expense_ledger,
	}
