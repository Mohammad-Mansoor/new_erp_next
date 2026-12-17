from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import (
	add_days,
	add_months,
	add_years,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	today,
)

from jahan_kodak.api.ceo_dashboard.permissions import (
	assert_ceo_page_access,
	get_allowed_tabs,
	is_ceo_admin,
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

ZERO_EPS = 0.005


def resolve_date_range(
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	company: str | None = None,
) -> tuple[date, date]:
	"""Resolve executive date range from explicit dates or named preset."""
	ref = getdate(today())
	p = (preset or "").strip().lower()

	if p == "today":
		start_dt, end_dt = ref, ref
	elif p == "yesterday":
		y = add_days(ref, -1)
		start_dt, end_dt = y, y
	elif p == "last_7d":
		start_dt, end_dt = add_days(ref, -6), ref
	elif p == "last_30d":
		start_dt, end_dt = add_days(ref, -29), ref
	elif p == "mtd":
		start_dt, end_dt = get_first_day(ref), ref
	elif p == "last_month":
		prev_m = add_months(ref, -1)
		start_dt, end_dt = get_first_day(prev_m), get_last_day(prev_m)
	elif p == "qtd":
		q_start_month = ((ref.month - 1) // 3) * 3 + 1
		start_dt, end_dt = date(ref.year, q_start_month, 1), ref
	elif p == "ytd":
		start_dt = _get_fiscal_year_start(company, ref)
		end_dt = ref
	else:
		end_dt = getdate(to_date or ref)
		start_dt = getdate(from_date) if from_date else get_first_day(end_dt)

	if start_dt > end_dt:
		frappe.throw(_("From Date cannot be later than To Date."), frappe.ValidationError)

	return start_dt, end_dt


def _get_fiscal_year_start(company: str | None, ref: date) -> date:
	fy = frappe.db.sql(
		"""
		SELECT fy.year_start_date
		FROM `tabFiscal Year` fy
		LEFT JOIN `tabFiscal Year Company` fyc ON fyc.parent = fy.name
		WHERE fy.disabled = 0
			AND %(ref)s BETWEEN fy.year_start_date AND fy.year_end_date
			AND (%(company)s IS NULL OR fyc.company = %(company)s OR fyc.company IS NULL)
		ORDER BY CASE WHEN fyc.company = %(company)s THEN 0 ELSE 1 END, fy.year_start_date DESC
		LIMIT 1
		""",
		{"ref": ref, "company": company},
		as_dict=True,
	)
	if fy and fy[0].year_start_date:
		return getdate(fy[0].year_start_date)
	return date(ref.year, 1, 1)


def resolve_comparison_range(
	start_dt: date,
	end_dt: date,
	compare_mode: str = "previous_period",
) -> tuple[date, date, str]:
	"""Return ``(comp_start, comp_end, label)`` for equal-length previous period or YoY."""
	mode = (compare_mode or "previous_period").strip().lower()
	if mode == "last_year":
		c_start = getdate(add_years(start_dt, -1))
		c_end = getdate(add_years(end_dt, -1))
		return c_start, c_end, "vs. Same Period Last Year"

	span_days = (end_dt - start_dt).days + 1
	c_end = add_days(start_dt, -1)
	c_start = add_days(c_end, -(span_days - 1))
	return getdate(c_start), getdate(c_end), "vs. Previous Period"


def compute_delta(current: float, previous: float) -> dict[str, Any]:
	"""Compute period-over-period absolute and percentage deltas safely."""
	cur = flt(current, 2)
	prev = flt(previous, 2)
	diff = flt(cur - prev, 2)
	if abs(prev) >= ZERO_EPS:
		pct = flt((diff / abs(prev)) * 100.0, 1)
	elif abs(cur) >= ZERO_EPS:
		pct = 100.0 if cur > 0 else -100.0
	else:
		pct = 0.0
	return {
		"current": cur,
		"previous": prev,
		"diff": diff,
		"pct": pct,
		"direction": "up" if diff > ZERO_EPS else ("down" if diff < -ZERO_EPS else "flat"),
	}


def build_gl_branch_where(
	effective_branches: list[str],
	include_unassigned: bool,
	*,
	alias: str = "gle",
) -> tuple[str, dict[str, Any]]:
	"""Build parameterized SQL clause for ``branch`` filtering on GL Entry or vouchers."""
	clauses: list[str] = []
	params: dict[str, Any] = {}
	if effective_branches:
		clauses.append(f"{alias}.branch IN %(branches)s")
		params["branches"] = tuple(effective_branches)
	if include_unassigned:
		clauses.append(f"({alias}.branch IS NULL OR TRIM({alias}.branch) = '')")
	if not clauses:
		return "1 = 0", params
	return "(" + " OR ".join(clauses) + ")", params


def build_sparkline_buckets(start_dt: date, end_dt: date, max_points: int = 14) -> list[tuple[date, date]]:
	"""Split ``[start_dt, end_dt]`` into up to ``max_points`` contiguous date buckets for sparklines."""
	total_days = max((end_dt - start_dt).days + 1, 1)
	n = min(total_days, max_points)
	buckets: list[tuple[date, date]] = []
	for i in range(n):
		b_start = start_dt + timedelta(days=(i * total_days) // n)
		b_end = start_dt + timedelta(days=(((i + 1) * total_days) // n) - 1)
		if b_end < b_start:
			b_end = b_start
		if i == n - 1:
			b_end = end_dt
		buckets.append((b_start, b_end))
	return buckets


@frappe.whitelist()
def get_command_center_context(company: str | None = None) -> dict[str, Any]:
	"""Return authorized tabs, companies, branches, default dates, and admin flags."""
	assert_ceo_page_access()
	allowed_tabs = get_allowed_tabs()
	if not allowed_tabs:
		frappe.throw(
			_(
				"You have page access to the CEO Command Center, but no dashboard tabs have been "
				"assigned to your Role or User yet. Contact your System Manager to configure "
				"CEO Dashboard Access."
			),
			frappe.PermissionError,
		)

	resolved_company = get_default_company(company)
	companies = frappe.get_all("Company", pluck="name", order_by="name asc", ignore_permissions=True)
	currency = (
		frappe.get_cached_value("Company", resolved_company, "default_currency")
		if resolved_company
		else "AFN"
	) or "AFN"

	scope = get_user_branch_scope(company=resolved_company)
	branch_options = [{"value": b, "label": b} for b in scope["permitted_branches"]]
	if scope["can_view_unassigned"]:
		branch_options.append({"value": UNASSIGNED_BRANCH_KEY, "label": UNASSIGNED_BRANCH_LABEL})

	ref = getdate(today())
	mtd_start = get_first_day(ref)

	return {
		"company": resolved_company,
		"companies": companies,
		"currency": currency,
		"default_preset": "mtd",
		"default_from_date": str(mtd_start),
		"default_to_date": str(ref),
		"allowed_tabs": allowed_tabs,
		"default_tab": allowed_tabs[0]["key"],
		"is_admin": is_ceo_admin(),
		"is_branch_restricted": scope["is_restricted"],
		"can_view_all_branches": scope["can_view_all"],
		"branch_options": branch_options,
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
		"unassigned_label": UNASSIGNED_BRANCH_LABEL,
	}
