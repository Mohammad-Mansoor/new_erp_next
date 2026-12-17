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


def _build_warehouse_branch_where(
	company: str,
	effective_branches: list[str],
	include_unassigned: bool,
	*,
	alias: str = "w",
) -> tuple[str, dict[str, Any]]:
	"""Build SQL WHERE clause filtering leaf warehouses by Company and ``Warehouse.branch``."""
	clauses = [f"{alias}.company = %(company)s", f"{alias}.is_group = 0"]
	params: dict[str, Any] = {"company": company}

	if frappe.db.has_column("Warehouse", "branch"):
		b_clauses: list[str] = []
		if effective_branches:
			b_clauses.append(f"{alias}.branch IN %(branches)s")
			params["branches"] = tuple(effective_branches)
		if include_unassigned:
			b_clauses.append(f"({alias}.branch IS NULL OR TRIM({alias}.branch) = '')")
		if b_clauses:
			clauses.append("(" + " OR ".join(b_clauses) + ")")
		else:
			clauses.append("1 = 0")

	return " AND ".join(clauses), params


def _fetch_pnl_gl_summary(
	company: str,
	start_dt: date,
	end_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> list[dict[str, Any]]:
	"""Single batched SQL query for Income, Returns, COGS, and OpEx by date and ``Branch``."""
	return frappe.db.sql(
		f"""
		SELECT
			gle.posting_date,
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(CASE WHEN acc.root_type = 'Income' THEN gle.credit ELSE 0 END) AS gross_sales,
			SUM(CASE WHEN acc.root_type = 'Income' THEN gle.debit ELSE 0 END) AS sales_returns,
			SUM(CASE WHEN acc.root_type = 'Income' THEN gle.credit - gle.debit ELSE 0 END) AS net_revenue,
			SUM(CASE WHEN acc.account_type = 'Cost of Goods Sold' THEN gle.debit - gle.credit ELSE 0 END) AS cogs,
			SUM(
				CASE
					WHEN acc.root_type = 'Expense' AND COALESCE(acc.account_type, '') != 'Cost of Goods Sold'
					THEN gle.debit - gle.credit
					ELSE 0
				END
			) AS opex,
			SUM(CASE WHEN acc.root_type = 'Expense' THEN gle.debit - gle.credit ELSE 0 END) AS total_expense
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
			AND gle.is_cancelled = 0
			AND gle.voucher_type != 'Period Closing Voucher'
			AND acc.root_type IN ('Income', 'Expense')
			AND {branch_where}
		GROUP BY gle.posting_date, branch_key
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


def _fetch_cash_position_and_sparkline(
	company: str,
	start_dt: date,
	end_dt: date,
	branch_where: str,
	branch_params: dict[str, Any],
) -> tuple[dict[str, float], dict[str, float], list[float]]:
	"""Compute Cash & Bank balances (end of period vs. prior day) and 14-point balance sparkline."""
	prior_dt = add_days(start_dt, -1)

	opening = frappe.db.sql(
		f"""
		SELECT
			SUM(CASE WHEN acc.account_type = 'Cash' THEN gle.debit - gle.credit ELSE 0 END) AS cash_safes,
			SUM(CASE WHEN acc.account_type = 'Bank' THEN gle.debit - gle.credit ELSE 0 END) AS bank_accounts,
			SUM(gle.debit - gle.credit) AS total_cash
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date <= %(prior_dt)s
			AND gle.is_cancelled = 0
			AND acc.account_type IN ('Cash', 'Bank')
			AND {branch_where}
		""",
		{**branch_params, "company": company, "prior_dt": str(prior_dt)},
		as_dict=True,
	)[0]

	period_moves = frappe.db.sql(
		f"""
		SELECT
			gle.posting_date,
			SUM(CASE WHEN acc.account_type = 'Cash' THEN gle.debit - gle.credit ELSE 0 END) AS cash_delta,
			SUM(CASE WHEN acc.account_type = 'Bank' THEN gle.debit - gle.credit ELSE 0 END) AS bank_delta,
			SUM(gle.debit - gle.credit) AS total_delta
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
			AND gle.is_cancelled = 0
			AND acc.account_type IN ('Cash', 'Bank')
			AND {branch_where}
		GROUP BY gle.posting_date
		ORDER BY gle.posting_date ASC
		""",
		{
			**branch_params,
			"company": company,
			"start_dt": str(start_dt),
			"end_dt": str(end_dt),
		},
		as_dict=True,
	)

	cash_prev = {
		"cash_safes": flt(opening.cash_safes, 2),
		"bank_accounts": flt(opening.bank_accounts, 2),
		"total_cash": flt(opening.total_cash, 2),
	}

	tot_cash_delta = sum(flt(r.cash_delta) for r in period_moves)
	tot_bank_delta = sum(flt(r.bank_delta) for r in period_moves)
	cash_now = {
		"cash_safes": flt(cash_prev["cash_safes"] + tot_cash_delta, 2),
		"bank_accounts": flt(cash_prev["bank_accounts"] + tot_bank_delta, 2),
		"total_cash": flt(cash_prev["total_cash"] + tot_cash_delta + tot_bank_delta, 2),
	}

	buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	running = cash_prev["total_cash"]
	sparkline: list[float] = []
	for bs, be in buckets:
		bucket_delta = sum(
			flt(r.total_delta) for r in period_moves if bs <= getdate(r.posting_date) <= be
		)
		running += bucket_delta
		sparkline.append(flt(running, 2))

	return cash_now, cash_prev, sparkline


def _fetch_inventory_snapshot(
	company: str,
	effective_branches: list[str],
	include_unassigned: bool,
) -> dict[str, Any]:
	"""100% schema-backed live stock valuation & availability from ``tabBin`` + ``tabWarehouse``.

	Uses exact ERPNext ledger columns (``actual_qty``, ``reserved_qty``, ``stock_value``) with
	zero free-text warehouse name assumptions.
	"""
	wh_where, params = _build_warehouse_branch_where(company, effective_branches, include_unassigned, alias="w")

	row = frappe.db.sql(
		f"""
		SELECT
			SUM(b.stock_value) AS total_value,
			SUM(b.actual_qty) AS actual_qty,
			SUM(b.reserved_qty) AS reserved_qty,
			SUM(b.actual_qty - b.reserved_qty) AS available_qty,
			COUNT(DISTINCT CASE WHEN b.actual_qty > 0 THEN b.item_code END) AS stocked_skus,
			COUNT(DISTINCT CASE WHEN b.actual_qty != 0 OR b.stock_value != 0 THEN b.warehouse END) AS active_warehouses,
			SUM(CASE WHEN b.actual_qty < 0 THEN 1 ELSE 0 END) AS negative_stock_bins
		FROM `tabBin` b
		INNER JOIN `tabWarehouse` w ON w.name = b.warehouse
		WHERE {wh_where}
		""",
		params,
		as_dict=True,
	)[0]

	return {
		"total_value": flt(row.total_value, 2),
		"actual_qty": flt(row.actual_qty, 2),
		"reserved_qty": flt(row.reserved_qty, 2),
		"available_qty": flt(row.available_qty, 2),
		"stocked_skus": cint(row.stocked_skus),
		"active_warehouses": cint(row.active_warehouses),
		"negative_stock_bins": cint(row.negative_stock_bins),
	}


def _fetch_invoice_activity_by_branch(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
) -> dict[str, dict[str, Any]]:
	"""Non-double-counted invoice count, returns count, and ticket metrics per ``Branch``.

	Counts submitted non-opening ``Sales Invoice`` (already including 1:1 consolidated POS invoices)
	PLUS only still-unconsolidated submitted ``POS Invoice`` rows.
	"""
	has_si_branch = frappe.db.has_column("Sales Invoice", "branch")
	has_pi_branch = frappe.db.has_column("POS Invoice", "branch")

	si_branch_expr = "COALESCE(NULLIF(TRIM(si.branch), ''), %(unassigned_key)s)" if has_si_branch else "%(unassigned_key)s"
	pi_branch_expr = "COALESCE(NULLIF(TRIM(pi.branch), ''), %(unassigned_key)s)" if has_pi_branch else "%(unassigned_key)s"

	si_where, si_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="si")
		if has_si_branch
		else ("1 = 1", {})
	)
	pi_where, pi_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pi")
		if has_pi_branch
		else ("1 = 1", {})
	)

	params = {
		**si_params,
		**pi_params,
		"company": company,
		"start_dt": str(start_dt),
		"end_dt": str(end_dt),
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
	}

	rows = frappe.db.sql(
		f"""
		SELECT
			branch_key,
			SUM(sales_count) AS sales_count,
			SUM(return_count) AS return_count,
			SUM(sales_total) AS sales_total,
			SUM(return_total) AS return_total
		FROM (
			SELECT
				{si_branch_expr} AS branch_key,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_count,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_count,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 0 THEN si.base_net_total ELSE 0 END) AS sales_total,
				SUM(CASE WHEN COALESCE(si.is_return, 0) = 1 THEN ABS(si.base_net_total) ELSE 0 END) AS return_total
			FROM `tabSales Invoice` si
			WHERE si.company = %(company)s
				AND si.docstatus = 1
				AND COALESCE(si.is_opening, 'No') != 'Yes'
				AND si.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
				AND {si_where}
			GROUP BY branch_key

			UNION ALL

			SELECT
				{pi_branch_expr} AS branch_key,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN 1 ELSE 0 END) AS sales_count,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_count,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN pi.base_net_total ELSE 0 END) AS sales_total,
				SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN ABS(pi.base_net_total) ELSE 0 END) AS return_total
			FROM `tabPOS Invoice` pi
			WHERE pi.company = %(company)s
				AND pi.docstatus = 1
				AND (pi.consolidated_invoice IS NULL OR TRIM(pi.consolidated_invoice) = '')
				AND pi.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
				AND {pi_where}
			GROUP BY branch_key
		) combined
		GROUP BY branch_key
		""",
		params,
		as_dict=True,
	)

	out: dict[str, dict[str, Any]] = {}
	for r in rows:
		sc = cint(r.sales_count)
		rc = cint(r.return_count)
		st = flt(r.sales_total, 2)
		rt = flt(r.return_total, 2)
		out[r.branch_key] = {
			"sales_count": sc,
			"return_count": rc,
			"total_invoices": sc + rc,
			"avg_ticket": flt(st / sc, 2) if sc > 0 else 0.0,
			"return_rate_pct": flt((rt / st) * 100.0, 1) if st > ZERO_EPS else 0.0,
		}
	return out


def _build_trajectory_series(
	gl_rows: list[dict[str, Any]],
	start_dt: date,
	end_dt: date,
) -> dict[str, Any]:
	"""Aggregate GL rows into Daily, Weekly, or Monthly trajectory series for ECharts."""
	span_days = (end_dt - start_dt).days + 1
	if span_days <= 35:
		granularity = "Daily"
		buckets: list[tuple[str, str, date, date]] = []
		cur = start_dt
		while cur <= end_dt:
			buckets.append((str(cur), cur.strftime("%d %b"), cur, cur))
			cur = add_days(cur, 1)
	elif span_days <= 120:
		granularity = "Weekly"
		buckets = []
		cur = start_dt
		idx = 1
		while cur <= end_dt:
			wend = min(add_days(cur, 6), end_dt)
			buckets.append((f"w_{idx}", f"{cur.strftime('%d %b')}", cur, wend))
			cur = add_days(wend, 1)
			idx += 1
	else:
		granularity = "Monthly"
		buckets = []
		cur = date(start_dt.year, start_dt.month, 1)
		while cur <= end_dt:
			next_m = date(cur.year + (1 if cur.month == 12 else 0), 1 if cur.month == 12 else cur.month + 1, 1)
			mend = min(add_days(next_m, -1), end_dt)
			mstart = max(cur, start_dt)
			buckets.append((cur.strftime("%Y-%m"), cur.strftime("%b %Y"), mstart, mend))
			cur = next_m

	rev_map = {b[0]: 0.0 for b in buckets}
	exp_map = {b[0]: 0.0 for b in buckets}
	np_map = {b[0]: 0.0 for b in buckets}

	for r in gl_rows:
		pdate = getdate(r.posting_date)
		rev = flt(r.net_revenue)
		exp = flt(r.total_expense)
		for bkey, _, bstart, bend in buckets:
			if bstart <= pdate <= bend:
				rev_map[bkey] += rev
				exp_map[bkey] += exp
				np_map[bkey] += rev - exp
				break

	return {
		"granularity": granularity,
		"labels": [b[1] for b in buckets],
		"revenue": [flt(rev_map[b[0]], 2) for b in buckets],
		"expenses": [flt(exp_map[b[0]], 2) for b in buckets],
		"net_profit": [flt(np_map[b[0]], 2) for b in buckets],
	}


def _build_sparklines(
	gl_rows: list[dict[str, Any]],
	start_dt: date,
	end_dt: date,
) -> dict[str, list[float]]:
	"""Compute compact 14-point sparkline arrays for hero KPI cards."""
	buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	n = len(buckets)
	rev_s = [0.0] * n
	gp_s = [0.0] * n
	opex_s = [0.0] * n
	np_s = [0.0] * n

	for r in gl_rows:
		pdate = getdate(r.posting_date)
		rev = flt(r.net_revenue)
		cogs = flt(r.cogs)
		opex = flt(r.opex)
		tot_exp = flt(r.total_expense)
		for idx, (bs, be) in enumerate(buckets):
			if bs <= pdate <= be:
				rev_s[idx] += rev
				gp_s[idx] += rev - cogs
				opex_s[idx] += opex
				np_s[idx] += rev - tot_exp
				break

	return {
		"revenue": [flt(x, 2) for x in rev_s],
		"gross_profit": [flt(x, 2) for x in gp_s],
		"opex": [flt(x, 2) for x in opex_s],
		"net_profit": [flt(x, 2) for x in np_s],
	}


def _build_risk_watchlist(
	company: str,
	currency: str,
	inventory: dict[str, Any],
	unassigned_rev: float,
	unassigned_exp: float,
	effective_branches: list[str],
	include_unassigned: bool,
	can_view_all: bool,
) -> list[dict[str, Any]]:
	"""Compile 100% schema-backed, branch-scoped CEO operational risk alerts."""
	alerts: list[dict[str, Any]] = []
	ref_today_dt = getdate(today())
	ref_today = str(ref_today_dt)
	lookback_30d = str(add_days(ref_today_dt, -30))

	wh_where, wh_params = _build_warehouse_branch_where(company, effective_branches, include_unassigned, alias="w")

	# 1. Negative Stock Bins (critical inventory valuation & reconciliation risk)
	if cint(inventory.get("negative_stock_bins")) > 0:
		cnt = cint(inventory["negative_stock_bins"])
		alerts.append(
			{
				"key": "negative_stock",
				"severity": "critical",
				"title": "Negative Stock Detected",
				"detail": f"{cnt:,} warehouse item bin(s) currently have negative stock quantity.",
				"metric_value": cnt,
				"route": ["query-report", "Stock Balance"],
			}
		)

	# 2. ERPNext Item Reorder Level Breaches (100% schema-backed via tabItem Reorder)
	reorder_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt
		FROM `tabItem Reorder` ir
		INNER JOIN `tabWarehouse` w ON w.name = ir.warehouse
		LEFT JOIN `tabBin` b ON b.item_code = ir.parent AND b.warehouse = ir.warehouse
		WHERE {wh_where}
			AND ir.warehouse_reorder_level > 0
			AND COALESCE(b.projected_qty, 0) <= ir.warehouse_reorder_level
		""",
		wh_params,
		as_dict=True,
	)[0]
	if cint(reorder_row.cnt) > 0:
		alerts.append(
			{
				"key": "reorder_breaches",
				"severity": "attention",
				"title": "Items Below Reorder Level",
				"detail": f"{cint(reorder_row.cnt):,} item-warehouse pair(s) have reached or dropped below configured reorder levels.",
				"metric_value": cint(reorder_row.cnt),
				"route": ["query-report", "Stock Projected Qty"],
			}
		)

	# 3. Recently Sold Active Items Now Out of Stock (sold in last 30 days, current available qty <= 0)
	sold_out_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt
		FROM (
			SELECT DISTINCT sii.item_code
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			INNER JOIN `tabItem` i ON i.name = sii.item_code
			WHERE si.company = %(company)s
				AND si.docstatus = 1
				AND COALESCE(si.is_return, 0) = 0
				AND si.posting_date >= %(lookback)s
				AND i.is_stock_item = 1
				AND i.disabled = 0
		) recent_sold
		LEFT JOIN (
			SELECT b.item_code, SUM(b.actual_qty - b.reserved_qty) AS avail_qty
			FROM `tabBin` b
			INNER JOIN `tabWarehouse` w ON w.name = b.warehouse
			WHERE {wh_where}
			GROUP BY b.item_code
		) avail ON avail.item_code = recent_sold.item_code
		WHERE COALESCE(avail.avail_qty, 0) <= 0
		""",
		{**wh_params, "lookback": lookback_30d},
		as_dict=True,
	)[0]
	if cint(sold_out_row.cnt) > 0:
		alerts.append(
			{
				"key": "recently_sold_out_of_stock",
				"severity": "attention",
				"title": "Active Selling Items Out of Stock",
				"detail": f"{cint(sold_out_row.cnt):,} item(s) sold in the last 30 days currently have 0 available units in the selected scope.",
				"metric_value": cint(sold_out_row.cnt),
				"route": ["query-report", "Stock Balance"],
			}
		)

	# 4. Open POS Shifts (Branch-scoped via POS Profile.branch)
	pp_where, pp_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pp")
		if frappe.db.has_column("POS Profile", "branch")
		else ("1 = 1", {})
	)
	open_shifts = frappe.db.sql(
		f"""
		SELECT
			COUNT(*) AS total_open,
			SUM(CASE WHEN TIMESTAMPDIFF(HOUR, poe.period_start_date, NOW()) >= 24 THEN 1 ELSE 0 END) AS stale_open
		FROM `tabPOS Opening Entry` poe
		LEFT JOIN `tabPOS Profile` pp ON pp.name = poe.pos_profile
		WHERE poe.company = %(company)s
			AND poe.docstatus = 1
			AND poe.status = 'Open'
			AND {pp_where}
		""",
		{**pp_params, "company": company},
		as_dict=True,
	)[0]
	total_open = cint(open_shifts.total_open)
	stale_open = cint(open_shifts.stale_open)
	if total_open > 0:
		alerts.append(
			{
				"key": "open_pos_shifts",
				"severity": "critical" if stale_open > 0 else "info",
				"title": "Open POS Shifts Over 24 Hours" if stale_open > 0 else "Active Open POS Shifts",
				"detail": (
					f"{total_open} open POS shift(s) ({stale_open} open more than 24 hours without closing)."
					if stale_open > 0
					else f"{total_open} cashier shift(s) currently open in selected branch scope."
				),
				"metric_value": total_open,
				"route": ["pos-closing-summary"],
			}
		)

	# 5. Overdue Customer Receivables (Branch-scoped)
	ar_where, ar_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="si")
		if frappe.db.has_column("Sales Invoice", "branch")
		else ("1 = 1", {})
	)
	overdue_ar = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt, SUM(si.outstanding_amount) AS total
		FROM `tabSales Invoice` si
		WHERE si.company = %(company)s
			AND si.docstatus = 1
			AND si.outstanding_amount > 0.01
			AND si.due_date < %(today)s
			AND {ar_where}
		""",
		{**ar_params, "company": company, "today": ref_today},
		as_dict=True,
	)[0]
	if cint(overdue_ar.cnt) > 0:
		alerts.append(
			{
				"key": "overdue_receivables",
				"severity": "critical",
				"title": "Overdue Customer Receivables",
				"detail": f"{cint(overdue_ar.cnt)} invoice(s) past due totaling {flt(overdue_ar.total, 2):,.2f} {currency}.",
				"metric_value": flt(overdue_ar.total, 2),
				"route": ["query-report", "Accounts Receivable"],
			}
		)

	# 6. Overdue Supplier Payables (Branch-scoped)
	ap_where, ap_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pi")
		if frappe.db.has_column("Purchase Invoice", "branch")
		else ("1 = 1", {})
	)
	overdue_ap = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt, SUM(pi.outstanding_amount) AS total
		FROM `tabPurchase Invoice` pi
		WHERE pi.company = %(company)s
			AND pi.docstatus = 1
			AND pi.outstanding_amount > 0.01
			AND pi.due_date < %(today)s
			AND {ap_where}
		""",
		{**ap_params, "company": company, "today": ref_today},
		as_dict=True,
	)[0]
	if cint(overdue_ap.cnt) > 0:
		alerts.append(
			{
				"key": "overdue_payables",
				"severity": "attention",
				"title": "Overdue Supplier Payables",
				"detail": f"{cint(overdue_ap.cnt)} supplier bill(s) past due totaling {flt(overdue_ap.total, 2):,.2f} {currency}.",
				"metric_value": flt(overdue_ap.total, 2),
				"route": ["query-report", "Accounts Payable"],
			}
		)

	# 7. Delayed Open Purchase Orders (Branch-scoped, checks expected_arrival_date or schedule_date)
	po_where, po_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="po")
		if frappe.db.has_column("Purchase Order", "branch")
		else ("1 = 1", {})
	)
	due_col = (
		"COALESCE(po.expected_arrival_date, po.schedule_date)"
		if frappe.db.has_column("Purchase Order", "expected_arrival_date")
		else "po.schedule_date"
	)
	delayed_po = frappe.db.sql(
		f"""
		SELECT
			COUNT(*) AS cnt,
			SUM(po.base_grand_total * (1 - COALESCE(po.per_received, 0) / 100.0)) AS pending_val
		FROM `tabPurchase Order` po
		WHERE po.company = %(company)s
			AND po.docstatus = 1
			AND po.status NOT IN ('Completed', 'Closed', 'Cancelled')
			AND {due_col} IS NOT NULL
			AND {due_col} < %(today)s
			AND {po_where}
		""",
		{**po_params, "company": company, "today": ref_today},
		as_dict=True,
	)[0]
	if cint(delayed_po.cnt) > 0:
		alerts.append(
			{
				"key": "delayed_purchase_orders",
				"severity": "critical",
				"title": "Delayed Open Purchase Orders",
				"detail": f"{cint(delayed_po.cnt)} Purchase Order(s) past expected arrival ({flt(delayed_po.pending_val, 2):,.2f} {currency} unreceived).",
				"metric_value": cint(delayed_po.cnt),
				"route": ["List", "Purchase Order"],
			}
		)

	# 8. Pending Submitted Material Requests (Branch-scoped)
	mr_where, mr_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="mr")
		if frappe.db.has_column("Material Request", "branch")
		else ("1 = 1", {})
	)
	pending_mr = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt
		FROM `tabMaterial Request` mr
		WHERE mr.company = %(company)s
			AND mr.docstatus = 1
			AND mr.status IN ('Pending', 'Partially Ordered', 'Partially Received')
			AND {mr_where}
		""",
		{**mr_params, "company": company},
		as_dict=True,
	)[0]
	if cint(pending_mr.cnt) > 0:
		alerts.append(
			{
				"key": "pending_material_requests",
				"severity": "info",
				"title": "Pending Material Requests",
				"detail": f"{cint(pending_mr.cnt)} submitted Material Request(s) awaiting purchase or stock transfer.",
				"metric_value": cint(pending_mr.cnt),
				"route": ["List", "Material Request"],
			}
		)

	# 9. Unassigned Branch P&L Entries (surfaced only to unrestricted HQ/CEO users)
	if can_view_all and (abs(unassigned_rev) > ZERO_EPS or abs(unassigned_exp) > ZERO_EPS):
		alerts.append(
			{
				"key": "unassigned_branch_gl",
				"severity": "info",
				"title": "Unassigned Branch P&L Activity",
				"detail": (
					f"{flt(unassigned_rev, 2):,.2f} {currency} revenue and "
					f"{flt(unassigned_exp, 2):,.2f} {currency} expenses posted without a Branch."
				),
				"metric_value": flt(abs(unassigned_rev) + abs(unassigned_exp), 2),
				"route": ["branch-financial-statements"],
			}
		)

	severity_order = {"critical": 0, "attention": 1, "info": 2}
	alerts.sort(key=lambda a: severity_order.get(a["severity"], 9))
	return alerts


@frappe.whitelist()
def get_executive_overview(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	compare_mode: str = "previous_period",
	branches: list[str] | str | None = None,
) -> dict[str, Any]:
	"""Dashboard 1 — CEO Executive Overview (100% Schema-Backed Morning Brief).

	Returns 6 hero KPIs (with comparison deltas and ledger sparklines), trajectory series,
	P&L Waterfall bridge, Most Active Branches top-to-bottom leaderboard, and branch-scoped
	Executive Attention Watchlist in a single API round-trip.
	"""
	assert_tab_access("executive_overview")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	comp_start, comp_end, comp_label = resolve_comparison_range(start_dt, end_dt, compare_mode)

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)
	branch_where, branch_params = build_gl_branch_where(effective_branches, include_unassigned)

	# 1. Batched Current & Comparison Period P&L GL Queries
	cur_gl = _fetch_pnl_gl_summary(resolved_company, start_dt, end_dt, branch_where, branch_params)
	prev_gl = _fetch_pnl_gl_summary(resolved_company, comp_start, comp_end, branch_where, branch_params)

	def _sum_gl(rows: list[dict[str, Any]]) -> dict[str, float]:
		gs = sum(flt(r.gross_sales) for r in rows)
		ret = sum(flt(r.sales_returns) for r in rows)
		rev = sum(flt(r.net_revenue) for r in rows)
		cogs = sum(flt(r.cogs) for r in rows)
		opex = sum(flt(r.opex) for r in rows)
		tot_exp = sum(flt(r.total_expense) for r in rows)
		gp = rev - cogs
		np = rev - tot_exp
		return {
			"gross_sales": flt(gs, 2),
			"sales_returns": flt(ret, 2),
			"net_revenue": flt(rev, 2),
			"cogs": flt(cogs, 2),
			"gross_profit": flt(gp, 2),
			"gross_margin_pct": flt((gp / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
			"opex": flt(opex, 2),
			"opex_ratio_pct": flt((opex / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
			"total_expense": flt(tot_exp, 2),
			"net_profit": flt(np, 2),
			"net_margin_pct": flt((np / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
		}

	cur_totals = _sum_gl(cur_gl)
	prev_totals = _sum_gl(prev_gl)

	# 2. Cash Position + Real Cash Balance Sparkline & Live Bin Inventory Snapshot
	cash_now, cash_prev, cash_sparkline = _fetch_cash_position_and_sparkline(
		resolved_company, start_dt, end_dt, branch_where, branch_params
	)
	inventory = _fetch_inventory_snapshot(resolved_company, effective_branches, include_unassigned)

	# 3. Sparklines & Multi-Series Trajectory
	sparklines = _build_sparklines(cur_gl, start_dt, end_dt)
	trajectory = _build_trajectory_series(cur_gl, start_dt, end_dt)

	# 4. P&L Waterfall Bridge
	waterfall = [
		{"name": "Gross Sales", "value": cur_totals["gross_sales"], "kind": "start"},
		{"name": "Returns", "value": -cur_totals["sales_returns"], "kind": "negative"},
		{"name": "COGS", "value": -cur_totals["cogs"], "kind": "negative"},
		{"name": "Gross Profit", "value": cur_totals["gross_profit"], "kind": "subtotal"},
		{"name": "Operating Exp.", "value": -cur_totals["opex"], "kind": "negative"},
		{"name": "Net Profit", "value": cur_totals["net_profit"], "kind": "total"},
	]

	# 5. Most Active Branches Ranked Top-to-Bottom Leaderboard
	cur_by_branch: dict[str, dict[str, float]] = {}
	for r in cur_gl:
		bk = r.branch_key
		agg = cur_by_branch.setdefault(
			bk, {"gross_sales": 0.0, "sales_returns": 0.0, "net_revenue": 0.0, "cogs": 0.0, "opex": 0.0, "total_expense": 0.0}
		)
		agg["gross_sales"] += flt(r.gross_sales)
		agg["sales_returns"] += flt(r.sales_returns)
		agg["net_revenue"] += flt(r.net_revenue)
		agg["cogs"] += flt(r.cogs)
		agg["opex"] += flt(r.opex)
		agg["total_expense"] += flt(r.total_expense)

	prev_rev_by_branch: dict[str, float] = {}
	for r in prev_gl:
		prev_rev_by_branch[r.branch_key] = prev_rev_by_branch.get(r.branch_key, 0.0) + flt(r.net_revenue)

	inv_activity = _fetch_invoice_activity_by_branch(
		resolved_company, start_dt, end_dt, effective_branches, include_unassigned
	)

	branch_keys_to_rank = list(effective_branches)
	unassigned_cur = cur_by_branch.get(UNASSIGNED_BRANCH_KEY) or {}
	unassigned_rev = flt(unassigned_cur.get("net_revenue", 0.0), 2)
	unassigned_exp = flt(unassigned_cur.get("total_expense", 0.0), 2)
	if include_unassigned and (
		abs(unassigned_rev) >= ZERO_EPS
		or abs(unassigned_exp) >= ZERO_EPS
		or UNASSIGNED_BRANCH_KEY in inv_activity
	):
		branch_keys_to_rank.append(UNASSIGNED_BRANCH_KEY)

	total_positive_rev = sum(max(flt(cur_by_branch.get(k, {}).get("net_revenue", 0.0)), 0.0) for k in branch_keys_to_rank)

	leaderboard: list[dict[str, Any]] = []
	for bk in branch_keys_to_rank:
		c = cur_by_branch.get(bk) or {}
		rev = flt(c.get("net_revenue", 0.0), 2)
		cogs = flt(c.get("cogs", 0.0), 2)
		opex = flt(c.get("opex", 0.0), 2)
		tot_exp = flt(c.get("total_expense", 0.0), 2)
		gp = flt(rev - cogs, 2)
		np = flt(rev - tot_exp, 2)
		prev_rev = flt(prev_rev_by_branch.get(bk, 0.0), 2)
		rev_delta = compute_delta(rev, prev_rev)
		act = inv_activity.get(bk) or {}

		leaderboard.append(
			{
				"branch_key": bk,
				"branch_label": UNASSIGNED_BRANCH_LABEL if bk == UNASSIGNED_BRANCH_KEY else bk,
				"is_unassigned": bk == UNASSIGNED_BRANCH_KEY,
				"net_revenue": rev,
				"gross_sales": flt(c.get("gross_sales", 0.0), 2),
				"sales_returns": flt(c.get("sales_returns", 0.0), 2),
				"cogs": cogs,
				"gross_profit": gp,
				"gross_margin_pct": flt((gp / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
				"opex": opex,
				"net_profit": np,
				"net_margin_pct": flt((np / rev) * 100.0, 1) if abs(rev) >= ZERO_EPS else 0.0,
				"revenue_share_pct": flt((max(rev, 0.0) / total_positive_rev) * 100.0, 1) if total_positive_rev > ZERO_EPS else 0.0,
				"rev_delta_pct": rev_delta["pct"],
				"rev_delta_dir": rev_delta["direction"],
				"sales_count": cint(act.get("sales_count", 0)),
				"return_count": cint(act.get("return_count", 0)),
				"total_invoices": cint(act.get("total_invoices", 0)),
				"avg_ticket": flt(act.get("avg_ticket", 0.0), 2),
				"return_rate_pct": flt(act.get("return_rate_pct", 0.0), 1),
			}
		)

	leaderboard.sort(key=lambda x: (x["net_revenue"], x["total_invoices"], x["net_profit"]), reverse=True)
	for rank_idx, item in enumerate(leaderboard, start=1):
		item["rank"] = rank_idx

	# 6. Actionable Branch-Scoped CEO Watchlist
	watchlist = _build_risk_watchlist(
		resolved_company,
		currency,
		inventory,
		unassigned_rev,
		unassigned_exp,
		effective_branches,
		include_unassigned,
		scope["can_view_all"],
	)

	kpis = {
		"net_revenue": {
			**compute_delta(cur_totals["net_revenue"], prev_totals["net_revenue"]),
			"gross_sales": cur_totals["gross_sales"],
			"sales_returns": cur_totals["sales_returns"],
			"sparkline": sparklines["revenue"],
		},
		"gross_profit": {
			**compute_delta(cur_totals["gross_profit"], prev_totals["gross_profit"]),
			"margin_pct": cur_totals["gross_margin_pct"],
			"margin_delta_pp": flt(cur_totals["gross_margin_pct"] - prev_totals["gross_margin_pct"], 1),
			"cogs": cur_totals["cogs"],
			"sparkline": sparklines["gross_profit"],
		},
		"operating_expenses": {
			**compute_delta(cur_totals["opex"], prev_totals["opex"]),
			"opex_ratio_pct": cur_totals["opex_ratio_pct"],
			"total_expense": cur_totals["total_expense"],
			"sparkline": sparklines["opex"],
		},
		"net_profit": {
			**compute_delta(cur_totals["net_profit"], prev_totals["net_profit"]),
			"margin_pct": cur_totals["net_margin_pct"],
			"margin_delta_pp": flt(cur_totals["net_margin_pct"] - prev_totals["net_margin_pct"], 1),
			"sparkline": sparklines["net_profit"],
		},
		"cash_on_hand": {
			**compute_delta(cash_now["total_cash"], cash_prev["total_cash"]),
			"cash_safes": cash_now["cash_safes"],
			"bank_accounts": cash_now["bank_accounts"],
			"sparkline": cash_sparkline,
		},
		"available_inventory": {
			"current": inventory["total_value"],
			"actual_qty": inventory["actual_qty"],
			"available_qty": inventory["available_qty"],
			"reserved_qty": inventory["reserved_qty"],
			"stocked_skus": inventory["stocked_skus"],
			"active_warehouses": inventory["active_warehouses"],
			"negative_stock_bins": inventory["negative_stock_bins"],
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
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
			"branch_count": len(effective_branches),
			"is_branch_restricted": scope["is_restricted"],
		},
		"kpis": kpis,
		"trajectory": trajectory,
		"waterfall": waterfall,
		"branch_leaderboard": leaderboard,
		"watchlist": watchlist,
	}
