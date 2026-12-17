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
from jahan_kodak.api.ceo_dashboard.permissions import assert_tab_access, is_ceo_admin
from jahan_kodak.branch_accounting.permissions import (
	get_user_branch_scope,
	resolve_authorized_branches,
)
from jahan_kodak.branch_accounting.setup import (
	UNASSIGNED_BRANCH_KEY,
	UNASSIGNED_BRANCH_LABEL,
	get_default_company,
)


def _get_supplier_group_options() -> list[dict[str, Any]]:
	if not frappe.db.table_exists("Supplier Group"):
		return []
	rows = frappe.db.sql(
		"""
		SELECT name, is_group, lft, rgt
		FROM `tabSupplier Group`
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


def _get_department_options(company: str) -> list[dict[str, Any]]:
	if not frappe.db.table_exists("Department"):
		return []
	rows = frappe.db.sql(
		"""
		SELECT name, department_name, is_group, lft, rgt
		FROM `tabDepartment`
		WHERE company = %s OR company IS NULL OR TRIM(company) = ''
		ORDER BY lft ASC
		""",
		(company,),
		as_dict=True,
	)
	return [
		{
			"value": r.name,
			"label": r.department_name or r.name,
			"is_group": cint(r.is_group),
			"lft": cint(r.lft),
			"rgt": cint(r.rgt),
		}
		for r in rows
	]


def _fetch_purchase_spend(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	sg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Batched submitted non-opening ``Purchase Invoice`` net spend by date, supplier, and branch."""
	has_branch = frappe.db.has_column("Purchase Invoice", "branch")
	b_where, b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="pi")
		if has_branch
		else ("1 = 1", {})
	)
	branch_expr = (
		"COALESCE(NULLIF(TRIM(pi.branch), ''), %(unassigned_key)s)"
		if has_branch
		else "%(unassigned_key)s"
	)

	clauses = [
		"pi.company = %(company)s",
		"pi.docstatus = 1",
		"COALESCE(pi.is_opening, 'No') != 'Yes'",
		"pi.posting_date BETWEEN %(start_dt)s AND %(end_dt)s",
		b_where,
	]
	params: dict[str, Any] = {
		**b_params,
		"company": company,
		"start_dt": str(start_dt),
		"end_dt": str(end_dt),
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
	}

	sg_join = ""
	if sg_bounds:
		sg_join = (
			"LEFT JOIN `tabSupplier` s ON s.name = pi.supplier "
			"LEFT JOIN `tabSupplier Group` sg ON sg.name = s.supplier_group"
		)
		clauses.append("sg.lft >= %(sg_lft)s AND sg.rgt <= %(sg_rgt)s")
		params["sg_lft"] = sg_bounds[0]
		params["sg_rgt"] = sg_bounds[1]

	return frappe.db.sql(
		f"""
		SELECT
			pi.posting_date,
			pi.supplier,
			COALESCE(MAX(pi.supplier_name), pi.supplier) AS supplier_name,
			{branch_expr} AS branch_key,
			SUM(pi.base_net_total) AS net_spend,
			SUM(CASE WHEN COALESCE(pi.is_return, 0) = 0 THEN 1 ELSE 0 END) AS bill_count,
			SUM(CASE WHEN COALESCE(pi.is_return, 0) = 1 THEN 1 ELSE 0 END) AS return_count
		FROM `tabPurchase Invoice` pi
		{sg_join}
		WHERE {" AND ".join(clauses)}
		GROUP BY pi.posting_date, pi.supplier, branch_key
		ORDER BY pi.posting_date ASC
		""",
		params,
		as_dict=True,
	)


def _fetch_po_commitments_in_period(
	company: str,
	start_dt: date,
	end_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	sg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Submitted ``Purchase Order`` commitments raised in ``[start_dt, end_dt]`` by date."""
	has_branch = frappe.db.has_column("Purchase Order", "branch")
	b_where, b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="po")
		if has_branch
		else ("1 = 1", {})
	)
	clauses = [
		"po.company = %(company)s",
		"po.docstatus = 1",
		"po.transaction_date BETWEEN %(start_dt)s AND %(end_dt)s",
		b_where,
	]
	params: dict[str, Any] = {
		**b_params,
		"company": company,
		"start_dt": str(start_dt),
		"end_dt": str(end_dt),
	}
	sg_join = ""
	if sg_bounds:
		sg_join = (
			"LEFT JOIN `tabSupplier` s ON s.name = po.supplier "
			"LEFT JOIN `tabSupplier Group` sg ON sg.name = s.supplier_group"
		)
		clauses.append("sg.lft >= %(sg_lft)s AND sg.rgt <= %(sg_rgt)s")
		params["sg_lft"] = sg_bounds[0]
		params["sg_rgt"] = sg_bounds[1]

	return frappe.db.sql(
		f"""
		SELECT
			po.transaction_date AS posting_date,
			SUM(po.base_net_total) AS po_total,
			COUNT(*) AS po_count
		FROM `tabPurchase Order` po
		{sg_join}
		WHERE {" AND ".join(clauses)}
		GROUP BY po.transaction_date
		ORDER BY po.transaction_date ASC
		""",
		params,
		as_dict=True,
	)


def _fetch_open_purchase_orders(
	company: str,
	as_of_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
	sg_bounds: tuple[int, int] | None,
) -> list[dict[str, Any]]:
	"""Live open ``Purchase Order`` & incoming cargo shipments (100% schema-backed)."""
	has_branch = frappe.db.has_column("Purchase Order", "branch")
	has_cargo_co = frappe.db.has_column("Purchase Order", "cargo_company")
	has_cargo_trk = frappe.db.has_column("Purchase Order", "cargo_tracking_number")
	has_eta = frappe.db.has_column("Purchase Order", "expected_arrival_date")

	b_where, b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="po")
		if has_branch
		else ("1 = 1", {})
	)
	branch_col = (
		"COALESCE(NULLIF(TRIM(po.branch), ''), %(unassigned_key)s)"
		if has_branch
		else "%(unassigned_key)s"
	)
	cargo_co_col = "COALESCE(po.cargo_company, '')" if has_cargo_co else "''"
	cargo_trk_col = "COALESCE(po.cargo_tracking_number, '')" if has_cargo_trk else "''"
	eta_col = "po.expected_arrival_date" if has_eta else "NULL"

	clauses = [
		"po.company = %(company)s",
		"po.docstatus = 1",
		"po.status NOT IN ('Completed', 'Closed', 'Cancelled')",
		b_where,
	]
	params: dict[str, Any] = {
		**b_params,
		"company": company,
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
	}
	sg_join = ""
	if sg_bounds:
		sg_join = (
			"LEFT JOIN `tabSupplier` s ON s.name = po.supplier "
			"LEFT JOIN `tabSupplier Group` sg ON sg.name = s.supplier_group"
		)
		clauses.append("sg.lft >= %(sg_lft)s AND sg.rgt <= %(sg_rgt)s")
		params["sg_lft"] = sg_bounds[0]
		params["sg_rgt"] = sg_bounds[1]

	rows = frappe.db.sql(
		f"""
		SELECT
			po.name,
			po.supplier,
			COALESCE(po.supplier_name, po.supplier) AS supplier_name,
			{branch_col} AS branch_key,
			po.transaction_date,
			po.schedule_date,
			{eta_col} AS expected_arrival_date,
			{cargo_co_col} AS cargo_company,
			{cargo_trk_col} AS cargo_tracking_number,
			po.status,
			COALESCE(po.per_received, 0) AS per_received,
			COALESCE(po.per_billed, 0) AS per_billed,
			po.base_grand_total
		FROM `tabPurchase Order` po
		{sg_join}
		WHERE {" AND ".join(clauses)}
		ORDER BY COALESCE({eta_col}, po.schedule_date, po.transaction_date) ASC, po.base_grand_total DESC
		LIMIT 100
		""",
		params,
		as_dict=True,
	)

	out: list[dict[str, Any]] = []
	for r in rows:
		target_dt = getdate(r.expected_arrival_date or r.schedule_date or r.transaction_date)
		days_diff = (target_dt - as_of_dt).days  # negative => delayed/overdue
		per_rec = flt(r.per_received, 1)
		pending_val = flt(flt(r.base_grand_total) * max(100.0 - per_rec, 0.0) / 100.0, 2)
		is_delayed = days_diff < 0 and per_rec < 99.9
		has_cargo = bool((r.cargo_company or "").strip() or (r.cargo_tracking_number or "").strip())

		out.append(
			{
				"name": r.name,
				"supplier": r.supplier,
				"supplier_name": r.supplier_name or r.supplier,
				"branch_label": (
					UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
				),
				"transaction_date": str(r.transaction_date),
				"eta_date": str(target_dt),
				"cargo_company": (r.cargo_company or "").strip(),
				"cargo_tracking_number": (r.cargo_tracking_number or "").strip(),
				"has_cargo": has_cargo,
				"status": r.status,
				"per_received": per_rec,
				"per_billed": flt(r.per_billed, 1),
				"order_total": flt(r.base_grand_total, 2),
				"pending_receipt_value": pending_val,
				"days_to_eta": days_diff,
				"is_delayed": is_delayed,
			}
		)
	return out


def _fetch_pending_material_requests(
	company: str,
	as_of_dt: date,
	effective_branches: list[str],
	include_unassigned: bool,
) -> list[dict[str, Any]]:
	"""Live open ``Material Request`` queue (branch transfers & purchase requests)."""
	if not frappe.db.table_exists("Material Request"):
		return []
	has_branch = frappe.db.has_column("Material Request", "branch")
	b_where, b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="mr")
		if has_branch
		else ("1 = 1", {})
	)
	branch_col = (
		"COALESCE(NULLIF(TRIM(mr.branch), ''), %(unassigned_key)s)"
		if has_branch
		else "%(unassigned_key)s"
	)

	rows = frappe.db.sql(
		f"""
		SELECT
			mr.name,
			mr.material_request_type,
			mr.status,
			mr.transaction_date,
			mr.schedule_date,
			COALESCE(mr.set_warehouse, '') AS set_warehouse,
			COALESCE(mr.per_ordered, 0) AS per_ordered,
			COALESCE(mr.per_received, 0) AS per_received,
			{branch_col} AS branch_key
		FROM `tabMaterial Request` mr
		WHERE mr.company = %(company)s
			AND mr.docstatus = 1
			AND mr.status NOT IN ('Stopped', 'Cancelled', 'Transferred', 'Issued', 'Received', 'Manufactured')
			AND {b_where}
		ORDER BY COALESCE(mr.schedule_date, mr.transaction_date) ASC
		LIMIT 60
		""",
		{**b_params, "company": company, "unassigned_key": UNASSIGNED_BRANCH_KEY},
		as_dict=True,
	)

	out: list[dict[str, Any]] = []
	for r in rows:
		req_dt = getdate(r.schedule_date or r.transaction_date)
		days_diff = (req_dt - as_of_dt).days
		progress = (
			flt(r.per_received, 1)
			if r.material_request_type in ("Material Transfer", "Material Issue")
			else flt(r.per_ordered, 1)
		)
		out.append(
			{
				"name": r.name,
				"request_type": r.material_request_type or "Purchase",
				"status": r.status,
				"transaction_date": str(r.transaction_date),
				"schedule_date": str(req_dt),
				"warehouse": r.set_warehouse or "—",
				"branch_label": (
					UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
				),
				"progress_pct": progress,
				"is_overdue": days_diff < 0,
				"days_diff": days_diff,
			}
		)
	return out


def _fetch_workforce_metrics(
	company: str,
	start_dt: date,
	end_dt: date,
	comp_start: date,
	comp_end: date,
	effective_branches: list[str],
	include_unassigned: bool,
	dept_bounds: tuple[int, int] | None,
) -> dict[str, Any]:
	"""Batched HRMS queries for Active Headcount, Attendance, Payroll, and Expense Claims."""
	has_emp = frappe.db.table_exists("Employee")
	if not has_emp:
		return {
			"hrms_available": False,
			"active_employees": 0,
			"active_branches": 0,
			"active_departments": 0,
			"attendance_rate_pct": 0.0,
			"attendance_total_marks": 0,
			"attendance_breakdown": [],
			"payroll_net": compute_delta(0.0, 0.0),
			"payroll_gross": 0.0,
			"pending_claims_count": 0,
			"pending_claims_amount": 0.0,
			"branch_summary": [],
			"dept_summary": [],
			"expense_claims": [],
		}

	has_emp_branch = frappe.db.has_column("Employee", "branch")
	emp_b_where, emp_b_params = (
		build_gl_branch_where(effective_branches, include_unassigned, alias="e")
		if has_emp_branch
		else ("1 = 1", {})
	)
	emp_br_expr = (
		"COALESCE(NULLIF(TRIM(e.branch), ''), %(unassigned_key)s)"
		if has_emp_branch
		else "%(unassigned_key)s"
	)

	dept_join = "LEFT JOIN `tabDepartment` d ON d.name = e.department" if dept_bounds else ""
	dept_clause = " AND d.lft >= %(d_lft)s AND d.rgt <= %(d_rgt)s" if dept_bounds else ""
	base_params: dict[str, Any] = {
		**emp_b_params,
		"company": company,
		"unassigned_key": UNASSIGNED_BRANCH_KEY,
	}
	if dept_bounds:
		base_params["d_lft"] = dept_bounds[0]
		base_params["d_rgt"] = dept_bounds[1]

	# 1. Active Headcount by Branch & Department
	emp_rows = frappe.db.sql(
		f"""
		SELECT
			{emp_br_expr} AS branch_key,
			COALESCE(NULLIF(TRIM(e.department), ''), 'Unspecified') AS department,
			COUNT(*) AS emp_count
		FROM `tabEmployee` e
		{dept_join}
		WHERE e.company = %(company)s
			AND e.status = 'Active'
			AND {emp_b_where}
			{dept_clause}
		GROUP BY branch_key, department
		""",
		base_params,
		as_dict=True,
	)

	total_emp = sum(cint(r.emp_count) for r in emp_rows)
	br_hr: dict[str, dict[str, Any]] = {}
	dept_hr: dict[str, dict[str, Any]] = {}
	for r in emp_rows:
		b = br_hr.setdefault(
			r.branch_key,
			{
				"branch_key": r.branch_key,
				"branch_label": (
					UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
				),
				"headcount": 0,
				"present_marks": 0.0,
				"total_marks": 0,
				"gross_pay": 0.0,
				"net_pay": 0.0,
				"expense_claims": 0.0,
			},
		)
		b["headcount"] += cint(r.emp_count)

		dp = dept_hr.setdefault(
			r.department,
			{"department": r.department, "headcount": 0, "net_pay": 0.0, "gross_pay": 0.0},
		)
		dp["headcount"] += cint(r.emp_count)

	# 2. Attendance Breakdown over [start_dt, end_dt] (joined to Employee for Branch scoping)
	att_status_counts: dict[str, int] = {}
	total_att_marks = 0
	weighted_present = 0.0
	if frappe.db.table_exists("Attendance"):
		att_rows = frappe.db.sql(
			f"""
			SELECT
				{emp_br_expr} AS branch_key,
				att.status,
				COUNT(*) AS cnt
			FROM `tabAttendance` att
			INNER JOIN `tabEmployee` e ON e.name = att.employee
			{dept_join}
			WHERE att.company = %(company)s
				AND att.docstatus = 1
				AND att.attendance_date BETWEEN %(start_dt)s AND %(end_dt)s
				AND {emp_b_where}
				{dept_clause}
			GROUP BY branch_key, att.status
			""",
			{**base_params, "start_dt": str(start_dt), "end_dt": str(end_dt)},
			as_dict=True,
		)
		for r in att_rows:
			cnt = cint(r.cnt)
			st = (r.status or "Other").strip()
			att_status_counts[st] = att_status_counts.get(st, 0) + cnt
			total_att_marks += cnt
			w = 1.0 if st in ("Present", "Work From Home") else (0.5 if st == "Half Day" else 0.0)
			weighted_present += cnt * w
			b = br_hr.setdefault(
				r.branch_key,
				{
					"branch_key": r.branch_key,
					"branch_label": (
						UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
					),
					"headcount": 0,
					"present_marks": 0.0,
					"total_marks": 0,
					"gross_pay": 0.0,
					"net_pay": 0.0,
					"expense_claims": 0.0,
				},
			)
			b["present_marks"] += cnt * w
			b["total_marks"] += cnt

	att_rate = flt((weighted_present / total_att_marks) * 100.0, 1) if total_att_marks > 0 else 0.0
	att_breakdown = [
		{"label": k, "value": v}
		for k, v in sorted(att_status_counts.items(), key=lambda kv: kv[1], reverse=True)
		if v > 0
	]

	# 3. Payroll (Submitted Salary Slips) for Current & Comparison Periods
	cur_gross = 0.0
	cur_net = 0.0
	prev_net = 0.0
	if frappe.db.table_exists("Salary Slip"):
		has_ss_branch = frappe.db.has_column("Salary Slip", "branch")
		ss_b_where, ss_b_params = (
			build_gl_branch_where(effective_branches, include_unassigned, alias="ss")
			if has_ss_branch
			else ("1 = 1", {})
		)
		ss_br_expr = (
			"COALESCE(NULLIF(TRIM(ss.branch), ''), %(unassigned_key)s)"
			if has_ss_branch
			else "%(unassigned_key)s"
		)
		ss_dept_join = "LEFT JOIN `tabDepartment` d ON d.name = ss.department" if dept_bounds else ""
		ss_params: dict[str, Any] = {
			**ss_b_params,
			"company": company,
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
			"start_dt": str(start_dt),
			"end_dt": str(end_dt),
		}
		if dept_bounds:
			ss_params["d_lft"] = dept_bounds[0]
			ss_params["d_rgt"] = dept_bounds[1]

		ss_rows = frappe.db.sql(
			f"""
			SELECT
				{ss_br_expr} AS branch_key,
				COALESCE(NULLIF(TRIM(ss.department), ''), 'Unspecified') AS department,
				SUM(ss.gross_pay) AS gross_pay,
				SUM(ss.net_pay) AS net_pay
			FROM `tabSalary Slip` ss
			{ss_dept_join}
			WHERE ss.company = %(company)s
				AND ss.docstatus = 1
				AND ss.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
				AND {ss_b_where}
				{dept_clause}
			GROUP BY branch_key, department
			""",
			ss_params,
			as_dict=True,
		)
		for r in ss_rows:
			gp = flt(r.gross_pay)
			np = flt(r.net_pay)
			cur_gross += gp
			cur_net += np
			b = br_hr.setdefault(
				r.branch_key,
				{
					"branch_key": r.branch_key,
					"branch_label": (
						UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
					),
					"headcount": 0,
					"present_marks": 0.0,
					"total_marks": 0,
					"gross_pay": 0.0,
					"net_pay": 0.0,
					"expense_claims": 0.0,
				},
			)
			b["gross_pay"] += gp
			b["net_pay"] += np

			dp = dept_hr.setdefault(
				r.department,
				{"department": r.department, "headcount": 0, "net_pay": 0.0, "gross_pay": 0.0},
			)
			dp["gross_pay"] += gp
			dp["net_pay"] += np

		prev_ss = frappe.db.sql(
			f"""
			SELECT SUM(ss.net_pay) AS net_pay
			FROM `tabSalary Slip` ss
			{ss_dept_join}
			WHERE ss.company = %(company)s
				AND ss.docstatus = 1
				AND ss.posting_date BETWEEN %(c_start)s AND %(c_end)s
				AND {ss_b_where}
				{dept_clause}
			""",
			{**ss_params, "c_start": str(comp_start), "c_end": str(comp_end)},
			as_dict=True,
		)[0]
		prev_net = flt(prev_ss.net_pay, 2)

	# 4. Expense Claims (Pending approval + Period claims)
	pending_claims_count = 0
	pending_claims_amount = 0.0
	expense_claims: list[dict[str, Any]] = []
	if frappe.db.table_exists("Expense Claim"):
		has_ec_branch = frappe.db.has_column("Expense Claim", "branch")
		ec_b_where, ec_b_params = (
			build_gl_branch_where(effective_branches, include_unassigned, alias="ec")
			if has_ec_branch
			else ("1 = 1", {})
		)
		ec_br_expr = (
			"COALESCE(NULLIF(TRIM(ec.branch), ''), %(unassigned_key)s)"
			if has_ec_branch
			else "%(unassigned_key)s"
		)
		ec_dept_join = "LEFT JOIN `tabDepartment` d ON d.name = ec.department" if dept_bounds else ""
		ec_params: dict[str, Any] = {
			**ec_b_params,
			"company": company,
			"unassigned_key": UNASSIGNED_BRANCH_KEY,
			"start_dt": str(start_dt),
			"end_dt": str(end_dt),
		}
		if dept_bounds:
			ec_params["d_lft"] = dept_bounds[0]
			ec_params["d_rgt"] = dept_bounds[1]

		ec_rows = frappe.db.sql(
			f"""
			SELECT
				ec.name,
				ec.employee,
				COALESCE(ec.employee_name, ec.employee) AS employee_name,
				{ec_br_expr} AS branch_key,
				COALESCE(ec.department, 'Unspecified') AS department,
				ec.posting_date,
				ec.docstatus,
				COALESCE(ec.approval_status, '') AS approval_status,
				COALESCE(ec.status, '') AS status,
				COALESCE(ec.total_claimed_amount, 0) AS claimed,
				COALESCE(ec.total_sanctioned_amount, 0) AS sanctioned
			FROM `tabExpense Claim` ec
			{ec_dept_join}
			WHERE ec.company = %(company)s
				AND ec.docstatus != 2
				AND (
					ec.docstatus = 0
					OR ec.approval_status = 'Draft'
					OR ec.posting_date BETWEEN %(start_dt)s AND %(end_dt)s
				)
				AND {ec_b_where}
				{dept_clause}
			ORDER BY CASE WHEN ec.docstatus = 0 THEN 0 ELSE 1 END, ec.posting_date DESC
			LIMIT 30
			""",
			ec_params,
			as_dict=True,
		)
		for r in ec_rows:
			is_pending = cint(r.docstatus) == 0 or r.approval_status == "Draft"
			claimed = flt(r.claimed, 2)
			sanctioned = flt(r.sanctioned, 2)
			if is_pending:
				pending_claims_count += 1
				pending_claims_amount += claimed
			elif start_dt <= getdate(r.posting_date) <= end_dt:
				b = br_hr.get(r.branch_key)
				if b:
					b["expense_claims"] += sanctioned or claimed
			expense_claims.append(
				{
					"name": r.name,
					"employee": r.employee,
					"employee_name": r.employee_name,
					"branch_label": (
						UNASSIGNED_BRANCH_LABEL if r.branch_key == UNASSIGNED_BRANCH_KEY else r.branch_key
					),
					"department": r.department,
					"posting_date": str(r.posting_date),
					"status": "Pending Approval" if is_pending else (r.status or r.approval_status or "Submitted"),
					"is_pending": is_pending,
					"claimed_amount": claimed,
					"sanctioned_amount": sanctioned,
				}
			)

	branch_summary: list[dict[str, Any]] = []
	for b in br_hr.values():
		b_att = flt((b["present_marks"] / b["total_marks"]) * 100.0, 1) if b["total_marks"] > 0 else 0.0
		branch_summary.append(
			{
				"branch_key": b["branch_key"],
				"branch_label": b["branch_label"],
				"headcount": b["headcount"],
				"attendance_rate_pct": b_att,
				"attendance_marks": b["total_marks"],
				"gross_pay": flt(b["gross_pay"], 2),
				"net_pay": flt(b["net_pay"], 2),
				"expense_claims": flt(b["expense_claims"], 2),
			}
		)
	branch_summary.sort(key=lambda x: (x["headcount"], x["net_pay"]), reverse=True)

	dept_summary = sorted(
		[
			{
				"department": v["department"],
				"headcount": v["headcount"],
				"gross_pay": flt(v["gross_pay"], 2),
				"net_pay": flt(v["net_pay"], 2),
			}
			for v in dept_hr.values()
		],
		key=lambda x: (x["headcount"], x["net_pay"]),
		reverse=True,
	)

	return {
		"hrms_available": True,
		"active_employees": total_emp,
		"active_branches": sum(1 for b in branch_summary if b["headcount"] > 0),
		"active_departments": sum(1 for d in dept_summary if d["headcount"] > 0),
		"attendance_rate_pct": att_rate,
		"attendance_total_marks": total_att_marks,
		"attendance_breakdown": att_breakdown,
		"payroll_net": compute_delta(cur_net, prev_net),
		"payroll_gross": flt(cur_gross, 2),
		"pending_claims_count": pending_claims_count,
		"pending_claims_amount": flt(pending_claims_amount, 2),
		"branch_summary": branch_summary,
		"dept_summary": dept_summary,
		"expense_claims": expense_claims[:15],
	}


def _fetch_optional_sync_health() -> dict[str, Any] | None:
	"""Admin-only read-only ``jk_sync`` outbox queue indicator (strictly zero writes)."""
	if not is_ceo_admin():
		return None
	if not frappe.db.table_exists("Branch Sync Outbox"):
		return None
	try:
		rows = frappe.db.sql(
			"""
			SELECT status, COUNT(*) AS cnt
			FROM `tabBranch Sync Outbox`
			GROUP BY status
			""",
			as_dict=True,
		)
		counts = {(r.status or "Unknown"): cint(r.cnt) for r in rows}
		pending = sum(
			v for k, v in counts.items() if k.lower() in ("pending", "queued", "in progress", "retrying")
		)
		failed = sum(
			v for k, v in counts.items() if k.lower() in ("failed", "error", "dead", "dead_letter", "dlq")
		)
		return {
			"available": True,
			"pending": pending,
			"failed": failed,
			"total_rows": sum(counts.values()),
		}
	except Exception:
		return None


def _build_procurement_trajectory(
	spend_rows: list[dict[str, Any]],
	po_rows: list[dict[str, Any]],
	start_dt: date,
	end_dt: date,
) -> dict[str, Any]:
	"""Auto-scaled Daily / Weekly / Monthly Purchase Invoice spend vs. Purchase Order commitments."""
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
	invoiced_spend: list[float] = []
	po_committed: list[float] = []

	for lbl, bs, be in buckets:
		inv_v = sum(flt(r.net_spend) for r in spend_rows if bs <= getdate(r.posting_date) <= be)
		po_v = sum(flt(r.po_total) for r in po_rows if bs <= getdate(r.posting_date) <= be)
		labels.append(lbl)
		invoiced_spend.append(flt(inv_v, 2))
		po_committed.append(flt(po_v, 2))

	return {
		"granularity": granularity,
		"labels": labels,
		"invoiced_spend": invoiced_spend,
		"po_committed": po_committed,
	}


@frappe.whitelist()
def get_procurement_and_workforce(
	company: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	preset: str | None = None,
	compare_mode: str = "previous_period",
	branches: list[str] | str | None = None,
	supplier_group: str | None = None,
	department: str | None = None,
) -> dict[str, Any]:
	"""Dashboard 6 — Procurement, Incoming Cargo & Workforce Intelligence.

	100% schema-backed via ``Purchase Invoice``, ``Purchase Order`` (including Jahan Kodak's
	``cargo_company``, ``cargo_tracking_number``, ``expected_arrival_date`` fields),
	``Material Request``, HRMS (``Employee``, ``Attendance``, ``Salary Slip``, ``Expense Claim``),
	and an optional Admin-only read-only ``jk_sync`` outbox indicator.
	"""
	assert_tab_access("procurement_workforce")

	resolved_company = get_default_company(company)
	if not resolved_company:
		frappe.throw(_("No Company is configured."), frappe.ValidationError)

	currency = frappe.get_cached_value("Company", resolved_company, "default_currency") or "AFN"
	start_dt, end_dt = resolve_date_range(from_date, to_date, preset, resolved_company)
	comp_start, comp_end, comp_label = resolve_comparison_range(start_dt, end_dt, compare_mode)
	as_of_dt = getdate(today())

	scope = get_user_branch_scope(company=resolved_company)
	effective_branches, include_unassigned = resolve_authorized_branches(branches, scope)

	sg_options = _get_supplier_group_options()
	selected_sg = (supplier_group or "").strip()
	sg_bounds: tuple[int, int] | None = None
	if selected_sg:
		matched_sg = next((g for g in sg_options if g["value"] == selected_sg), None)
		if matched_sg:
			sg_bounds = (matched_sg["lft"], matched_sg["rgt"])
		else:
			selected_sg = ""

	dept_options = _get_department_options(resolved_company)
	selected_dept = (department or "").strip()
	dept_bounds: tuple[int, int] | None = None
	if selected_dept:
		matched_d = next((d for d in dept_options if d["value"] == selected_dept), None)
		if matched_d:
			dept_bounds = (matched_d["lft"], matched_d["rgt"])
		else:
			selected_dept = ""

	# 1. Batched Procurement Queries
	cur_spend_rows = _fetch_purchase_spend(
		resolved_company, start_dt, end_dt, effective_branches, include_unassigned, sg_bounds
	)
	prev_spend_rows = _fetch_purchase_spend(
		resolved_company, comp_start, comp_end, effective_branches, include_unassigned, sg_bounds
	)
	po_period_rows = _fetch_po_commitments_in_period(
		resolved_company, start_dt, end_dt, effective_branches, include_unassigned, sg_bounds
	)
	open_pos = _fetch_open_purchase_orders(
		resolved_company, as_of_dt, effective_branches, include_unassigned, sg_bounds
	)
	pending_mrs = _fetch_pending_material_requests(
		resolved_company, as_of_dt, effective_branches, include_unassigned
	)

	# 2. Batched Workforce / HRMS Queries
	workforce = _fetch_workforce_metrics(
		resolved_company,
		start_dt,
		end_dt,
		comp_start,
		comp_end,
		effective_branches,
		include_unassigned,
		dept_bounds,
	)

	# 3. Aggregate Procurement KPIs & Top Suppliers
	cur_spend_total = sum(flt(r.net_spend) for r in cur_spend_rows)
	prev_spend_total = sum(flt(r.net_spend) for r in prev_spend_rows)
	cur_bills = sum(cint(r.bill_count) for r in cur_spend_rows)

	supp_totals: dict[str, dict[str, Any]] = {}
	for r in cur_spend_rows:
		rec = supp_totals.setdefault(
			r.supplier,
			{
				"supplier": r.supplier,
				"supplier_name": r.supplier_name or r.supplier,
				"net_spend": 0.0,
				"bill_count": 0,
			},
		)
		rec["net_spend"] += flt(r.net_spend)
		rec["bill_count"] += cint(r.bill_count)

	ranked_suppliers = sorted(
		[v for v in supp_totals.values() if v["net_spend"] > ZERO_EPS],
		key=lambda x: x["net_spend"],
		reverse=True,
	)
	tot_pos_supp = sum(s["net_spend"] for s in ranked_suppliers)
	top_suppliers: list[dict[str, Any]] = []
	other_spend = 0.0
	for idx, s in enumerate(ranked_suppliers):
		if idx < 8:
			top_suppliers.append(
				{
					"supplier": s["supplier"],
					"label": s["supplier_name"],
					"net_spend": flt(s["net_spend"], 2),
					"bill_count": s["bill_count"],
					"share_pct": (
						flt((s["net_spend"] / tot_pos_supp) * 100.0, 1) if tot_pos_supp > ZERO_EPS else 0.0
					),
				}
			)
		else:
			other_spend += s["net_spend"]
	if other_spend > ZERO_EPS:
		top_suppliers.append(
			{
				"supplier": "",
				"label": "Other Suppliers",
				"net_spend": flt(other_spend, 2),
				"bill_count": 0,
				"share_pct": (
					flt((other_spend / tot_pos_supp) * 100.0, 1) if tot_pos_supp > ZERO_EPS else 0.0
				),
			}
		)

	spark_buckets = build_sparkline_buckets(start_dt, end_dt, max_points=14)
	spend_spark = [
		flt(
			sum(flt(r.net_spend) for r in cur_spend_rows if bs <= getdate(r.posting_date) <= be),
			2,
		)
		for bs, be in spark_buckets
	]

	open_po_pending_val = flt(sum(p["pending_receipt_value"] for p in open_pos), 2)
	delayed_pos_count = sum(1 for p in open_pos if p["is_delayed"])
	cargo_pos_count = sum(1 for p in open_pos if p["has_cargo"])

	kpis = {
		"purchase_spend": {
			**compute_delta(cur_spend_total, prev_spend_total),
			"bill_count": cur_bills,
			"active_suppliers": len(supp_totals),
			"sparkline": spend_spark,
		},
		"open_po_pipeline": {
			"pending_value": open_po_pending_val,
			"open_po_count": len(open_pos),
			"delayed_count": delayed_pos_count,
			"cargo_tracked_count": cargo_pos_count,
			"pending_mr_count": len(pending_mrs),
		},
		"active_workforce": {
			"active_employees": workforce["active_employees"],
			"active_branches": workforce["active_branches"],
			"active_departments": workforce["active_departments"],
			"attendance_rate_pct": workforce["attendance_rate_pct"],
			"attendance_marks": workforce["attendance_total_marks"],
		},
		"payroll_and_claims": {
			**workforce["payroll_net"],
			"gross_pay": workforce["payroll_gross"],
			"pending_claims_count": workforce["pending_claims_count"],
			"pending_claims_amount": workforce["pending_claims_amount"],
		},
	}

	return {
		"meta": {
			"company": resolved_company,
			"currency": currency,
			"from_date": str(start_dt),
			"to_date": str(end_dt),
			"as_of_date": str(as_of_dt),
			"compare_from_date": str(comp_start),
			"compare_to_date": str(comp_end),
			"compare_label": comp_label,
			"supplier_group": selected_sg,
			"department": selected_dept,
			"hrms_available": workforce["hrms_available"],
			"generated_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		},
		"filters": {
			"supplier_groups": sg_options,
			"departments": dept_options,
		},
		"sync_health": _fetch_optional_sync_health(),
		"kpis": kpis,
		"procurement_trajectory": _build_procurement_trajectory(
			cur_spend_rows, po_period_rows, start_dt, end_dt
		),
		"top_suppliers": top_suppliers,
		"open_pos": open_pos,
		"pending_mrs": pending_mrs,
		"workforce": {
			"attendance_rate_pct": workforce["attendance_rate_pct"],
			"attendance_breakdown": workforce["attendance_breakdown"],
			"branch_summary": workforce["branch_summary"],
			"dept_summary": workforce["dept_summary"],
			"expense_claims": workforce["expense_claims"],
		},
	}
