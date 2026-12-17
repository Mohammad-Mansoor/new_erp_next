from __future__ import annotations

from datetime import date
from typing import Any

import frappe
from frappe import _
from frappe.core.doctype.custom_role.custom_role import get_custom_allowed_roles
from frappe.desk.utils import provide_binary_file
from frappe.utils import (
	add_days,
	add_months,
	cint,
	flt,
	get_last_day,
	getdate,
	has_common,
	now_datetime,
	today,
)

from jahan_kodak.api.branch_financial_statements_excel import (
	build_export_filename,
	build_financial_package_xlsx,
	build_statement_xlsx,
)
from jahan_kodak.branch_accounting.permissions import (
	get_user_branch_scope,
	resolve_authorized_branches,
)
from jahan_kodak.branch_accounting.setup import (
	UNASSIGNED_BRANCH_KEY,
	UNASSIGNED_BRANCH_LABEL,
	get_default_company,
)

PAGE_NAME = "branch-financial-statements"
VALID_STATEMENTS = ("profit_and_loss", "balance_sheet")
VALID_VIEW_MODES = ("comparative", "period")
VALID_PERIODICITIES = ("Total", "Monthly", "Quarterly", "Half-Yearly", "Yearly")
CONSOLIDATED_COL_KEY = "__CONSOLIDATED__"
ZERO_EPSILON = 0.005


def _get_effective_page_roles() -> list[str]:
	"""Return authoritative roles allowed to access ``PAGE_NAME``."""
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

	return ["Accounts Manager", "Accounts User", "System Manager"]


def _assert_page_access() -> None:
	"""Enforce server-side Page Role Permission on every API and Excel export call."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(
			_("Please log in to access Branch Financial Statements."),
			frappe.PermissionError,
		)
	if user == "Administrator":
		return

	allowed_roles = _get_effective_page_roles()
	user_roles = frappe.get_roles(user)
	if not allowed_roles or not has_common(user_roles, allowed_roles):
		frappe.throw(
			_("You do not have permission to access Branch Financial Statements."),
			frappe.PermissionError,
		)


def _get_fiscal_year_dates(company: str, ref_date: date | str | None = None) -> tuple[str, str, str]:
	"""Return ``(fy_name, year_start_date, year_end_date)`` covering ``ref_date``."""
	ref = getdate(ref_date or today())
	fy = frappe.db.sql(
		"""
		SELECT fy.name, fy.year_start_date, fy.year_end_date
		FROM `tabFiscal Year` fy
		LEFT JOIN `tabFiscal Year Company` fyc ON fyc.parent = fy.name
		WHERE fy.disabled = 0
			AND %(ref)s BETWEEN fy.year_start_date AND fy.year_end_date
			AND (fyc.company = %(company)s OR fyc.company IS NULL)
		ORDER BY CASE WHEN fyc.company = %(company)s THEN 0 ELSE 1 END, fy.year_start_date DESC
		LIMIT 1
		""",
		{"ref": ref, "company": company},
		as_dict=True,
	)
	if fy:
		return fy[0].name, str(fy[0].year_start_date), str(fy[0].year_end_date)

	# Calendar-year fallback if no Fiscal Year covers ref_date
	return str(ref.year), f"{ref.year}-01-01", f"{ref.year}-12-31"


def _build_periods(from_date_str: str, to_date_str: str, periodicity: str) -> list[dict[str, Any]]:
	"""Partition ``[from_date, to_date]`` into ordered reporting periods."""
	start_dt = getdate(from_date_str)
	end_dt = getdate(to_date_str)
	if start_dt > end_dt:
		frappe.throw(_("From Date cannot be after To Date."), frappe.ValidationError)

	if periodicity == "Total":
		label = f"{start_dt.strftime('%d %b %Y')} – {end_dt.strftime('%d %b %Y')}"
		return [
			{
				"key": "period_total",
				"label": label,
				"short_label": "Period",
				"from_date": str(start_dt),
				"to_date": str(end_dt),
			}
		]

	months_step = {"Monthly": 1, "Quarterly": 3, "Half-Yearly": 6, "Yearly": 12}.get(periodicity, 1)
	periods: list[dict[str, Any]] = []
	cursor = start_dt
	idx = 0

	while cursor <= end_dt and idx < 60:
		if months_step == 1:
			p_end = min(get_last_day(cursor), end_dt)
			label = cursor.strftime("%b %Y")
		elif months_step == 3:
			p_end = min(get_last_day(add_months(cursor, 2)), end_dt)
			q_num = ((cursor.month - 1) // 3) + 1
			label = f"Q{q_num} {cursor.year}"
		elif months_step == 6:
			p_end = min(get_last_day(add_months(cursor, 5)), end_dt)
			h_num = 1 if cursor.month <= 6 else 2
			label = f"H{h_num} {cursor.year}"
		else:
			p_end = min(get_last_day(add_months(cursor, 11)), end_dt)
			label = str(cursor.year) if cursor.year == p_end.year else f"{cursor.year}-{str(p_end.year)[-2:]}"

		periods.append(
			{
				"key": f"p_{idx}",
				"label": label,
				"short_label": label,
				"from_date": str(cursor),
				"to_date": str(p_end),
			}
		)
		cursor = add_days(p_end, 1)
		idx += 1

	return periods


def _load_coa(company: str, root_types: tuple[str, ...]) -> list[dict[str, Any]]:
	"""Return ordered Chart of Accounts rows with computed ``indent`` levels."""
	rows = frappe.db.sql(
		"""
		SELECT
			name, account_number, account_name, parent_account,
			root_type, report_type, account_type, is_group, lft, rgt
		FROM `tabAccount`
		WHERE company = %s AND root_type IN %s
		ORDER BY lft ASC
		""",
		(company, root_types),
		as_dict=True,
	)

	by_name = {r.name: r for r in rows}
	children_map: dict[str | None, list[dict[str, Any]]] = {}
	for r in rows:
		parent = r.parent_account if r.parent_account in by_name else None
		children_map.setdefault(parent, []).append(r)

	ordered: list[dict[str, Any]] = []

	def _walk(parent_key: str | None, depth: int) -> None:
		for node in children_map.get(parent_key, []):
			display = (
				f"{node.account_number} - {node.account_name}"
				if node.account_number and not (node.account_name or "").startswith(str(node.account_number))
				else (node.account_name or node.name)
			)
			ordered.append(
				{
					"account": node.name,
					"account_number": node.account_number or "",
					"account_name": node.account_name or node.name,
					"display_name": display,
					"parent_account": node.parent_account if node.parent_account in by_name else None,
					"root_type": node.root_type,
					"account_type": node.account_type or "",
					"is_group": int(node.is_group or 0),
					"indent": depth,
				}
			)
			_walk(node.name, depth + 1)

	_walk(None, 0)
	return ordered


def _build_branch_where(
	effective_branches: list[str],
	include_unassigned: bool,
) -> tuple[str, dict[str, Any]]:
	"""Return parameterized SQL predicate and bind dict for ``gle.branch`` filtering."""
	clauses: list[str] = []
	params: dict[str, Any] = {}
	if effective_branches:
		clauses.append("gle.branch IN %(branches)s")
		params["branches"] = tuple(effective_branches)
	if include_unassigned:
		clauses.append("(gle.branch IS NULL OR TRIM(gle.branch) = '')")
	if not clauses:
		return "1 = 0", params
	return "(" + " OR ".join(clauses) + ")", params


def _is_branch_dimension_active() -> bool:
	return bool(frappe.db.exists("Accounting Dimension", {"document_type": "Branch", "disabled": 0}))


def _get_branch_offsetting_account(company: str) -> str | None:
	"""Return exact configured ``offsetting_account`` ID from ``Accounting Dimension Detail`` for Branch."""
	rows = frappe.db.sql(
		"""
		SELECT addt.offsetting_account
		FROM `tabAccounting Dimension Detail` addt
		INNER JOIN `tabAccounting Dimension` ad ON ad.name = addt.parent
		WHERE ad.document_type = 'Branch'
			AND ad.disabled = 0
			AND addt.company = %s
			AND addt.offsetting_account IS NOT NULL
			AND TRIM(addt.offsetting_account) != ''
		LIMIT 1
		""",
		(company,),
		as_dict=True,
	)
	return rows[0].offsetting_account if rows else None


def _resolve_statement_columns(
	view_mode: str,
	effective_branches: list[str],
	include_unassigned: bool,
	has_unassigned_activity: bool,
	scope: dict[str, Any],
	periods: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
	"""Build ordered column definitions and list of leaf data column keys (excluding total)."""
	columns: list[dict[str, Any]] = []
	data_keys: list[str] = []

	if view_mode == "comparative":
		for b in effective_branches:
			columns.append(
				{
					"key": b,
					"label": b,
					"branch": b,
					"is_total": False,
					"is_unassigned": False,
				}
			)
			data_keys.append(b)

		if include_unassigned and (has_unassigned_activity or not effective_branches):
			columns.append(
				{
					"key": UNASSIGNED_BRANCH_KEY,
					"label": UNASSIGNED_BRANCH_LABEL,
					"branch": UNASSIGNED_BRANCH_KEY,
					"is_total": False,
					"is_unassigned": True,
				}
			)
			data_keys.append(UNASSIGNED_BRANCH_KEY)

		if len(data_keys) > 1 or (scope["can_view_all"] and len(data_keys) >= 1):
			total_label = "Consolidated Total" if scope["can_view_all"] else "Permitted Total"
			columns.append(
				{
					"key": CONSOLIDATED_COL_KEY,
					"label": total_label,
					"branch": None,
					"is_total": True,
					"is_unassigned": False,
				}
			)
	else:
		for p in periods:
			columns.append(
				{
					"key": p["key"],
					"label": p["label"],
					"from_date": p["from_date"],
					"to_date": p["to_date"],
					"is_total": False,
					"is_unassigned": False,
				}
			)
			data_keys.append(p["key"])

		if len(periods) > 1:
			columns.append(
				{
					"key": CONSOLIDATED_COL_KEY,
					"label": "Total" if len(periods) > 1 else "Balance",
					"is_total": True,
					"is_unassigned": False,
				}
			)

	return columns, data_keys


def _rollup_coa_tree(
	coa_nodes: list[dict[str, Any]],
	leaf_values: dict[str, dict[str, float]],
	data_keys: list[str],
	*,
	include_consolidated_sum: bool,
	is_balance_sheet_period: bool,
	show_zero_values: bool,
) -> list[dict[str, Any]]:
	"""Compute bottom-up hierarchical account values and prune zero branches cleanly."""
	values_by_acc: dict[str, dict[str, float]] = {}
	for node in coa_nodes:
		acc = node["account"]
		row_vals: dict[str, float] = {}
		src = leaf_values.get(acc) or {}
		for k in data_keys:
			row_vals[k] = flt(src.get(k, 0.0), 2)
		values_by_acc[acc] = row_vals

	# Bottom-up accumulation from leaf accounts into parent groups
	for node in reversed(coa_nodes):
		parent = node["parent_account"]
		if parent and parent in values_by_acc:
			child_vals = values_by_acc[node["account"]]
			parent_vals = values_by_acc[parent]
			for k in data_keys:
				parent_vals[k] = flt(parent_vals[k] + child_vals[k], 2)

	# Compute total column (horizontal sum for Comparative & P&L Period; last period for BS Period)
	if include_consolidated_sum:
		for acc, row_vals in values_by_acc.items():
			if is_balance_sheet_period and data_keys:
				row_vals[CONSOLIDATED_COL_KEY] = flt(row_vals[data_keys[-1]], 2)
			else:
				row_vals[CONSOLIDATED_COL_KEY] = flt(sum(row_vals[k] for k in data_keys), 2)

	# Identify non-zero descendants so parents of non-zero leaves remain visible
	non_zero_set: set[str] = set()
	if not show_zero_values:
		for node in reversed(coa_nodes):
			acc = node["account"]
			row_vals = values_by_acc[acc]
			has_val = any(abs(flt(row_vals.get(k))) >= ZERO_EPSILON for k in data_keys)
			if has_val or acc in non_zero_set:
				non_zero_set.add(acc)
				if node["parent_account"]:
					non_zero_set.add(node["parent_account"])

	output_rows: list[dict[str, Any]] = []
	for node in coa_nodes:
		acc = node["account"]
		if not show_zero_values and acc not in non_zero_set:
			continue
		output_rows.append(
			{
				**node,
				"row_type": "group" if node["is_group"] else "account",
				"values": values_by_acc[acc],
			}
		)

	return output_rows


def _build_profit_and_loss(
	company: str,
	currency: str,
	from_date: str,
	to_date: str,
	view_mode: str,
	periodicity: str,
	effective_branches: list[str],
	include_unassigned: bool,
	scope: dict[str, Any],
	show_zero_values: bool,
) -> dict[str, Any]:
	"""Execute single-query Branch-Wise Profit & Loss Statement and visual datasets."""
	branch_where, branch_params = _build_branch_where(effective_branches, include_unassigned)
	periods = _build_periods(from_date, to_date, periodicity if view_mode == "period" else "Total")

	gl_rows = frappe.db.sql(
		f"""
		SELECT
			gle.account,
			acc.root_type,
			COALESCE(acc.account_type, '') AS account_type,
			acc.account_name,
			gle.posting_date,
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(gle.debit) AS debit,
			SUM(gle.credit) AS credit
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date BETWEEN %(from_date)s AND %(to_date)s
			AND gle.is_cancelled = 0
			AND gle.voucher_type != 'Period Closing Voucher'
			AND acc.root_type IN ('Income', 'Expense')
			AND {branch_where}
		GROUP BY gle.account, acc.root_type, acc.account_type, acc.account_name, gle.posting_date, branch_key
		""",
		{
			**branch_params,
			"company": company,
			"from_date": from_date,
			"to_date": to_date,
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
		},
		as_dict=True,
	)

	# Diagnostics for Unassigned Branch activity
	unassigned_revenue = 0.0
	unassigned_expense = 0.0
	unassigned_gl_rows = 0

	# Map each GL row into its target column key
	leaf_values: dict[str, dict[str, float]] = {}
	gross_sales_by_col: dict[str, float] = {}
	returns_by_col: dict[str, float] = {}
	cogs_by_col: dict[str, float] = {}
	income_by_col: dict[str, float] = {}
	expense_by_col: dict[str, float] = {}
	expense_by_account: dict[str, dict[str, Any]] = {}

	period_ranges = [(p["key"], getdate(p["from_date"]), getdate(p["to_date"])) for p in periods]

	def _match_period_key(pdate: date) -> str | None:
		for pkey, pstart, pend in period_ranges:
			if pstart <= pdate <= pend:
				return pkey
		return None

	for r in gl_rows:
		debit = flt(r.debit)
		credit = flt(r.credit)
		amount = (credit - debit) if r.root_type == "Income" else (debit - credit)

		if r.branch_key == UNASSIGNED_BRANCH_KEY:
			if abs(debit) >= ZERO_EPSILON or abs(credit) >= ZERO_EPSILON:
				unassigned_gl_rows += 1
			if r.root_type == "Income":
				unassigned_revenue += amount
			else:
				unassigned_expense += amount

		if view_mode == "comparative":
			col_key = r.branch_key
		else:
			col_key = _match_period_key(getdate(r.posting_date))
			if not col_key:
				continue

		acc_map = leaf_values.setdefault(r.account, {})
		acc_map[col_key] = flt(acc_map.get(col_key, 0.0) + amount, 4)

		if r.root_type == "Income":
			income_by_col[col_key] = flt(income_by_col.get(col_key, 0.0) + amount, 4)
			gross_sales_by_col[col_key] = flt(gross_sales_by_col.get(col_key, 0.0) + credit, 4)
			returns_by_col[col_key] = flt(returns_by_col.get(col_key, 0.0) + debit, 4)
		else:
			expense_by_col[col_key] = flt(expense_by_col.get(col_key, 0.0) + amount, 4)
			if r.account_type == "Cost of Goods Sold":
				cogs_by_col[col_key] = flt(cogs_by_col.get(col_key, 0.0) + amount, 4)
			exp_entry = expense_by_account.setdefault(
				r.account, {"account": r.account, "label": r.account_name or r.account, "amount": 0.0, "is_cogs": r.account_type == "Cost of Goods Sold"}
			)
			exp_entry["amount"] = flt(exp_entry["amount"] + amount, 4)

	has_unassigned_activity = (
		abs(unassigned_revenue) >= ZERO_EPSILON or abs(unassigned_expense) >= ZERO_EPSILON
	)
	columns, data_keys = _resolve_statement_columns(
		view_mode, effective_branches, include_unassigned, has_unassigned_activity, scope, periods
	)
	has_total_col = any(c["key"] == CONSOLIDATED_COL_KEY for c in columns)

	income_coa = _load_coa(company, ("Income",))
	expense_coa = _load_coa(company, ("Expense",))

	income_rows = _rollup_coa_tree(
		income_coa,
		leaf_values,
		data_keys,
		include_consolidated_sum=has_total_col,
		is_balance_sheet_period=False,
		show_zero_values=show_zero_values,
	)
	expense_rows = _rollup_coa_tree(
		expense_coa,
		leaf_values,
		data_keys,
		include_consolidated_sum=has_total_col,
		is_balance_sheet_period=False,
		show_zero_values=show_zero_values,
	)

	def _build_summary_values(source_map: dict[str, float]) -> dict[str, float]:
		vals = {k: flt(source_map.get(k, 0.0), 2) for k in data_keys}
		if has_total_col:
			vals[CONSOLIDATED_COL_KEY] = flt(sum(vals[k] for k in data_keys), 2)
		return vals

	total_income_vals = _build_summary_values(income_by_col)
	total_cogs_vals = _build_summary_values(cogs_by_col)
	total_expense_vals = _build_summary_values(expense_by_col)

	gross_profit_vals: dict[str, float] = {}
	net_profit_vals: dict[str, float] = {}
	gross_margin_vals: dict[str, float] = {}
	net_margin_vals: dict[str, float] = {}

	all_col_keys = data_keys + ([CONSOLIDATED_COL_KEY] if has_total_col else [])
	for k in all_col_keys:
		inc = total_income_vals[k]
		cogs = total_cogs_vals[k]
		exp = total_expense_vals[k]
		gp = flt(inc - cogs, 2)
		np = flt(inc - exp, 2)
		gross_profit_vals[k] = gp
		net_profit_vals[k] = np
		gross_margin_vals[k] = flt((gp / inc) * 100.0, 2) if abs(inc) >= ZERO_EPSILON else 0.0
		net_margin_vals[k] = flt((np / inc) * 100.0, 2) if abs(inc) >= ZERO_EPSILON else 0.0

	# Assemble classic CPA Income Statement rows
	statement_rows: list[dict[str, Any]] = []
	statement_rows.append({"row_type": "section", "display_name": "REVENUE / INCOME", "indent": 0, "values": {}})
	statement_rows.extend(income_rows)
	statement_rows.append(
		{
			"row_type": "subtotal",
			"display_name": "Total Income (Credit)",
			"account": "__TOTAL_INCOME__",
			"indent": 0,
			"values": total_income_vals,
		}
	)
	statement_rows.append({"row_type": "section", "display_name": "EXPENSES", "indent": 0, "values": {}})
	statement_rows.extend(expense_rows)
	statement_rows.append(
		{
			"row_type": "subtotal",
			"display_name": "Total Expenses (Debit)",
			"account": "__TOTAL_EXPENSE__",
			"indent": 0,
			"values": total_expense_vals,
		}
	)
	statement_rows.append(
		{
			"row_type": "metric",
			"display_name": "Gross Profit (Income less COGS)",
			"account": "__GROSS_PROFIT__",
			"indent": 0,
			"values": gross_profit_vals,
			"margins": gross_margin_vals,
		}
	)
	statement_rows.append(
		{
			"row_type": "grand_total",
			"display_name": "Net Profit / (Loss) for the Period",
			"account": "__NET_PROFIT__",
			"indent": 0,
			"values": net_profit_vals,
			"margins": net_margin_vals,
		}
	)

	# Aggregate KPIs across displayed scope
	agg_key = CONSOLIDATED_COL_KEY if has_total_col else (data_keys[0] if data_keys else None)
	total_rev = flt(total_income_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	total_cogs = flt(total_cogs_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	total_exp = flt(total_expense_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	total_opex = flt(total_exp - total_cogs, 2)
	total_gp = flt(total_rev - total_cogs, 2)
	total_np = flt(total_rev - total_exp, 2)
	total_gross_sales = flt(sum(gross_sales_by_col.get(k, 0.0) for k in data_keys), 2)
	total_returns = flt(sum(returns_by_col.get(k, 0.0) for k in data_keys), 2)

	# Identify top performing branch in comparative view
	top_branch = None
	if view_mode == "comparative":
		branch_candidates = [
			(k, net_profit_vals.get(k, 0.0), total_income_vals.get(k, 0.0))
			for k in data_keys
			if k != UNASSIGNED_BRANCH_KEY
		]
		active_candidates = [c for c in branch_candidates if abs(c[1]) >= ZERO_EPSILON or abs(c[2]) >= ZERO_EPSILON]
		if active_candidates:
			best = max(active_candidates, key=lambda x: x[1])
			top_branch = {"branch": best[0], "net_profit": flt(best[1], 2), "revenue": flt(best[2], 2)}

	# Visual Chart Datasets
	chart_labels = [c["label"] for c in columns if not c["is_total"]]
	perf_chart = {
		"labels": chart_labels,
		"datasets": [
			{"name": "Net Revenue", "values": [flt(total_income_vals.get(k, 0.0), 2) for k in data_keys]},
			{"name": "Total Expenses", "values": [flt(total_expense_vals.get(k, 0.0), 2) for k in data_keys]},
			{"name": "Net Profit", "values": [flt(net_profit_vals.get(k, 0.0), 2) for k in data_keys]},
		],
	}

	positive_expenses = sorted(
		[e for e in expense_by_account.values() if flt(e["amount"]) > ZERO_EPSILON],
		key=lambda x: x["amount"],
		reverse=True,
	)
	exp_labels: list[str] = []
	exp_values: list[float] = []
	if positive_expenses:
		top_exp = positive_expenses[:5]
		rest_exp = sum(flt(e["amount"]) for e in positive_expenses[5:])
		for e in top_exp:
			exp_labels.append(e["label"])
			exp_values.append(flt(e["amount"], 2))
		if rest_exp >= ZERO_EPSILON:
			exp_labels.append("Other Expenses")
			exp_values.append(flt(rest_exp, 2))

	margin_ranking = []
	for col in columns:
		if col["is_total"]:
			continue
		k = col["key"]
		margin_ranking.append(
			{
				"key": k,
				"label": col["label"],
				"revenue": flt(total_income_vals.get(k, 0.0), 2),
				"gross_profit": flt(gross_profit_vals.get(k, 0.0), 2),
				"net_profit": flt(net_profit_vals.get(k, 0.0), 2),
				"gross_margin_pct": flt(gross_margin_vals.get(k, 0.0), 2),
				"net_margin_pct": flt(net_margin_vals.get(k, 0.0), 2),
			}
		)

	return {
		"columns": columns,
		"rows": statement_rows,
		"kpis": {
			"net_revenue": total_rev,
			"gross_sales": total_gross_sales,
			"sales_returns": total_returns,
			"cogs": total_cogs,
			"gross_profit": total_gp,
			"gross_margin_pct": flt((total_gp / total_rev) * 100.0, 2) if abs(total_rev) >= ZERO_EPSILON else 0.0,
			"operating_expenses": total_opex,
			"total_expenses": total_exp,
			"expense_ratio_pct": flt((total_exp / total_rev) * 100.0, 2) if abs(total_rev) >= ZERO_EPSILON else 0.0,
			"net_profit": total_np,
			"net_margin_pct": flt((total_np / total_rev) * 100.0, 2) if abs(total_rev) >= ZERO_EPSILON else 0.0,
			"top_branch": top_branch,
			"active_branch_count": len([k for k in data_keys if k != UNASSIGNED_BRANCH_KEY]),
		},
		"charts": {
			"performance": perf_chart,
			"expense_mix": {"labels": exp_labels, "values": exp_values},
			"margin_ranking": margin_ranking,
		},
		"diagnostics": {
			"dimension_active": _is_branch_dimension_active(),
			"has_unassigned_activity": has_unassigned_activity,
			"unassigned_gl_rows": unassigned_gl_rows,
			"unassigned_revenue": flt(unassigned_revenue, 2),
			"unassigned_expense": flt(unassigned_expense, 2),
			"unassigned_net_profit": flt(unassigned_revenue - unassigned_expense, 2),
		},
	}


def _build_balance_sheet(
	company: str,
	currency: str,
	from_date: str,
	to_date: str,
	view_mode: str,
	periodicity: str,
	effective_branches: list[str],
	include_unassigned: bool,
	scope: dict[str, Any],
	show_zero_values: bool,
) -> dict[str, Any]:
	"""Execute Branch-Wise Balance Sheet with exact GL-proven Provisional P&L and Equation Check."""
	branch_where, branch_params = _build_branch_where(effective_branches, include_unassigned)
	periods = _build_periods(from_date, to_date, periodicity if view_mode == "period" else "Total")
	_, fy_start_str, _ = _get_fiscal_year_dates(company, to_date)
	fy_start_dt = getdate(fy_start_str)

	# Single query from inception through to_date for BOTH Balance Sheet accounts AND
	# unclosed P&L accounts (PCV entries zero closed years into Retained Earnings automatically).
	if view_mode == "comparative":
		gl_rows = frappe.db.sql(
			f"""
			SELECT
				gle.account,
				acc.root_type,
				COALESCE(acc.account_type, '') AS account_type,
				acc.account_name,
				CASE WHEN gle.posting_date < %(fy_start)s THEN 1 ELSE 0 END AS is_prior_fy,
				COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
				SUM(gle.debit) AS debit,
				SUM(gle.credit) AS credit
			FROM `tabGL Entry` gle
			INNER JOIN `tabAccount` acc ON acc.name = gle.account
			WHERE gle.company = %(company)s
				AND gle.posting_date <= %(to_date)s
				AND gle.is_cancelled = 0
				AND {branch_where}
			GROUP BY gle.account, acc.root_type, acc.account_type, acc.account_name, is_prior_fy, branch_key
			""",
			{
				**branch_params,
				"company": company,
				"to_date": to_date,
				"fy_start": fy_start_str,
				"unassigned_key": UNASSIGNED_BRANCH_KEY,
			},
			as_dict=True,
		)
	else:
		# Period mode needs posting_date so each period end reflects exact cumulative closing balance
		gl_rows = frappe.db.sql(
			f"""
			SELECT
				gle.account,
				acc.root_type,
				COALESCE(acc.account_type, '') AS account_type,
				acc.account_name,
				gle.posting_date,
				COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
				SUM(gle.debit) AS debit,
				SUM(gle.credit) AS credit
			FROM `tabGL Entry` gle
			INNER JOIN `tabAccount` acc ON acc.name = gle.account
			WHERE gle.company = %(company)s
				AND gle.posting_date <= %(to_date)s
				AND gle.is_cancelled = 0
				AND {branch_where}
			GROUP BY gle.account, acc.root_type, acc.account_type, acc.account_name, gle.posting_date, branch_key
			""",
			{
				**branch_params,
				"company": company,
				"to_date": to_date,
				"unassigned_key": UNASSIGNED_BRANCH_KEY,
			},
			as_dict=True,
		)

	leaf_values: dict[str, dict[str, float]] = {}
	assets_by_col: dict[str, float] = {}
	liab_by_col: dict[str, float] = {}
	equity_by_col: dict[str, float] = {}
	prior_pl_by_col: dict[str, float] = {}
	current_pl_by_col: dict[str, float] = {}

	# Asset breakdown buckets for executive charts (by column)
	cash_by_col: dict[str, float] = {}
	stock_by_col: dict[str, float] = {}
	recv_by_col: dict[str, float] = {}
	fixed_by_col: dict[str, float] = {}
	clearing_by_col: dict[str, float] = {}
	other_asset_by_col: dict[str, float] = {}

	unassigned_assets = 0.0
	unassigned_gl_rows = 0

	period_ends = [(p["key"], getdate(p["to_date"])) for p in periods]
	offsetting_account = _get_branch_offsetting_account(company)

	def _classify_asset_bucket(account: str, account_type: str) -> str:
		if offsetting_account and account == offsetting_account:
			return "clearing"
		if account_type in ("Cash", "Bank"):
			return "cash"
		if account_type == "Stock":
			return "stock"
		if account_type == "Receivable":
			return "receivable"
		if account_type in ("Fixed Asset", "Accumulated Depreciation", "Capital Work in Progress"):
			return "fixed"
		return "other"

	def _accumulate_for_col(col_key: str, r: dict[str, Any], is_prior_fy: bool) -> None:
		debit = flt(r.debit)
		credit = flt(r.credit)
		rt = r.root_type

		if rt == "Asset":
			val = debit - credit
			acc_map = leaf_values.setdefault(r.account, {})
			acc_map[col_key] = flt(acc_map.get(col_key, 0.0) + val, 4)
			assets_by_col[col_key] = flt(assets_by_col.get(col_key, 0.0) + val, 4)

			bucket = _classify_asset_bucket(r.account, r.account_type)
			if bucket == "cash":
				cash_by_col[col_key] = flt(cash_by_col.get(col_key, 0.0) + val, 4)
			elif bucket == "stock":
				stock_by_col[col_key] = flt(stock_by_col.get(col_key, 0.0) + val, 4)
			elif bucket == "receivable":
				recv_by_col[col_key] = flt(recv_by_col.get(col_key, 0.0) + val, 4)
			elif bucket == "fixed":
				fixed_by_col[col_key] = flt(fixed_by_col.get(col_key, 0.0) + val, 4)
			elif bucket == "clearing":
				clearing_by_col[col_key] = flt(clearing_by_col.get(col_key, 0.0) + val, 4)
			else:
				other_asset_by_col[col_key] = flt(other_asset_by_col.get(col_key, 0.0) + val, 4)

		elif rt == "Liability":
			val = credit - debit
			acc_map = leaf_values.setdefault(r.account, {})
			acc_map[col_key] = flt(acc_map.get(col_key, 0.0) + val, 4)
			liab_by_col[col_key] = flt(liab_by_col.get(col_key, 0.0) + val, 4)

		elif rt == "Equity":
			val = credit - debit
			acc_map = leaf_values.setdefault(r.account, {})
			acc_map[col_key] = flt(acc_map.get(col_key, 0.0) + val, 4)
			equity_by_col[col_key] = flt(equity_by_col.get(col_key, 0.0) + val, 4)

		elif rt in ("Income", "Expense"):
			# Credit-normal profit contribution (Credit - Debit)
			pl_val = credit - debit
			if is_prior_fy:
				prior_pl_by_col[col_key] = flt(prior_pl_by_col.get(col_key, 0.0) + pl_val, 4)
			else:
				current_pl_by_col[col_key] = flt(current_pl_by_col.get(col_key, 0.0) + pl_val, 4)

	for r in gl_rows:
		if r.branch_key == UNASSIGNED_BRANCH_KEY:
			if abs(flt(r.debit)) >= ZERO_EPSILON or abs(flt(r.credit)) >= ZERO_EPSILON:
				unassigned_gl_rows += 1
			if r.root_type == "Asset":
				unassigned_assets += flt(r.debit) - flt(r.credit)

		if view_mode == "comparative":
			_accumulate_for_col(r.branch_key, r, bool(r.is_prior_fy))
		else:
			pdate = getdate(r.posting_date)
			for pkey, pend in period_ends:
				if pdate <= pend:
					_, p_fy_start_str, _ = _get_fiscal_year_dates(company, pend)
					_accumulate_for_col(pkey, r, pdate < getdate(p_fy_start_str))

	has_unassigned_activity = (
		unassigned_gl_rows > 0
		and (
			abs(assets_by_col.get(UNASSIGNED_BRANCH_KEY, 0.0)) >= ZERO_EPSILON
			or abs(liab_by_col.get(UNASSIGNED_BRANCH_KEY, 0.0)) >= ZERO_EPSILON
			or abs(equity_by_col.get(UNASSIGNED_BRANCH_KEY, 0.0)) >= ZERO_EPSILON
			or abs(prior_pl_by_col.get(UNASSIGNED_BRANCH_KEY, 0.0)) >= ZERO_EPSILON
			or abs(current_pl_by_col.get(UNASSIGNED_BRANCH_KEY, 0.0)) >= ZERO_EPSILON
		)
	)
	columns, data_keys = _resolve_statement_columns(
		view_mode, effective_branches, include_unassigned, has_unassigned_activity, scope, periods
	)
	has_total_col = any(c["key"] == CONSOLIDATED_COL_KEY for c in columns)
	is_bs_period = view_mode == "period"

	asset_coa = _load_coa(company, ("Asset",))
	liab_coa = _load_coa(company, ("Liability",))
	equity_coa = _load_coa(company, ("Equity",))

	asset_rows = _rollup_coa_tree(
		asset_coa,
		leaf_values,
		data_keys,
		include_consolidated_sum=has_total_col,
		is_balance_sheet_period=is_bs_period,
		show_zero_values=show_zero_values,
	)
	liab_rows = _rollup_coa_tree(
		liab_coa,
		leaf_values,
		data_keys,
		include_consolidated_sum=has_total_col,
		is_balance_sheet_period=is_bs_period,
		show_zero_values=show_zero_values,
	)
	equity_rows = _rollup_coa_tree(
		equity_coa,
		leaf_values,
		data_keys,
		include_consolidated_sum=has_total_col,
		is_balance_sheet_period=is_bs_period,
		show_zero_values=show_zero_values,
	)

	def _build_bs_summary(source_map: dict[str, float]) -> dict[str, float]:
		vals = {k: flt(source_map.get(k, 0.0), 2) for k in data_keys}
		if has_total_col:
			if is_bs_period and data_keys:
				vals[CONSOLIDATED_COL_KEY] = flt(vals[data_keys[-1]], 2)
			else:
				vals[CONSOLIDATED_COL_KEY] = flt(sum(vals[k] for k in data_keys), 2)
		return vals

	total_assets_vals = _build_bs_summary(assets_by_col)
	total_liab_vals = _build_bs_summary(liab_by_col)
	total_equity_vals = _build_bs_summary(equity_by_col)
	prior_pl_vals = _build_bs_summary(prior_pl_by_col)
	current_pl_vals = _build_bs_summary(current_pl_by_col)

	all_col_keys = data_keys + ([CONSOLIDATED_COL_KEY] if has_total_col else [])
	total_credit_vals: dict[str, float] = {}
	variance_vals: dict[str, float] = {}
	imbalanced_branches: list[dict[str, Any]] = []

	for k in all_col_keys:
		credit_side = flt(
			total_liab_vals[k] + total_equity_vals[k] + prior_pl_vals[k] + current_pl_vals[k], 2
		)
		total_credit_vals[k] = credit_side
		var = flt(total_assets_vals[k] - credit_side, 2)
		variance_vals[k] = var
		if k != CONSOLIDATED_COL_KEY and abs(var) >= ZERO_EPSILON:
			label = UNASSIGNED_BRANCH_LABEL if k == UNASSIGNED_BRANCH_KEY else k
			imbalanced_branches.append({"key": k, "label": label, "variance": var})

	has_prior_pl = any(abs(prior_pl_vals[k]) >= ZERO_EPSILON for k in all_col_keys)
	has_variance = any(abs(variance_vals[k]) >= ZERO_EPSILON for k in all_col_keys)

	statement_rows: list[dict[str, Any]] = []
	statement_rows.append({"row_type": "section", "display_name": "ASSETS", "indent": 0, "values": {}})
	statement_rows.extend(asset_rows)
	statement_rows.append(
		{
			"row_type": "grand_total",
			"display_name": "Total Assets (Debit)",
			"account": "__TOTAL_ASSETS__",
			"indent": 0,
			"values": total_assets_vals,
		}
	)
	statement_rows.append({"row_type": "section", "display_name": "LIABILITIES", "indent": 0, "values": {}})
	statement_rows.extend(liab_rows)
	statement_rows.append(
		{
			"row_type": "subtotal",
			"display_name": "Total Liabilities (Credit)",
			"account": "__TOTAL_LIABILITIES__",
			"indent": 0,
			"values": total_liab_vals,
		}
	)
	statement_rows.append({"row_type": "section", "display_name": "EQUITY & RETAINED EARNINGS", "indent": 0, "values": {}})
	statement_rows.extend(equity_rows)
	statement_rows.append(
		{
			"row_type": "subtotal",
			"display_name": "Total Equity (Credit)",
			"account": "__TOTAL_EQUITY__",
			"indent": 0,
			"values": total_equity_vals,
		}
	)
	if has_prior_pl:
		statement_rows.append(
			{
				"row_type": "metric",
				"display_name": "Unclosed Prior Fiscal Years Profit / (Loss)",
				"account": "__PRIOR_FY_PL__",
				"indent": 0,
				"values": prior_pl_vals,
			}
		)
	statement_rows.append(
		{
			"row_type": "metric",
			"display_name": "Provisional Profit / (Loss) — Current Period",
			"account": "__PROVISIONAL_PL__",
			"indent": 0,
			"values": current_pl_vals,
		}
	)
	statement_rows.append(
		{
			"row_type": "grand_total",
			"display_name": "Total Liabilities, Equity & Profit / (Loss)",
			"account": "__TOTAL_LIAB_EQUITY__",
			"indent": 0,
			"values": total_credit_vals,
		}
	)
	statement_rows.append(
		{
			"row_type": "check",
			"display_name": "Accounting Equation Variance (Assets less Liab. & Equity)",
			"account": "__BALANCE_VARIANCE__",
			"indent": 0,
			"values": variance_vals,
		}
	)

	# Aggregate KPIs
	agg_key = CONSOLIDATED_COL_KEY if has_total_col else (data_keys[-1] if data_keys else None)
	agg_assets = flt(total_assets_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	agg_liab = flt(total_liab_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	agg_equity = flt(total_equity_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	agg_provisional = flt(
		(prior_pl_vals.get(agg_key, 0.0) + current_pl_vals.get(agg_key, 0.0)) if agg_key else 0.0, 2
	)
	agg_total_credit = flt(total_credit_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)
	agg_variance = flt(variance_vals.get(agg_key, 0.0) if agg_key else 0.0, 2)

	def _agg_bucket(bmap: dict[str, float]) -> float:
		if not data_keys:
			return 0.0
		if is_bs_period:
			return flt(bmap.get(data_keys[-1], 0.0), 2)
		return flt(sum(bmap.get(k, 0.0) for k in data_keys), 2)

	agg_cash = _agg_bucket(cash_by_col)
	agg_stock = _agg_bucket(stock_by_col)
	agg_recv = _agg_bucket(recv_by_col)
	agg_fixed = _agg_bucket(fixed_by_col)
	agg_clearing = _agg_bucket(clearing_by_col)
	agg_other = _agg_bucket(other_asset_by_col)

	chart_labels = [c["label"] for c in columns if not c["is_total"]]
	position_chart = {
		"labels": chart_labels,
		"datasets": [
			{"name": "Total Assets", "values": [flt(total_assets_vals.get(k, 0.0), 2) for k in data_keys]},
			{"name": "Total Liabilities", "values": [flt(total_liab_vals.get(k, 0.0), 2) for k in data_keys]},
			{
				"name": "Equity & Profit",
				"values": [
					flt(total_equity_vals.get(k, 0.0) + prior_pl_vals.get(k, 0.0) + current_pl_vals.get(k, 0.0), 2)
					for k in data_keys
				],
			},
		],
	}

	asset_mix_pairs = [
		("Cash & Bank", agg_cash),
		("Inventory / Stock", agg_stock),
		("Receivables", agg_recv),
		("Fixed Assets", agg_fixed),
		("Other Assets", agg_other),
	]
	if abs(agg_clearing) >= ZERO_EPSILON and agg_clearing > 0:
		asset_mix_pairs.append(("Inter-Branch Clearing", agg_clearing))
	asset_mix_filtered = [(lbl, val) for lbl, val in asset_mix_pairs if val > ZERO_EPSILON]

	branch_liquidity = []
	for col in columns:
		if col["is_total"]:
			continue
		k = col["key"]
		branch_liquidity.append(
			{
				"key": k,
				"label": col["label"],
				"cash": flt(cash_by_col.get(k, 0.0), 2),
				"stock": flt(stock_by_col.get(k, 0.0), 2),
				"clearing": flt(clearing_by_col.get(k, 0.0), 2),
				"total_assets": flt(total_assets_vals.get(k, 0.0), 2),
				"variance": flt(variance_vals.get(k, 0.0), 2),
			}
		)

	return {
		"columns": columns,
		"rows": statement_rows,
		"kpis": {
			"total_assets": agg_assets,
			"cash_and_bank": agg_cash,
			"inventory_assets": agg_stock,
			"receivables": agg_recv,
			"fixed_assets": agg_fixed,
			"inter_branch_clearing": agg_clearing,
			"total_liabilities": agg_liab,
			"total_equity": agg_equity,
			"provisional_pl": agg_provisional,
			"total_liab_and_equity": agg_total_credit,
			"balance_variance": agg_variance,
			"is_balanced": not has_variance,
			"debt_to_asset_pct": flt((agg_liab / agg_assets) * 100.0, 2) if abs(agg_assets) >= ZERO_EPSILON else 0.0,
		},
		"charts": {
			"position": position_chart,
			"asset_mix": {
				"labels": [p[0] for p in asset_mix_filtered],
				"values": [flt(p[1], 2) for p in asset_mix_filtered],
			},
			"branch_liquidity": branch_liquidity,
		},
		"diagnostics": {
			"dimension_active": _is_branch_dimension_active(),
			"has_unassigned_activity": has_unassigned_activity,
			"unassigned_gl_rows": unassigned_gl_rows,
			"unassigned_assets": flt(unassigned_assets, 2),
			"has_variance": has_variance,
			"imbalanced_branches": imbalanced_branches,
		},
	}


def _build_statement_payload(
	*,
	statement: str = "profit_and_loss",
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	view_mode: str = "comparative",
	periodicity: str = "Monthly",
	branches: list[str] | str | None = None,
	show_zero_values: int | bool = 0,
) -> dict[str, Any]:
	"""Validate inputs, enforce ``Branch`` User Permission scope, and compute financial statement."""
	if statement not in VALID_STATEMENTS:
		frappe.throw(_("Invalid statement type: {0}").format(statement), frappe.ValidationError)

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	fy_name, fy_start, fy_end = _get_fiscal_year_dates(resolved_company, to_date or today())

	eff_to = str(getdate(to_date or today()))
	eff_from = str(getdate(from_date or fy_start))
	if getdate(eff_from) > getdate(eff_to):
		frappe.throw(_("From Date cannot be later than To Date."), frappe.ValidationError)

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)

	eff_view_mode = view_mode if view_mode in VALID_VIEW_MODES else "comparative"
	# Single-branch restricted users default naturally into single-branch view
	if scope["is_restricted"] and len(scope["permitted_branches"]) == 1 and eff_view_mode == "comparative":
		# Still allow 1-branch comparative or switch cleanly; keep what UI asked without leaking other branches
		pass

	eff_periodicity = periodicity if periodicity in VALID_PERIODICITIES else "Monthly"
	show_zeros = bool(cint(show_zero_values))

	if statement == "profit_and_loss":
		body = _build_profit_and_loss(
			company=resolved_company,
			currency=currency,
			from_date=eff_from,
			to_date=eff_to,
			view_mode=eff_view_mode,
			periodicity=eff_periodicity,
			effective_branches=effective_branches,
			include_unassigned=include_unassigned,
			scope=scope,
			show_zero_values=show_zeros,
		)
		stmt_title = "BRANCH-WISE PROFIT & LOSS STATEMENT"
	else:
		body = _build_balance_sheet(
			company=resolved_company,
			currency=currency,
			from_date=eff_from,
			to_date=eff_to,
			view_mode=eff_view_mode,
			periodicity=eff_periodicity,
			effective_branches=effective_branches,
			include_unassigned=include_unassigned,
			scope=scope,
			show_zero_values=show_zeros,
		)
		stmt_title = "BRANCH-WISE BALANCE SHEET"

	if not effective_branches and include_unassigned:
		branch_scope_label = UNASSIGNED_BRANCH_LABEL
	elif len(effective_branches) == 1 and not include_unassigned:
		branch_scope_label = effective_branches[0]
	elif scope["is_restricted"]:
		branch_scope_label = ", ".join(effective_branches)
	elif len(effective_branches) == len(scope["permitted_branches"]) and include_unassigned:
		branch_scope_label = "All Branches (Consolidated)"
	else:
		parts = list(effective_branches)
		if include_unassigned:
			parts.append(UNASSIGNED_BRANCH_LABEL)
		branch_scope_label = ", ".join(parts)

	user_fullname = frappe.db.get_value("User", frappe.session.user, "full_name") or frappe.session.user

	return {
		"meta": {
			"statement": statement,
			"statement_title": stmt_title,
			"report_title": f"{resolved_company.upper()} — {stmt_title}",
			"company": resolved_company,
			"currency": currency,
			"fiscal_year": fy_name,
			"from_date": eff_from,
			"to_date": eff_to,
			"view_mode": eff_view_mode,
			"periodicity": eff_periodicity,
			"branch_scope_label": branch_scope_label,
			"effective_branches": effective_branches,
			"include_unassigned": include_unassigned,
			"is_restricted": scope["is_restricted"],
			"can_view_all": scope["can_view_all"],
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
			"generated_by": frappe.session.user,
			"generated_by_name": user_fullname,
		},
		**body,
	}


@frappe.whitelist()
def get_filter_context(company: str | None = None) -> dict[str, Any]:
	"""Return authorized ``Branch`` list, default company, fiscal year dates, and capabilities."""
	_assert_page_access()

	resolved_company = get_default_company(company)
	companies = frappe.get_all("Company", pluck="name", order_by="name asc", ignore_permissions=True)
	currency = (
		frappe.get_cached_value("Company", resolved_company, "default_currency")
		if resolved_company
		else "AFN"
	) or "AFN"
	fy_name, fy_start, fy_end = (
		_get_fiscal_year_dates(resolved_company, today())
		if resolved_company
		else ("", today(), today())
	)

	scope = get_user_branch_scope(company=resolved_company)
	branch_options = [{"value": b, "label": b} for b in scope["permitted_branches"]]
	if scope["can_view_unassigned"]:
		branch_options.append({"value": UNASSIGNED_BRANCH_KEY, "label": UNASSIGNED_BRANCH_LABEL})

	return {
		"company": resolved_company,
		"companies": companies,
		"currency": currency,
		"fiscal_year": fy_name,
		"default_from_date": fy_start,
		"default_to_date": today(),
		"fy_end_date": fy_end,
		"is_restricted": scope["is_restricted"],
		"can_view_all": scope["can_view_all"],
		"can_view_unassigned": scope["can_view_unassigned"],
		"permitted_branches": scope["permitted_branches"],
		"branch_options": branch_options,
		"default_branch": scope["default_branch"],
		"default_view_mode": "period" if (scope["is_restricted"] and len(scope["permitted_branches"]) == 1) else "comparative",
		"dimension_active": _is_branch_dimension_active(),
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
		"unassigned_label": UNASSIGNED_BRANCH_LABEL,
	}


@frappe.whitelist()
def get_financial_statement(
	statement: str = "profit_and_loss",
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	view_mode: str = "comparative",
	periodicity: str = "Monthly",
	branches: list[str] | str | None = None,
	show_zero_values: int | bool = 0,
) -> dict[str, Any]:
	"""Return structured Branch-Wise Profit & Loss or Balance Sheet with KPIs & Chart Data."""
	_assert_page_access()
	return _build_statement_payload(
		statement=statement,
		company=company,
		from_date=from_date,
		to_date=to_date,
		view_mode=view_mode,
		periodicity=periodicity,
		branches=branches,
		show_zero_values=show_zero_values,
	)


@frappe.whitelist()
def export_financial_statement_excel(
	statement: str = "profit_and_loss",
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	view_mode: str = "comparative",
	periodicity: str = "Monthly",
	branches: list[str] | str | None = None,
	show_zero_values: int | bool = 0,
	package: int | bool = 0,
) -> None:
	"""Stream a CPA-grade Excel (.xlsx) financial statement or 2-sheet Financial Package."""
	_assert_page_access()

	is_package = bool(cint(package))
	if is_package:
		pnl_data = _build_statement_payload(
			statement="profit_and_loss",
			company=company,
			from_date=from_date,
			to_date=to_date,
			view_mode=view_mode,
			periodicity=periodicity,
			branches=branches,
			show_zero_values=show_zero_values,
		)
		bs_data = _build_statement_payload(
			statement="balance_sheet",
			company=company,
			from_date=from_date,
			to_date=to_date,
			view_mode=view_mode,
			periodicity=periodicity,
			branches=branches,
			show_zero_values=show_zero_values,
		)
		xlsx_bytes = build_financial_package_xlsx(pnl_data, bs_data)
		meta = pnl_data["meta"]
		filename = build_export_filename(
			company=meta["company"],
			statement_slug="Financial_Package",
			branch_label=meta["branch_scope_label"],
			from_date=meta["from_date"],
			to_date=meta["to_date"],
		)
	else:
		data = _build_statement_payload(
			statement=statement,
			company=company,
			from_date=from_date,
			to_date=to_date,
			view_mode=view_mode,
			periodicity=periodicity,
			branches=branches,
			show_zero_values=show_zero_values,
		)
		xlsx_bytes = build_statement_xlsx(data)
		meta = data["meta"]
		slug = "Profit_and_Loss" if statement == "profit_and_loss" else "Balance_Sheet"
		filename = build_export_filename(
			company=meta["company"],
			statement_slug=slug,
			branch_label=meta["branch_scope_label"],
			from_date=meta["from_date"],
			to_date=meta["to_date"],
		)

	provide_binary_file(filename, "xlsx", xlsx_bytes)
