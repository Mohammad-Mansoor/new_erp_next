from __future__ import annotations

from datetime import date
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, today

from jahan_kodak.api.ceo_dashboard.common import (
	ZERO_EPS,
	build_gl_branch_where,
	build_sparkline_buckets,
	compute_delta,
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

UNSPECIFIED_WH_TYPE_KEY = "__UNSPECIFIED__"
UNSPECIFIED_WH_TYPE_LABEL = "Unspecified"

AGING_BUCKETS: list[tuple[str, str, int, int | None]] = [
	("0_30", "0–30 Days", 0, 30),
	("31_60", "31–60 Days", 31, 60),
	("61_90", "61–90 Days", 61, 90),
	("90_plus", "90+ Days", 91, None),
]


def _get_parent_warehouse_options(company: str) -> list[dict[str, Any]]:
	"""Return real group warehouses from ``tabWarehouse`` ordered by nested-set tree."""
	rows = frappe.db.sql(
		"""
		SELECT name, warehouse_name, parent_warehouse, lft, rgt
		FROM `tabWarehouse`
		WHERE company = %s AND is_group = 1 AND disabled = 0
		ORDER BY lft ASC
		""",
		(company,),
		as_dict=True,
	)
	return [
		{
			"value": r.name,
			"label": r.warehouse_name or r.name,
			"lft": cint(r.lft),
			"rgt": cint(r.rgt),
		}
		for r in rows
	]


def _get_item_group_options() -> list[dict[str, Any]]:
	"""Return real ``tabItem Group`` options ordered by nested-set tree."""
	rows = frappe.db.sql(
		"""
		SELECT name, parent_item_group, is_group, lft, rgt
		FROM `tabItem Group`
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


def _get_pos_profile_warehouse_map(company: str) -> dict[str, list[str]]:
	"""Map ``Warehouse`` name -> list of active ``POS Profile`` names directly linked via schema."""
	if not frappe.db.table_exists("POS Profile"):
		return {}
	rows = frappe.db.sql(
		"""
		SELECT name, warehouse
		FROM `tabPOS Profile`
		WHERE company = %s
			AND COALESCE(disabled, 0) = 0
			AND warehouse IS NOT NULL
			AND TRIM(warehouse) != ''
		ORDER BY name ASC
		""",
		(company,),
		as_dict=True,
	)
	out: dict[str, list[str]] = {}
	for r in rows:
		out.setdefault(r.warehouse, []).append(r.name)
	return out


def _fetch_authorized_leaf_warehouses(
	company: str,
	effective_branches: list[str],
	include_unassigned: bool,
) -> list[dict[str, Any]]:
	"""Fetch all authorized leaf warehouses for Company & Branch scope (1 batched query)."""
	has_wh_branch = frappe.db.has_column("Warehouse", "branch")
	clauses = ["w.company = %(company)s", "w.is_group = 0"]
	params: dict[str, Any] = {"company": company}

	if has_wh_branch:
		b_clauses: list[str] = []
		if effective_branches:
			b_clauses.append("w.branch IN %(branches)s")
			params["branches"] = tuple(effective_branches)
		if include_unassigned:
			b_clauses.append("(w.branch IS NULL OR TRIM(w.branch) = '')")
		if b_clauses:
			clauses.append("(" + " OR ".join(b_clauses) + ")")
		else:
			clauses.append("1 = 0")

	branch_col = "w.branch" if has_wh_branch else "NULL AS branch"
	return frappe.db.sql(
		f"""
		SELECT
			w.name,
			w.warehouse_name,
			w.parent_warehouse,
			COALESCE(pw.warehouse_name, w.parent_warehouse, '') AS parent_label,
			COALESCE(NULLIF(TRIM(w.warehouse_type), ''), '') AS warehouse_type,
			{branch_col},
			w.lft,
			w.rgt,
			w.disabled
		FROM `tabWarehouse` w
		LEFT JOIN `tabWarehouse` pw ON pw.name = w.parent_warehouse
		WHERE {" AND ".join(clauses)}
		ORDER BY w.lft ASC
		""",
		params,
		as_dict=True,
	)


def _fetch_bins_for_warehouses(
	warehouse_names: list[str],
	item_group_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Single batched query returning live ``tabBin`` rows joined to ``tabItem`` and ``tabItem Group``."""
	if not warehouse_names:
		return []

	clauses = ["b.warehouse IN %(warehouses)s"]
	params: dict[str, Any] = {"warehouses": tuple(warehouse_names)}

	if item_group_bounds:
		clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		params["ig_lft"] = item_group_bounds[0]
		params["ig_rgt"] = item_group_bounds[1]

	return frappe.db.sql(
		f"""
		SELECT
			b.item_code,
			b.warehouse,
			b.actual_qty,
			b.reserved_qty,
			b.ordered_qty,
			b.indented_qty,
			b.projected_qty,
			b.valuation_rate,
			b.stock_value,
			COALESCE(b.stock_uom, i.stock_uom, '') AS stock_uom,
			COALESCE(i.item_name, b.item_code) AS item_name,
			COALESCE(i.item_group, 'Uncategorized') AS item_group,
			COALESCE(i.is_stock_item, 1) AS is_stock_item
		FROM `tabBin` b
		INNER JOIN `tabItem` i ON i.name = b.item_code
		LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
		WHERE {" AND ".join(clauses)}
		""",
		params,
		as_dict=True,
	)


def _fetch_sle_last_movement_by_bin(
	company: str,
	warehouse_names: list[str],
	item_group_bounds: tuple[int, int] | None,
) -> dict[tuple[str, str], date]:
	"""Return last non-cancelled ``Stock Ledger Entry.posting_date`` per ``(item_code, warehouse)``."""
	if not warehouse_names:
		return {}

	clauses = [
		"sle.company = %(company)s",
		"sle.is_cancelled = 0",
		"sle.warehouse IN %(warehouses)s",
	]
	params: dict[str, Any] = {"company": company, "warehouses": tuple(warehouse_names)}

	if item_group_bounds:
		clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		params["ig_lft"] = item_group_bounds[0]
		params["ig_rgt"] = item_group_bounds[1]

	rows = frappe.db.sql(
		f"""
		SELECT
			sle.item_code,
			sle.warehouse,
			MAX(sle.posting_date) AS last_posting_date
		FROM `tabStock Ledger Entry` sle
		INNER JOIN `tabItem` i ON i.name = sle.item_code
		LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
		WHERE {" AND ".join(clauses)}
		GROUP BY sle.item_code, sle.warehouse
		""",
		params,
		as_dict=True,
	)
	return {
		(r.item_code, r.warehouse): getdate(r.last_posting_date)
		for r in rows
		if r.last_posting_date
	}


def _fetch_sle_daily_value_changes(
	company: str,
	warehouse_names: list[str],
	start_dt: date,
	item_group_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Return daily ``SUM(stock_value_difference)`` from ``start_dt`` onward for sparkline reconstruction."""
	if not warehouse_names:
		return []

	clauses = [
		"sle.company = %(company)s",
		"sle.is_cancelled = 0",
		"sle.posting_date >= %(start_dt)s",
		"sle.warehouse IN %(warehouses)s",
	]
	params: dict[str, Any] = {
		"company": company,
		"start_dt": str(start_dt),
		"warehouses": tuple(warehouse_names),
	}

	if item_group_bounds:
		clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		params["ig_lft"] = item_group_bounds[0]
		params["ig_rgt"] = item_group_bounds[1]

	return frappe.db.sql(
		f"""
		SELECT
			sle.posting_date,
			SUM(sle.stock_value_difference) AS value_delta
		FROM `tabStock Ledger Entry` sle
		INNER JOIN `tabItem` i ON i.name = sle.item_code
		LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
		WHERE {" AND ".join(clauses)}
		GROUP BY sle.posting_date
		ORDER BY sle.posting_date ASC
		""",
		params,
		as_dict=True,
	)


def _fetch_item_sales_velocity(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	filtered_warehouses: list[str],
	constrain_by_warehouse: bool,
	item_group_bounds: tuple[int, int] | None,
) -> dict[str, dict[str, Any]]:
	"""Non-double-counted net qty sold & net sales revenue per stock item over ``[start_dt, end_dt]``.

	Counts submitted non-opening ``Sales Invoice Item`` (which already includes consolidated
	POS invoices 1:1) UNION ALL still-unconsolidated submitted ``POS Invoice Item`` rows.
	"""
	if constrain_by_warehouse and not filtered_warehouses:
		return {}

	has_si_branch = frappe.db.has_column("Sales Invoice", "branch")
	has_pi_branch = frappe.db.has_column("POS Invoice", "branch")

	si_branch_where, si_branch_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="si")
		if has_si_branch
		else ("1 = 1", {})
	)
	pi_branch_where, pi_branch_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pi")
		if has_pi_branch
		else ("1 = 1", {})
	)

	si_clauses = [
		"si.company = %(company)s",
		"si.docstatus = 1",
		"COALESCE(si.is_opening, 'No') != 'Yes'",
		"si.posting_date BETWEEN %(start_dt)s AND %(end_dt)s",
		"COALESCE(i.is_stock_item, 1) = 1",
		si_branch_where,
	]
	pi_clauses = [
		"pi.company = %(company)s",
		"pi.docstatus = 1",
		"(pi.consolidated_invoice IS NULL OR TRIM(pi.consolidated_invoice) = '')",
		"pi.posting_date BETWEEN %(start_dt)s AND %(end_dt)s",
		"COALESCE(i.is_stock_item, 1) = 1",
		pi_branch_where,
	]
	params: dict[str, Any] = {
		**si_branch_params,
		**pi_branch_params,
		"company": company,
		"start_dt": str(start_dt),
		"end_dt": str(end_dt),
	}

	if constrain_by_warehouse:
		si_clauses.append("sii.warehouse IN %(warehouses)s")
		pi_clauses.append("pii.warehouse IN %(warehouses)s")
		params["warehouses"] = tuple(filtered_warehouses)

	if item_group_bounds:
		si_clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		pi_clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		params["ig_lft"] = item_group_bounds[0]
		params["ig_rgt"] = item_group_bounds[1]

	rows = frappe.db.sql(
		f"""
		SELECT
			item_code,
			MAX(item_name) AS item_name,
			MAX(item_group) AS item_group,
			MAX(stock_uom) AS stock_uom,
			SUM(qty_sold) AS qty_sold,
			SUM(net_sales) AS net_sales,
			SUM(invoice_lines) AS invoice_lines
		FROM (
			SELECT
				sii.item_code,
				COALESCE(i.item_name, sii.item_code) AS item_name,
				COALESCE(i.item_group, 'Uncategorized') AS item_group,
				COALESCE(i.stock_uom, sii.stock_uom, '') AS stock_uom,
				SUM(sii.stock_qty) AS qty_sold,
				SUM(sii.base_net_amount) AS net_sales,
				COUNT(*) AS invoice_lines
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			INNER JOIN `tabItem` i ON i.name = sii.item_code
			LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
			WHERE {" AND ".join(si_clauses)}
			GROUP BY sii.item_code

			UNION ALL

			SELECT
				pii.item_code,
				COALESCE(i.item_name, pii.item_code) AS item_name,
				COALESCE(i.item_group, 'Uncategorized') AS item_group,
				COALESCE(i.stock_uom, pii.stock_uom, '') AS stock_uom,
				SUM(pii.stock_qty) AS qty_sold,
				SUM(pii.base_net_amount) AS net_sales,
				COUNT(*) AS invoice_lines
			FROM `tabPOS Invoice Item` pii
			INNER JOIN `tabPOS Invoice` pi ON pi.name = pii.parent
			INNER JOIN `tabItem` i ON i.name = pii.item_code
			LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
			WHERE {" AND ".join(pi_clauses)}
			GROUP BY pii.item_code
		) combined
		GROUP BY item_code
		""",
		params,
		as_dict=True,
	)

	return {
		r.item_code: {
			"item_code": r.item_code,
			"item_name": r.item_name,
			"item_group": r.item_group,
			"stock_uom": r.stock_uom,
			"qty_sold": flt(r.qty_sold, 2),
			"net_sales": flt(r.net_sales, 2),
			"invoice_lines": cint(r.invoice_lines),
		}
		for r in rows
	}


def _fetch_below_reorder_rows(
	warehouse_names: list[str],
	item_group_bounds: tuple[int, int] | None,
) -> tuple[list[dict[str, Any]], int]:
	"""Return bins strictly below configured ``tabItem Reorder.warehouse_reorder_level``."""
	if not warehouse_names or not frappe.db.table_exists("Item Reorder"):
		return [], 0

	clauses = [
		"ir.warehouse IN %(warehouses)s",
		"COALESCE(ir.warehouse_reorder_level, 0) > 0",
		"COALESCE(i.disabled, 0) = 0",
		"COALESCE(i.is_stock_item, 1) = 1",
	]
	params: dict[str, Any] = {"warehouses": tuple(warehouse_names)}

	if item_group_bounds:
		clauses.append("ig.lft >= %(ig_lft)s AND ig.rgt <= %(ig_rgt)s")
		params["ig_lft"] = item_group_bounds[0]
		params["ig_rgt"] = item_group_bounds[1]

	rows = frappe.db.sql(
		f"""
		SELECT
			ir.parent AS item_code,
			COALESCE(i.item_name, ir.parent) AS item_name,
			COALESCE(i.item_group, 'Uncategorized') AS item_group,
			COALESCE(i.stock_uom, '') AS stock_uom,
			ir.warehouse,
			ir.warehouse_reorder_level,
			ir.warehouse_reorder_qty,
			COALESCE(ir.material_request_type, 'Purchase') AS material_request_type,
			COALESCE(b.actual_qty, 0) AS actual_qty,
			COALESCE(b.reserved_qty, 0) AS reserved_qty,
			COALESCE(b.projected_qty, 0) AS projected_qty,
			COALESCE(b.stock_value, 0) AS stock_value
		FROM `tabItem Reorder` ir
		INNER JOIN `tabItem` i ON i.name = ir.parent
		LEFT JOIN `tabItem Group` ig ON ig.name = i.item_group
		LEFT JOIN `tabBin` b ON b.item_code = ir.parent AND b.warehouse = ir.warehouse
		WHERE {" AND ".join(clauses)}
		""",
		params,
		as_dict=True,
	)

	configured_count = len(rows)
	below = [
		r for r in rows if flt(r.projected_qty) < flt(r.warehouse_reorder_level) - ZERO_EPS
	]
	return below, configured_count


def _classify_aging_bucket(age_days: int) -> str:
	for key, _label, lo, hi in AGING_BUCKETS:
		if hi is None:
			if age_days >= lo:
				return key
		elif lo <= age_days <= hi:
			return key
	return "0_30"


@frappe.whitelist()
def get_inventory_and_warehouses(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	branches: list[str] | str | None = None,
	parent_warehouse: str | None = None,
	warehouse_type: str | None = None,
	item_group: str | None = None,
	pos_scope: str | None = None,
) -> dict[str, Any]:
	"""Dashboard 3 — Inventory & Warehouses Intelligence (Total & Warehouse-Wise).

	100% schema-backed via ``tabBin``, ``tabWarehouse`` (nested-set ``lft..rgt``,
	``warehouse_type``, ``branch``), ``tabPOS Profile.warehouse``, ``tabItem`` /
	``tabItem Group``, ``tabStock Ledger Entry``, ``tabItem Reorder``, and
	non-double-counted ``Sales Invoice`` + unconsolidated ``POS Invoice`` items.
	"""
	assert_tab_access("inventory_warehouses")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	as_of_dt = getdate(today())
	period_days = max((end_dt - start_dt).days + 1, 1)

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)

	# 1. Load filter option catalogs & authorized leaf warehouses
	parent_wh_options = _get_parent_warehouse_options(resolved_company)
	item_group_options = _get_item_group_options()
	pos_map = _get_pos_profile_warehouse_map(resolved_company)
	all_auth_warehouses = _fetch_authorized_leaf_warehouses(
		resolved_company, effective_branches, include_unassigned
	)

	# Distinct real Warehouse Types present across authorized leaf warehouses
	has_unspecified_type = any(not (w.warehouse_type or "").strip() for w in all_auth_warehouses)
	distinct_types = sorted(
		{(w.warehouse_type or "").strip() for w in all_auth_warehouses if (w.warehouse_type or "").strip()}
	)
	warehouse_type_options = [{"value": t, "label": t} for t in distinct_types]
	if has_unspecified_type:
		warehouse_type_options.append(
			{"value": UNSPECIFIED_WH_TYPE_KEY, "label": UNSPECIFIED_WH_TYPE_LABEL}
		)

	# Resolve sub-filters strictly against real DB records
	selected_parent_wh = (parent_warehouse or "").strip()
	parent_wh_bounds: tuple[int, int] | None = None
	if selected_parent_wh:
		matched_pw = next((p for p in parent_wh_options if p["value"] == selected_parent_wh), None)
		if matched_pw:
			parent_wh_bounds = (matched_pw["lft"], matched_pw["rgt"])
		else:
			selected_parent_wh = ""

	selected_wh_type = (warehouse_type or "").strip()
	valid_wh_types = {o["value"] for o in warehouse_type_options}
	if selected_wh_type and selected_wh_type not in valid_wh_types:
		selected_wh_type = ""

	selected_item_group = (item_group or "").strip()
	item_group_bounds: tuple[int, int] | None = None
	if selected_item_group:
		matched_ig = next((g for g in item_group_options if g["value"] == selected_item_group), None)
		if matched_ig:
			item_group_bounds = (matched_ig["lft"], matched_ig["rgt"])
		else:
			selected_item_group = ""

	selected_pos_scope = (pos_scope or "all").strip().lower()
	if selected_pos_scope not in ("all", "pos_linked", "non_pos"):
		selected_pos_scope = "all"

	# Filter leaf warehouses by parent warehouse tree, warehouse type, and POS Profile schema link
	filtered_warehouses: list[dict[str, Any]] = []
	for w in all_auth_warehouses:
		if parent_wh_bounds:
			if not (parent_wh_bounds[0] <= cint(w.lft) and cint(w.rgt) <= parent_wh_bounds[1]):
				continue
		w_type = (w.warehouse_type or "").strip()
		if selected_wh_type == UNSPECIFIED_WH_TYPE_KEY:
			if w_type:
				continue
		elif selected_wh_type:
			if w_type != selected_wh_type:
				continue
		is_pos = w.name in pos_map
		if selected_pos_scope == "pos_linked" and not is_pos:
			continue
		if selected_pos_scope == "non_pos" and is_pos:
			continue
		filtered_warehouses.append(w)

	wh_by_name = {w.name: w for w in filtered_warehouses}
	filtered_wh_names = list(wh_by_name.keys())
	constrain_sales_by_wh = bool(
		selected_parent_wh or selected_wh_type or selected_pos_scope != "all"
	)

	# 2. Batched data fetches (zero N+1)
	bin_rows = _fetch_bins_for_warehouses(filtered_wh_names, item_group_bounds)
	sle_last_map = _fetch_sle_last_movement_by_bin(
		resolved_company, filtered_wh_names, item_group_bounds
	)
	sle_daily_val = _fetch_sle_daily_value_changes(
		resolved_company, filtered_wh_names, start_dt, item_group_bounds
	)
	sales_by_item = _fetch_item_sales_velocity(
		resolved_company,
		start_dt,
		end_dt,
		effective_branches,
		include_unassigned,
		filtered_wh_names,
		constrain_sales_by_wh,
		item_group_bounds,
	)
	below_reorder_rows, reorder_rules_count = _fetch_below_reorder_rows(
		filtered_wh_names, item_group_bounds
	)

	# 3. Single pass aggregation over live Bins
	total_value = 0.0
	total_actual_qty = 0.0
	total_reserved_qty = 0.0
	total_available_qty = 0.0
	total_ordered_qty = 0.0
	total_indented_qty = 0.0
	stocked_skus: set[str] = set()
	active_wh_set: set[str] = set()

	wh_agg: dict[str, dict[str, Any]] = {}
	for w in filtered_warehouses:
		br_raw = (w.branch or "").strip() if hasattr(w, "branch") else ""
		wh_agg[w.name] = {
			"warehouse": w.name,
			"warehouse_label": w.warehouse_name or w.name,
			"parent_warehouse": w.parent_warehouse or "",
			"parent_label": w.parent_label or "Root",
			"warehouse_type": (w.warehouse_type or "").strip(),
			"warehouse_type_label": (w.warehouse_type or "").strip() or UNSPECIFIED_WH_TYPE_LABEL,
			"branch_key": br_raw or UNASSIGNED_BRANCH_KEY,
			"branch_label": br_raw or UNASSIGNED_BRANCH_LABEL,
			"pos_profiles": pos_map.get(w.name, []),
			"is_pos_linked": w.name in pos_map,
			"skus": set(),
			"actual_qty": 0.0,
			"reserved_qty": 0.0,
			"available_qty": 0.0,
			"ordered_qty": 0.0,
			"stock_value": 0.0,
			"negative_bins": 0,
		}

	item_agg: dict[str, dict[str, Any]] = {}
	by_item_group: dict[str, dict[str, float]] = {}
	by_parent_wh: dict[str, dict[str, float]] = {}
	by_wh_type: dict[str, dict[str, float]] = {}
	aging_totals: dict[str, dict[str, Any]] = {
		k: {"key": k, "label": lbl, "stock_value": 0.0, "actual_qty": 0.0, "skus": set()}
		for k, lbl, _lo, _hi in AGING_BUCKETS
	}

	negative_exceptions: list[dict[str, Any]] = []

	for b in bin_rows:
		w_entry = wh_agg.get(b.warehouse)
		if not w_entry:
			continue

		actual = flt(b.actual_qty)
		reserved = flt(b.reserved_qty)
		avail = actual - reserved
		ordered = flt(b.ordered_qty)
		indented = flt(b.indented_qty)
		val = flt(b.stock_value)

		total_value += val
		total_actual_qty += actual
		total_reserved_qty += reserved
		total_available_qty += avail
		total_ordered_qty += ordered
		total_indented_qty += indented

		if actual > ZERO_EPS:
			stocked_skus.add(b.item_code)
			w_entry["skus"].add(b.item_code)
		if abs(actual) > ZERO_EPS or abs(val) > ZERO_EPS or ordered > ZERO_EPS:
			active_wh_set.add(b.warehouse)

		w_entry["actual_qty"] += actual
		w_entry["reserved_qty"] += reserved
		w_entry["available_qty"] += avail
		w_entry["ordered_qty"] += ordered
		w_entry["stock_value"] += val

		if actual < -ZERO_EPS:
			w_entry["negative_bins"] += 1
			negative_exceptions.append(
				{
					"exception_type": "negative_stock",
					"exception_label": "Negative Stock",
					"severity": "critical",
					"item_code": b.item_code,
					"item_name": b.item_name,
					"item_group": b.item_group,
					"stock_uom": b.stock_uom,
					"warehouse": b.warehouse,
					"warehouse_label": w_entry["warehouse_label"],
					"branch_label": w_entry["branch_label"],
					"actual_qty": flt(actual, 2),
					"available_qty": flt(avail, 2),
					"reorder_level": None,
					"reorder_qty": None,
					"stock_value": flt(val, 2),
				}
			)

		# Aging (for stocked positive bins using exact last SLE posting_date)
		last_dt = sle_last_map.get((b.item_code, b.warehouse))
		age_days = max((as_of_dt - last_dt).days, 0) if last_dt else 0
		if actual > ZERO_EPS:
			ab = aging_totals[_classify_aging_bucket(age_days)]
			ab["stock_value"] += val
			ab["actual_qty"] += actual
			ab["skus"].add(b.item_code)

		# Per-Item rollups (across filtered warehouses)
		it = item_agg.setdefault(
			b.item_code,
			{
				"item_code": b.item_code,
				"item_name": b.item_name,
				"item_group": b.item_group,
				"stock_uom": b.stock_uom,
				"is_stock_item": cint(b.is_stock_item),
				"actual_qty": 0.0,
				"reserved_qty": 0.0,
				"available_qty": 0.0,
				"ordered_qty": 0.0,
				"stock_value": 0.0,
				"warehouse_count": 0,
				"last_movement_date": None,
			},
		)
		it["actual_qty"] += actual
		it["reserved_qty"] += reserved
		it["available_qty"] += avail
		it["ordered_qty"] += ordered
		it["stock_value"] += val
		if actual > ZERO_EPS:
			it["warehouse_count"] += 1
		if last_dt and (it["last_movement_date"] is None or last_dt > it["last_movement_date"]):
			it["last_movement_date"] = last_dt

		# Breakdown rollups (only positive/non-zero stock contributions for clean charts)
		if val > ZERO_EPS or actual > ZERO_EPS:
			ig_rec = by_item_group.setdefault(b.item_group, {"stock_value": 0.0, "actual_qty": 0.0})
			ig_rec["stock_value"] += max(val, 0.0)
			ig_rec["actual_qty"] += max(actual, 0.0)

			pw_lbl = w_entry["parent_label"]
			pw_rec = by_parent_wh.setdefault(pw_lbl, {"stock_value": 0.0, "actual_qty": 0.0})
			pw_rec["stock_value"] += max(val, 0.0)
			pw_rec["actual_qty"] += max(actual, 0.0)

			wt_lbl = w_entry["warehouse_type_label"]
			wt_rec = by_wh_type.setdefault(wt_lbl, {"stock_value": 0.0, "actual_qty": 0.0})
			wt_rec["stock_value"] += max(val, 0.0)
			wt_rec["actual_qty"] += max(actual, 0.0)

	# 4. Reconstruct Valuation Sparkline & Period Delta strictly from SLE value deltas
	post_end_delta = sum(
		flt(r.value_delta) for r in sle_daily_val if getdate(r.posting_date) > end_dt
	)
	in_period_delta = sum(
		flt(r.value_delta)
		for r in sle_daily_val
		if start_dt <= getdate(r.posting_date) <= end_dt
	)
	val_at_end_dt = flt(total_value - post_end_delta, 2)
	val_before_start = flt(val_at_end_dt - in_period_delta, 2)
	val_delta = compute_delta(val_at_end_dt, val_before_start)

	buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	running_val = val_before_start
	val_sparkline: list[float] = []
	for bs, be in buckets:
		b_delta = sum(
			flt(r.value_delta) for r in sle_daily_val if bs <= getdate(r.posting_date) <= be
		)
		running_val += b_delta
		val_sparkline.append(flt(running_val, 2))

	# 5. Assemble KPI strip (4 Executive Cards)
	aged_90 = aging_totals["90_plus"]
	aged_90_val = flt(aged_90["stock_value"], 2)
	aged_90_share = flt((aged_90_val / total_value) * 100.0, 1) if total_value > ZERO_EPS else 0.0
	avail_ratio = (
		flt((total_available_qty / total_actual_qty) * 100.0, 1)
		if total_actual_qty > ZERO_EPS
		else 0.0
	)

	reorder_exceptions: list[dict[str, Any]] = []
	for r in below_reorder_rows:
		w_entry = wh_agg.get(r.warehouse)
		reorder_exceptions.append(
			{
				"exception_type": "below_reorder",
				"exception_label": "Below Reorder",
				"severity": "attention",
				"item_code": r.item_code,
				"item_name": r.item_name,
				"item_group": r.item_group,
				"stock_uom": r.stock_uom,
				"warehouse": r.warehouse,
				"warehouse_label": w_entry["warehouse_label"] if w_entry else r.warehouse,
				"branch_label": w_entry["branch_label"] if w_entry else UNASSIGNED_BRANCH_LABEL,
				"actual_qty": flt(r.actual_qty, 2),
				"available_qty": flt(flt(r.actual_qty) - flt(r.reserved_qty), 2),
				"projected_qty": flt(r.projected_qty, 2),
				"reorder_level": flt(r.warehouse_reorder_level, 2),
				"reorder_qty": flt(r.warehouse_reorder_qty, 2),
				"stock_value": flt(r.stock_value, 2),
			}
		)

	all_exceptions = sorted(
		negative_exceptions + reorder_exceptions,
		key=lambda x: (0 if x["severity"] == "critical" else 1, x["actual_qty"], x["item_code"]),
	)

	kpis = {
		"total_valuation": {
			**val_delta,
			"current": flt(total_value, 2),
			"as_of_period_end": val_at_end_dt,
			"stocked_skus": len(stocked_skus),
			"active_warehouses": len(active_wh_set),
			"total_warehouses": len(filtered_warehouses),
			"sparkline": val_sparkline,
		},
		"available_stock": {
			"available_qty": flt(total_available_qty, 2),
			"actual_qty": flt(total_actual_qty, 2),
			"reserved_qty": flt(total_reserved_qty, 2),
			"ordered_qty": flt(total_ordered_qty, 2),
			"indented_qty": flt(total_indented_qty, 2),
			"available_ratio_pct": avail_ratio,
		},
		"aged_stock_90d": {
			"stock_value": aged_90_val,
			"share_pct": aged_90_share,
			"actual_qty": flt(aged_90["actual_qty"], 2),
			"sku_count": len(aged_90["skus"]),
		},
		"stock_health": {
			"total_exceptions": len(all_exceptions),
			"negative_stock_bins": len(negative_exceptions),
			"below_reorder_bins": len(reorder_exceptions),
			"reorder_rules_count": reorder_rules_count,
		},
	}

	# 6. Warehouse Matrix (ranked top-to-bottom by Stock Value, then Available Qty)
	warehouse_matrix: list[dict[str, Any]] = []
	for w_data in wh_agg.values():
		val_share = (
			flt((w_data["stock_value"] / total_value) * 100.0, 1)
			if total_value > ZERO_EPS and w_data["stock_value"] > 0
			else 0.0
		)
		qty_share = (
			flt((w_data["available_qty"] / total_available_qty) * 100.0, 1)
			if total_available_qty > ZERO_EPS and w_data["available_qty"] > 0
			else 0.0
		)
		warehouse_matrix.append(
			{
				"warehouse": w_data["warehouse"],
				"warehouse_label": w_data["warehouse_label"],
				"parent_warehouse": w_data["parent_warehouse"],
				"parent_label": w_data["parent_label"],
				"warehouse_type": w_data["warehouse_type"],
				"warehouse_type_label": w_data["warehouse_type_label"],
				"branch_key": w_data["branch_key"],
				"branch_label": w_data["branch_label"],
				"pos_profiles": w_data["pos_profiles"],
				"is_pos_linked": w_data["is_pos_linked"],
				"stocked_skus": len(w_data["skus"]),
				"actual_qty": flt(w_data["actual_qty"], 2),
				"reserved_qty": flt(w_data["reserved_qty"], 2),
				"available_qty": flt(w_data["available_qty"], 2),
				"ordered_qty": flt(w_data["ordered_qty"], 2),
				"stock_value": flt(w_data["stock_value"], 2),
				"value_share_pct": val_share,
				"qty_share_pct": qty_share,
				"negative_bins": w_data["negative_bins"],
			}
		)

	warehouse_matrix.sort(
		key=lambda r: (r["stock_value"], r["available_qty"], r["stocked_skus"]), reverse=True
	)
	for idx, row in enumerate(warehouse_matrix, start=1):
		row["rank"] = idx

	# 7. Breakdown Series (Item Group, Aging, Parent Warehouse, Warehouse Type)
	def _top_breakdown(raw_map: dict[str, dict[str, float]], limit: int = 7) -> list[dict[str, Any]]:
		sorted_entries = sorted(
			raw_map.items(),
			key=lambda kv: (kv[1]["stock_value"], kv[1]["actual_qty"]),
			reverse=True,
		)
		out: list[dict[str, Any]] = []
		other_val = 0.0
		other_qty = 0.0
		for i, (label, vals) in enumerate(sorted_entries):
			if i < limit:
				out.append(
					{
						"label": label,
						"stock_value": flt(vals["stock_value"], 2),
						"actual_qty": flt(vals["actual_qty"], 2),
					}
				)
			else:
				other_val += vals["stock_value"]
				other_qty += vals["actual_qty"]
		if other_val > ZERO_EPS or other_qty > ZERO_EPS:
			out.append(
				{
					"label": "Other",
					"stock_value": flt(other_val, 2),
					"actual_qty": flt(other_qty, 2),
				}
			)
		return out

	aging_breakdown = [
		{
			"key": k,
			"label": aging_totals[k]["label"],
			"stock_value": flt(aging_totals[k]["stock_value"], 2),
			"actual_qty": flt(aging_totals[k]["actual_qty"], 2),
			"sku_count": len(aging_totals[k]["skus"]),
		}
		for k, _lbl, _lo, _hi in AGING_BUCKETS
	]

	breakdowns = {
		"item_group": _top_breakdown(by_item_group),
		"aging": aging_breakdown,
		"parent_warehouse": _top_breakdown(by_parent_wh),
		"warehouse_type": _top_breakdown(by_wh_type),
	}

	# 8. Fast-Moving (Top Selling) & Slow-Moving / Idle Stock Lists
	fast_movers: list[dict[str, Any]] = []
	for code, s in sales_by_item.items():
		qty_sold = flt(s["qty_sold"], 2)
		net_sales = flt(s["net_sales"], 2)
		if qty_sold <= ZERO_EPS and net_sales <= ZERO_EPS:
			continue
		stock_rec = item_agg.get(code)
		avail_qty = flt(stock_rec["available_qty"], 2) if stock_rec else 0.0
		stock_val = flt(stock_rec["stock_value"], 2) if stock_rec else 0.0
		avg_daily = qty_sold / period_days if qty_sold > ZERO_EPS else 0.0
		days_of_cover = (
			flt(max(avail_qty, 0.0) / avg_daily, 1) if avg_daily > ZERO_EPS else None
		)
		fast_movers.append(
			{
				"item_code": code,
				"item_name": s["item_name"],
				"item_group": s["item_group"],
				"stock_uom": s["stock_uom"],
				"qty_sold": qty_sold,
				"net_sales": net_sales,
				"available_qty": avail_qty,
				"stock_value": stock_val,
				"days_of_cover": days_of_cover,
			}
		)
	fast_movers.sort(key=lambda r: (r["net_sales"], r["qty_sold"]), reverse=True)
	fast_movers = fast_movers[:15]

	# Slow-Moving / Idle Stock: stocked items with lowest sales velocity relative to tied-up stock value
	slow_movers: list[dict[str, Any]] = []
	for code, it in item_agg.items():
		if not it["is_stock_item"] or it["actual_qty"] <= ZERO_EPS:
			continue
		s = sales_by_item.get(code)
		sold_qty = flt(s["qty_sold"], 2) if s else 0.0
		last_dt = it["last_movement_date"]
		days_idle = max((as_of_dt - last_dt).days, 0) if last_dt else 0
		# Turnover ratio in period: sold_qty / actual_qty (lower = slower moving)
		turnover = sold_qty / it["actual_qty"] if it["actual_qty"] > ZERO_EPS else 0.0
		# Flag items with zero sales in period OR slow turnover (< 25% of on-hand sold in period)
		if sold_qty <= ZERO_EPS or turnover < 0.25:
			slow_movers.append(
				{
					"item_code": code,
					"item_name": it["item_name"],
					"item_group": it["item_group"],
					"stock_uom": it["stock_uom"],
					"available_qty": flt(it["available_qty"], 2),
					"actual_qty": flt(it["actual_qty"], 2),
					"stock_value": flt(it["stock_value"], 2),
					"qty_sold": sold_qty,
					"days_idle": days_idle,
					"warehouse_count": it["warehouse_count"],
				}
			)
	slow_movers.sort(
		key=lambda r: (0 if r["qty_sold"] <= ZERO_EPS else 1, -r["stock_value"], -r["days_idle"])
	)
	slow_movers = slow_movers[:15]

	return {
		"meta": {
			"company": resolved_company,
			"currency": currency,
			"from_date": str(start_dt),
			"to_date": str(end_dt),
			"as_of_date": str(as_of_dt),
			"period_days": period_days,
			"parent_warehouse": selected_parent_wh,
			"warehouse_type": selected_wh_type,
			"item_group": selected_item_group,
			"pos_scope": selected_pos_scope,
			"reorder_rules_count": reorder_rules_count,
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		},
		"filters": {
			"parent_warehouses": parent_wh_options,
			"warehouse_types": warehouse_type_options,
			"item_groups": item_group_options,
		},
		"kpis": kpis,
		"warehouse_matrix": warehouse_matrix,
		"breakdowns": breakdowns,
		"fast_movers": fast_movers,
		"slow_movers": slow_movers,
		"exceptions": all_exceptions[:100],
	}
