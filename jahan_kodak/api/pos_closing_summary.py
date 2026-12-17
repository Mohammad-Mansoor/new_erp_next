from __future__ import annotations

from datetime import datetime
from typing import Any

import frappe
from frappe import _
from frappe.core.doctype.custom_role.custom_role import get_custom_allowed_roles
from frappe.desk.utils import provide_binary_file
from frappe.utils import cint, flt, get_datetime, getdate, has_common, now_datetime, today

from jahan_kodak.api.pos_closing_summary_excel import (
	build_closing_summary_xlsx,
	build_export_filename,
)

PAGE_NAME = "pos-closing-summary"
MAX_DATE_RANGE_DAYS = 90
VALID_SHIFT_STATUSES = ("All", "Closed", "Open")


def _format_dt(value: Any) -> str:
	if not value:
		return ""
	try:
		dt = get_datetime(value)
		return dt.strftime("%Y-%m-%d %H:%M:%S")
	except Exception:
		return str(value)[:19]


def _get_effective_page_roles() -> list[str]:
	"""Return the authoritative roles allowed to access ``PAGE_NAME``.

	Matches Frappe's Role Permission for Page and Report semantics: if a ``Custom Role``
	record exists for this page, its roles replace the standard Page roles; otherwise
	the Page's standard ``Has Role`` entries apply (defaulting to ``System Manager``).
	"""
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

	return ["System Manager"]


def _assert_page_access() -> None:
	"""Enforce server-side Page permission on every API and Excel export request."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(
			_("Please log in to access the POS Closing Summary."),
			frappe.PermissionError,
		)

	if user == "Administrator":
		return

	allowed_roles = _get_effective_page_roles()
	user_roles = frappe.get_roles(user)
	if not allowed_roles or not has_common(user_roles, allowed_roles):
		frappe.throw(
			_("You do not have permission to access the POS Closing Summary page."),
			frappe.PermissionError,
		)


def _get_available_branches() -> list[str]:
	"""Return sorted distinct branch IDs across Cloud Branch Master, Warehouse, User, and Branch Sync Config."""
	branches: set[str] = set()

	if frappe.db.exists("DocType", "Cloud Branch Master"):
		for bid in frappe.get_all("Cloud Branch Master", pluck="branch_id", ignore_permissions=True):
			clean = (bid or "").strip()
			if clean:
				branches.add(clean)

	if frappe.db.has_column("Warehouse", "branch_id"):
		rows = frappe.db.sql(
			"SELECT DISTINCT TRIM(branch_id) FROM `tabWarehouse` WHERE branch_id IS NOT NULL AND TRIM(branch_id) != ''"
		)
		for (bid,) in rows:
			if bid:
				branches.add(bid)

	if frappe.db.has_column("User", "branch_id"):
		rows = frappe.db.sql(
			"SELECT DISTINCT TRIM(branch_id) FROM `tabUser` WHERE branch_id IS NOT NULL AND TRIM(branch_id) != ''"
		)
		for (bid,) in rows:
			if bid:
				branches.add(bid)

	if frappe.db.exists("DocType", "Branch Sync Config"):
		is_cloud = cint(frappe.db.get_single_value("Branch Sync Config", "is_cloud")) == 1
		cfg_branch = (frappe.db.get_single_value("Branch Sync Config", "branch_id") or "").strip()
		if not is_cloud and cfg_branch and cfg_branch.upper() != "CLOUD":
			branches.add(cfg_branch)

	return sorted(branches, key=lambda s: s.lower())


def _get_user_branch_scope() -> dict[str, Any]:
	"""Determine whether the logged-in user is locked to a specific branch via ``User.branch_id``."""
	user_branch = ""
	if frappe.db.has_column("User", "branch_id"):
		user_branch = (frappe.db.get_value("User", frappe.session.user, "branch_id") or "").strip()

	if user_branch:
		return {
			"locked_branch": user_branch,
			"can_select_branch": False,
			"available_branches": [user_branch],
			"default_branch": user_branch,
		}

	available = _get_available_branches()
	default_branch = ""
	if frappe.db.exists("DocType", "Branch Sync Config"):
		is_cloud = cint(frappe.db.get_single_value("Branch Sync Config", "is_cloud")) == 1
		cfg_branch = (frappe.db.get_single_value("Branch Sync Config", "branch_id") or "").strip()
		if not is_cloud and cfg_branch and cfg_branch in available:
			default_branch = cfg_branch

	return {
		"locked_branch": None,
		"can_select_branch": True,
		"available_branches": available,
		"default_branch": default_branch,
	}


def _resolve_and_validate_branch(requested_branch: str | None, scope: dict[str, Any]) -> str | None:
	"""Enforce server-side branch access rules and validate branch filter input."""
	req = (requested_branch or "").strip()
	locked_branch = scope.get("locked_branch")

	if locked_branch:
		if req and req != locked_branch:
			frappe.throw(
				_("You are only permitted to view and export reports for branch {0}.").format(
					frappe.bold(locked_branch)
				),
				frappe.PermissionError,
			)
		return locked_branch

	if not req or req.upper() == "ALL":
		return None

	available = set(scope.get("available_branches") or [])
	if available and req not in available:
		frappe.throw(
			_("Branch {0} is not a valid branch.").format(frappe.bold(req)),
			frappe.ValidationError,
		)
	return req


def _validate_date_range(from_date: str | None, to_date: str | None) -> tuple[str, str]:
	today_str = today()
	start_raw = (from_date or "").strip() or today_str
	end_raw = (to_date or "").strip() or start_raw

	try:
		start_d = getdate(start_raw)
		end_d = getdate(end_raw)
	except Exception:
		frappe.throw(_("Invalid date format. Expected YYYY-MM-DD."), frappe.ValidationError)

	if start_d > end_d:
		frappe.throw(
			_("From Date ({0}) cannot be after To Date ({1}).").format(start_d, end_d),
			frappe.ValidationError,
		)

	span_days = (end_d - start_d).days + 1
	if span_days > MAX_DATE_RANGE_DAYS:
		frappe.throw(
			_("Date range cannot exceed {0} days.").format(MAX_DATE_RANGE_DAYS),
			frappe.ValidationError,
		)

	return start_d.isoformat(), end_d.isoformat()


def _validate_shift_status(shift_status: str | None) -> str:
	clean = (shift_status or "All").strip() or "All"
	if clean not in VALID_SHIFT_STATUSES:
		frappe.throw(
			_("Invalid shift status {0}. Allowed values: {1}.").format(
				frappe.bold(clean), ", ".join(VALID_SHIFT_STATUSES)
			),
			frappe.ValidationError,
		)
	return clean


def _get_branch_sql_expr() -> str:
	has_wh_branch = frappe.db.has_column("Warehouse", "branch_id")
	has_user_branch = frappe.db.has_column("User", "branch_id")

	if has_wh_branch and has_user_branch:
		return "COALESCE(NULLIF(TRIM(w.branch_id), ''), NULLIF(TRIM(u.branch_id), ''), '')"
	if has_wh_branch:
		return "COALESCE(NULLIF(TRIM(w.branch_id), ''), '')"
	if has_user_branch:
		return "COALESCE(NULLIF(TRIM(u.branch_id), ''), '')"
	return "''"


def _get_default_currency(companies: set[str]) -> str:
	for company in sorted(companies):
		if company:
			curr = frappe.get_cached_value("Company", company, "default_currency")
			if curr:
				return curr
	default_company = frappe.defaults.get_global_default("company")
	if default_company:
		curr = frappe.get_cached_value("Company", default_company, "default_currency")
		if curr:
			return curr
	return frappe.defaults.get_global_default("currency") or "AFN"


def _fetch_closed_shifts(
	from_date: str,
	to_date: str,
	branch_id: str | None,
) -> list[dict[str, Any]]:
	branch_expr = _get_branch_sql_expr()
	params: dict[str, Any] = {"from_date": from_date, "to_date": to_date}
	branch_where = ""
	if branch_id:
		branch_where = f" AND {branch_expr} = %(branch_id)s"
		params["branch_id"] = branch_id

	closings = frappe.db.sql(
		f"""
		SELECT
			pce.name AS pos_closing_entry,
			pce.pos_opening_entry,
			pce.user,
			COALESCE(NULLIF(TRIM(u.full_name), ''), pce.user) AS cashier_name,
			pce.pos_profile,
			pce.company,
			pce.period_start_date AS opening_time,
			pce.period_end_date AS closing_time,
			pce.posting_date,
			pce.status AS doc_status,
			pce.grand_total AS closing_grand_total,
			{branch_expr} AS branch_id
		FROM `tabPOS Closing Entry` pce
		LEFT JOIN `tabPOS Profile` pp ON pp.name = pce.pos_profile
		LEFT JOIN `tabWarehouse` w ON w.name = pp.warehouse
		LEFT JOIN `tabUser` u ON u.name = pce.user
		WHERE pce.docstatus = 1
		  AND pce.posting_date BETWEEN %(from_date)s AND %(to_date)s
		  {branch_where}
		ORDER BY pce.posting_date DESC, pce.period_start_date DESC, pce.name DESC
		""",
		params,
		as_dict=True,
	)

	if not closings:
		return []

	closing_names = tuple(c["pos_closing_entry"] for c in closings)
	agg_rows = frappe.db.sql(
		"""
		SELECT
			pir.parent AS pos_closing_entry,
			SUM(
				CASE
					WHEN COALESCE(pi.is_return, pir.is_return, 0) = 0
					 AND COALESCE(pi.grand_total, pir.grand_total, 0) >= 0
					THEN 1 ELSE 0
				END
			) AS sales_invoice_count,
			SUM(
				CASE
					WHEN COALESCE(pi.is_return, pir.is_return, 0) = 1
					  OR COALESCE(pi.grand_total, pir.grand_total, 0) < 0
					THEN 1 ELSE 0
				END
			) AS return_exchange_count,
			SUM(
				CASE
					WHEN COALESCE(pi.is_return, pir.is_return, 0) = 0
					 AND COALESCE(pi.grand_total, pir.grand_total, 0) >= 0
					THEN COALESCE(pi.grand_total, pir.grand_total, 0) ELSE 0
				END
			) AS total_sales,
			SUM(
				CASE
					WHEN COALESCE(pi.is_return, pir.is_return, 0) = 1
					  OR COALESCE(pi.grand_total, pir.grand_total, 0) < 0
					THEN COALESCE(pi.grand_total, pir.grand_total, 0) ELSE 0
				END
			) AS total_return_exchange
		FROM `tabPOS Invoice Reference` pir
		LEFT JOIN `tabPOS Invoice` pi ON pi.name = pir.pos_invoice
		WHERE pir.parent IN %(closing_names)s
		GROUP BY pir.parent
		""",
		{"closing_names": closing_names},
		as_dict=True,
	)
	agg_map = {r["pos_closing_entry"]: r for r in agg_rows}

	result: list[dict[str, Any]] = []
	for c in closings:
		stats = agg_map.get(c["pos_closing_entry"]) or {}
		sales_count = cint(stats.get("sales_invoice_count"))
		return_count = cint(stats.get("return_exchange_count"))
		total_sales = flt(stats.get("total_sales"))
		total_return = flt(stats.get("total_return_exchange"))
		net_total = flt(total_sales + total_return)

		result.append(
			{
				"pos_opening_entry": c["pos_opening_entry"] or "",
				"pos_closing_entry": c["pos_closing_entry"],
				"user": c["user"] or "",
				"cashier_name": c["cashier_name"] or c["user"] or "",
				"pos_profile": c["pos_profile"] or "",
				"company": c["company"] or "",
				"branch_id": (c["branch_id"] or "").strip(),
				"posting_date": str(c["posting_date"]),
				"opening_time": _format_dt(c["opening_time"]),
				"closing_time": _format_dt(c["closing_time"]),
				"shift_status": "Closed",
				"doc_status": c["doc_status"] or "Submitted",
				"sales_invoice_count": sales_count,
				"return_exchange_count": return_count,
				"total_sales": total_sales,
				"total_return_exchange": total_return,
				"net_total": net_total,
				"_sort_ts": _format_dt(c["opening_time"]),
			}
		)

	return result


def _fetch_open_shifts(
	from_date: str,
	to_date: str,
	branch_id: str | None,
) -> list[dict[str, Any]]:
	branch_expr = _get_branch_sql_expr()
	params: dict[str, Any] = {"from_date": from_date, "to_date": to_date}
	branch_where = ""
	if branch_id:
		branch_where = f" AND {branch_expr} = %(branch_id)s"
		params["branch_id"] = branch_id

	openings = frappe.db.sql(
		f"""
		SELECT
			poe.name AS pos_opening_entry,
			poe.user,
			COALESCE(NULLIF(TRIM(u.full_name), ''), poe.user) AS cashier_name,
			poe.pos_profile,
			poe.company,
			poe.period_start_date AS opening_time,
			poe.posting_date,
			poe.status AS doc_status,
			{branch_expr} AS branch_id
		FROM `tabPOS Opening Entry` poe
		LEFT JOIN `tabPOS Profile` pp ON pp.name = poe.pos_profile
		LEFT JOIN `tabWarehouse` w ON w.name = pp.warehouse
		LEFT JOIN `tabUser` u ON u.name = poe.user
		WHERE poe.docstatus = 1
		  AND poe.status = 'Open'
		  AND COALESCE(poe.pos_closing_entry, '') = ''
		  AND poe.posting_date BETWEEN %(from_date)s AND %(to_date)s
		  {branch_where}
		ORDER BY poe.posting_date DESC, poe.period_start_date DESC, poe.name DESC
		""",
		params,
		as_dict=True,
	)

	if not openings:
		return []

	opening_names = tuple(o["pos_opening_entry"] for o in openings)
	stats_map: dict[str, dict[str, Any]] = {
		o["pos_opening_entry"]: {
			"sales_invoice_count": 0,
			"return_exchange_count": 0,
			"total_sales": 0.0,
			"total_return_exchange": 0.0,
		}
		for o in openings
	}

	attributed_invoices: set[str] = set()
	has_opening_col = frappe.db.has_column("POS Invoice", "custom_pos_opening_entry")

	def _accumulate(opening_name: str, is_return: Any, grand_total: Any) -> None:
		bucket = stats_map[opening_name]
		gt = flt(grand_total)
		if cint(is_return) == 1 or gt < 0:
			bucket["return_exchange_count"] += 1
			bucket["total_return_exchange"] += gt
		else:
			bucket["sales_invoice_count"] += 1
			bucket["total_sales"] += gt

	# Pass 1: exact attribution via custom_pos_opening_entry (indexed)
	if has_opening_col:
		direct_invoices = frappe.db.sql(
			"""
			SELECT name, custom_pos_opening_entry, is_return, grand_total
			FROM `tabPOS Invoice`
			WHERE docstatus = 1
			  AND custom_pos_opening_entry IN %(opening_names)s
			""",
			{"opening_names": opening_names},
			as_dict=True,
		)
		for inv in direct_invoices:
			poe_name = inv["custom_pos_opening_entry"]
			if poe_name in stats_map:
				attributed_invoices.add(inv["name"])
				_accumulate(poe_name, inv["is_return"], inv["grand_total"])

	# Pass 2: fallback for invoices without custom_pos_opening_entry (excluding already-closed invoices)
	users = tuple({o["user"] for o in openings if o.get("user")})
	profiles = tuple({o["pos_profile"] for o in openings if o.get("pos_profile")})
	if users and profiles:
		min_start = min(get_datetime(o["opening_time"]) for o in openings if o.get("opening_time"))
		empty_opening_cond = (
			"AND COALESCE(pi.custom_pos_opening_entry, '') = ''" if has_opening_col else ""
		)
		fallback_invoices = frappe.db.sql(
			f"""
			SELECT
				pi.name,
				pi.owner,
				pi.pos_profile,
				pi.is_return,
				pi.grand_total,
				TIMESTAMP(pi.posting_date, pi.posting_time) AS inv_ts
			FROM `tabPOS Invoice` pi
			WHERE pi.docstatus = 1
			  AND pi.owner IN %(users)s
			  AND pi.pos_profile IN %(profiles)s
			  AND TIMESTAMP(pi.posting_date, pi.posting_time) >= %(min_start)s
			  {empty_opening_cond}
			  AND NOT EXISTS (
				  SELECT 1
				  FROM `tabPOS Invoice Reference` pir
				  INNER JOIN `tabPOS Closing Entry` pce
					  ON pce.name = pir.parent AND pce.docstatus = 1
				  WHERE pir.pos_invoice = pi.name
			  )
			""",
			{"users": users, "profiles": profiles, "min_start": min_start},
			as_dict=True,
		)

		# Group open shifts by (user, pos_profile) ordered newest opening first
		openings_by_key: dict[tuple[str, str], list[tuple[datetime, str]]] = {}
		for o in openings:
			if o.get("opening_time"):
				key = (o["user"], o["pos_profile"])
				openings_by_key.setdefault(key, []).append(
					(get_datetime(o["opening_time"]), o["pos_opening_entry"])
				)
		for shift_list in openings_by_key.values():
			shift_list.sort(key=lambda item: item[0], reverse=True)

		for inv in fallback_invoices:
			if inv["name"] in attributed_invoices:
				continue
			inv_ts = get_datetime(inv["inv_ts"])
			candidates = openings_by_key.get((inv["owner"], inv["pos_profile"])) or []
			for start_dt, poe_name in candidates:
				if inv_ts >= start_dt:
					attributed_invoices.add(inv["name"])
					_accumulate(poe_name, inv["is_return"], inv["grand_total"])
					break

	result: list[dict[str, Any]] = []
	for o in openings:
		stats = stats_map[o["pos_opening_entry"]]
		total_sales = flt(stats["total_sales"])
		total_return = flt(stats["total_return_exchange"])
		result.append(
			{
				"pos_opening_entry": o["pos_opening_entry"],
				"pos_closing_entry": None,
				"user": o["user"] or "",
				"cashier_name": o["cashier_name"] or o["user"] or "",
				"pos_profile": o["pos_profile"] or "",
				"company": o["company"] or "",
				"branch_id": (o["branch_id"] or "").strip(),
				"posting_date": str(o["posting_date"]),
				"opening_time": _format_dt(o["opening_time"]),
				"closing_time": None,
				"shift_status": "Open",
				"doc_status": o["doc_status"] or "Open",
				"sales_invoice_count": cint(stats["sales_invoice_count"]),
				"return_exchange_count": cint(stats["return_exchange_count"]),
				"total_sales": total_sales,
				"total_return_exchange": total_return,
				"net_total": flt(total_sales + total_return),
				"_sort_ts": _format_dt(o["opening_time"]),
			}
		)

	return result


def build_closing_summary_data(
	from_date: str | None = None,
	to_date: str | None = None,
	branch_id: str | None = None,
	shift_status: str | None = "All",
) -> dict[str, Any]:
	"""Validate inputs, enforce branch lock, and build structured POS Closing Summary data."""
	scope = _get_user_branch_scope()
	effective_branch = _resolve_and_validate_branch(branch_id, scope)
	from_str, to_str = _validate_date_range(from_date, to_date)
	status_clean = _validate_shift_status(shift_status)

	rows: list[dict[str, Any]] = []
	if status_clean in ("All", "Closed"):
		rows.extend(_fetch_closed_shifts(from_str, to_str, effective_branch))
	if status_clean in ("All", "Open"):
		rows.extend(_fetch_open_shifts(from_str, to_str, effective_branch))

	rows.sort(
		key=lambda r: (
			r.get("posting_date") or "",
			r.get("_sort_ts") or "",
			r.get("pos_opening_entry") or "",
		),
		reverse=True,
	)

	companies: set[str] = set()
	total_sales_invoices = 0
	total_return_exchange_invoices = 0
	total_sales = 0.0
	total_return_exchange = 0.0
	closed_shifts = 0
	open_shifts = 0

	for row in rows:
		row.pop("_sort_ts", None)
		if row.get("company"):
			companies.add(row["company"])
		if row["shift_status"] == "Closed":
			closed_shifts += 1
		else:
			open_shifts += 1
		total_sales_invoices += cint(row["sales_invoice_count"])
		total_return_exchange_invoices += cint(row["return_exchange_count"])
		total_sales += flt(row["total_sales"])
		total_return_exchange += flt(row["total_return_exchange"])

	net_total = flt(total_sales + total_return_exchange)
	currency = _get_default_currency(companies)

	branch_label = effective_branch or "All Branches"
	report_title = (
		f"JAHAN KODAK — {effective_branch.upper()} CLOSING REPORT"
		if effective_branch
		else "JAHAN KODAK — ALL BRANCHES CLOSING REPORT"
	)

	status_labels = {
		"All": "All Shifts",
		"Closed": "Closed Shifts Only",
		"Open": "Open Shifts Only",
	}
	generated_by = frappe.session.user
	generated_by_name = frappe.db.get_value("User", generated_by, "full_name") or generated_by

	return {
		"meta": {
			"report_title": report_title,
			"from_date": from_str,
			"to_date": to_str,
			"branch_id": effective_branch or "",
			"branch_label": branch_label,
			"is_branch_locked": bool(scope["locked_branch"]),
			"shift_status": status_clean,
			"shift_status_label": status_labels[status_clean],
			"currency": currency,
			"generated_at": _format_dt(now_datetime()),
			"generated_by": generated_by,
			"generated_by_name": generated_by_name,
		},
		"summary": {
			"total_shifts": len(rows),
			"closed_shifts": closed_shifts,
			"open_shifts": open_shifts,
			"total_sales_invoices": total_sales_invoices,
			"total_return_exchange_invoices": total_return_exchange_invoices,
			"total_sales": flt(total_sales),
			"total_return_exchange": flt(total_return_exchange),
			"net_total": net_total,
		},
		"rows": rows,
	}


@frappe.whitelist()
def get_filter_context():
	"""Return branch access scope, default filters, and currency for the POS Closing Summary page."""
	_assert_page_access()
	scope = _get_user_branch_scope()
	return {
		"locked_branch": scope["locked_branch"],
		"can_select_branch": scope["can_select_branch"],
		"available_branches": scope["available_branches"],
		"default_branch": scope["default_branch"],
		"today": today(),
		"currency": _get_default_currency(set()),
	}


@frappe.whitelist()
def get_closing_summary(
	from_date: str | None = None,
	to_date: str | None = None,
	branch_id: str | None = None,
	shift_status: str | None = "All",
):
	"""Return daily/period POS Closing & Opening summary rows and totals."""
	_assert_page_access()
	return build_closing_summary_data(
		from_date=from_date,
		to_date=to_date,
		branch_id=branch_id,
		shift_status=shift_status,
	)


@frappe.whitelist()
def export_closing_summary_excel(
	from_date: str | None = None,
	to_date: str | None = None,
	branch_id: str | None = None,
	shift_status: str | None = "All",
):
	"""Generate and stream a styled Excel (.xlsx) report for the selected branch and period."""
	_assert_page_access()
	report_data = build_closing_summary_data(
		from_date=from_date,
		to_date=to_date,
		branch_id=branch_id,
		shift_status=shift_status,
	)
	meta = report_data["meta"]
	xlsx_bytes = build_closing_summary_xlsx(report_data)
	filename = build_export_filename(
		branch_label=meta["branch_id"] or "ALL_BRANCHES",
		from_date=meta["from_date"],
		to_date=meta["to_date"],
	)
	provide_binary_file(filename, "xlsx", xlsx_bytes)
