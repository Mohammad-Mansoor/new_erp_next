from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from jahan_kodak.branch_accounting.permissions import (
	get_user_branch_scope,
	resolve_authorized_branches,
)
from jahan_kodak.branch_accounting.setup import (
	UNASSIGNED_BRANCH_KEY,
	UNASSIGNED_BRANCH_LABEL,
	get_default_company,
)


def execute(filters=None):
	if not filters:
		filters = {}
	elif isinstance(filters, str):
		filters = frappe.parse_json(filters)

	company = get_default_company(filters.get("company"))
	if not company:
		return get_columns("AFN"), []

	currency = frappe.get_cached_value("Company", company, "default_currency") or "AFN"
	columns = get_columns(currency)
	data = get_data(filters, company)
	chart = get_chart_data(data)
	return columns, data, None, chart


def get_columns(currency: str):
	return [
		{
			"fieldname": "branch",
			"label": _("Branch"),
			"fieldtype": "Data",
			"width": 190,
		},
		{
			"fieldname": "gross_sales",
			"label": _("Gross Sales ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 140,
		},
		{
			"fieldname": "sales_returns",
			"label": _("Sales Returns ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 140,
		},
		{
			"fieldname": "net_sales",
			"label": _("Net Revenue ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 145,
		},
		{
			"fieldname": "cogs",
			"label": _("COGS ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 135,
		},
		{
			"fieldname": "gross_profit",
			"label": _("Gross Profit ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 145,
		},
		{
			"fieldname": "gross_margin_pct",
			"label": _("Gross Margin %"),
			"fieldtype": "Percent",
			"width": 115,
		},
		{
			"fieldname": "operating_expenses",
			"label": _("Operating Expenses ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 165,
		},
		{
			"fieldname": "loyalty_expense",
			"label": _("Loyalty Expense ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 145,
		},
		{
			"fieldname": "net_profit",
			"label": _("Net Profit ({0})").format(currency),
			"fieldtype": "Currency",
			"width": 145,
		},
		{
			"fieldname": "net_margin_pct",
			"label": _("Net Margin %"),
			"fieldtype": "Percent",
			"width": 110,
		},
	]


def get_data(filters: dict, company: str) -> list[dict]:
	if not frappe.db.has_column("GL Entry", "branch"):
		return []

	from_date = filters.get("from_date")
	to_date = filters.get("to_date")
	if not from_date or not to_date:
		return []

	scope = get_user_branch_scope(company=company)
	requested_branch = filters.get("branch")
	effective_branches, include_unassigned = resolve_authorized_branches(requested_branch, scope)

	if not effective_branches and not include_unassigned:
		return []

	branch_clauses: list[str] = []
	params: dict = {
		"company": company,
		"from_date": from_date,
		"to_date": to_date,
	}
	if effective_branches:
		branch_clauses.append("gle.branch IN %(branches)s")
		params["branches"] = tuple(effective_branches)
	if include_unassigned:
		branch_clauses.append("(gle.branch IS NULL OR TRIM(gle.branch) = '')")

	branch_where = " OR ".join(branch_clauses)

	# Single batched SQL query — correctly separates Gross Sales (Income credits) from
	# Sales Returns / Income debits (fixes prior netting bug) and excludes Period Closing Vouchers.
	rows = frappe.db.sql(
		f"""
		SELECT
			COALESCE(NULLIF(TRIM(gle.branch), ''), %(unassigned_key)s) AS branch_key,
			SUM(CASE WHEN acc.root_type = 'Income' THEN gle.credit ELSE 0 END) AS gross_sales,
			SUM(CASE WHEN acc.root_type = 'Income' THEN gle.debit ELSE 0 END) AS sales_returns,
			SUM(CASE WHEN acc.account_type = 'Cost of Goods Sold' THEN gle.debit - gle.credit ELSE 0 END) AS cogs,
			SUM(
				CASE
					WHEN acc.root_type = 'Expense'
						AND acc.account_name LIKE '%%Loyalty Program Expense%%'
					THEN gle.debit - gle.credit
					ELSE 0
				END
			) AS loyalty_expense,
			SUM(
				CASE
					WHEN acc.root_type = 'Expense'
						AND COALESCE(acc.account_type, '') != 'Cost of Goods Sold'
						AND acc.account_name NOT LIKE '%%Loyalty Program Expense%%'
					THEN gle.debit - gle.credit
					ELSE 0
				END
			) AS operating_expenses
		FROM `tabGL Entry` gle
		INNER JOIN `tabAccount` acc ON acc.name = gle.account
		WHERE gle.company = %(company)s
			AND gle.posting_date BETWEEN %(from_date)s AND %(to_date)s
			AND gle.is_cancelled = 0
			AND gle.voucher_type != 'Period Closing Voucher'
			AND acc.root_type IN ('Income', 'Expense')
			AND ({branch_where})
		GROUP BY branch_key
		""",
		{**params, "unassigned_key": UNASSIGNED_BRANCH_KEY},
		as_dict=True,
	)

	agg_by_branch = {r["branch_key"]: r for r in rows}

	ordered_keys = list(effective_branches)
	if include_unassigned and UNASSIGNED_BRANCH_KEY in agg_by_branch:
		unassigned_agg = agg_by_branch[UNASSIGNED_BRANCH_KEY]
		has_activity = any(
			abs(flt(unassigned_agg.get(k))) > 0.0001
			for k in ("gross_sales", "sales_returns", "cogs", "loyalty_expense", "operating_expenses")
		)
		if has_activity:
			ordered_keys.append(UNASSIGNED_BRANCH_KEY)

	data: list[dict] = []
	for b_key in ordered_keys:
		agg = agg_by_branch.get(b_key) or {}
		gross_sales = flt(agg.get("gross_sales"), 2)
		sales_returns = flt(agg.get("sales_returns"), 2)
		net_sales = flt(gross_sales - sales_returns, 2)
		cogs = flt(agg.get("cogs"), 2)
		gross_profit = flt(net_sales - cogs, 2)
		operating_expenses = flt(agg.get("operating_expenses"), 2)
		loyalty_expense = flt(agg.get("loyalty_expense"), 2)
		net_profit = flt(gross_profit - (operating_expenses + loyalty_expense), 2)

		gross_margin = flt((gross_profit / net_sales) * 100.0, 2) if abs(net_sales) > 0.0001 else 0.0
		net_margin = flt((net_profit / net_sales) * 100.0, 2) if abs(net_sales) > 0.0001 else 0.0

		data.append(
			{
				"branch": UNASSIGNED_BRANCH_LABEL if b_key == UNASSIGNED_BRANCH_KEY else b_key,
				"branch_key": b_key,
				"gross_sales": gross_sales,
				"sales_returns": sales_returns,
				"net_sales": net_sales,
				"cogs": cogs,
				"gross_profit": gross_profit,
				"gross_margin_pct": gross_margin,
				"operating_expenses": operating_expenses,
				"loyalty_expense": loyalty_expense,
				"net_profit": net_profit,
				"net_margin_pct": net_margin,
			}
		)

	return data


def get_chart_data(data: list[dict]) -> dict | None:
	if not data:
		return None
	labels = [row["branch"] for row in data]
	return {
		"data": {
			"labels": labels,
			"datasets": [
				{"name": _("Net Revenue"), "values": [flt(r["net_sales"], 2) for r in data]},
				{"name": _("Gross Profit"), "values": [flt(r["gross_profit"], 2) for r in data]},
				{"name": _("Net Profit"), "values": [flt(r["net_profit"], 2) for r in data]},
			],
		},
		"type": "bar",
		"colors": ["#1E3A5F", "#0F766E", "#B45309"],
	}
