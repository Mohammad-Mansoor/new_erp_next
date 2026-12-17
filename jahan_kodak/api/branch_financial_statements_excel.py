from __future__ import annotations

import io
import re
from typing import Any

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CONSOLIDATED_COL_KEY = "__CONSOLIDATED__"


def sanitize_excel_text(value: Any) -> str:
	"""Sanitize untrusted text values against Excel/CSV formula injection."""
	if value is None:
		return ""
	text = str(value)
	if text and text[0] in _FORMULA_PREFIXES:
		return "'" + text
	return text


def build_export_filename(
	*,
	company: str,
	statement_slug: str,
	branch_label: str,
	from_date: str,
	to_date: str,
) -> str:
	"""Build a clean, filesystem-safe base filename (without ``.xlsx`` extension)."""
	safe_company = re.sub(r"[^A-Za-z0-9]+", "", (company or "JahanKodak").strip()) or "JahanKodak"
	safe_branch = re.sub(r"[^A-Za-z0-9_-]+", "_", (branch_label or "All_Branches").strip()).strip("_")[:40]
	if not safe_branch:
		safe_branch = "All_Branches"
	date_part = to_date if statement_slug == "Balance_Sheet" else f"{from_date}_to_{to_date}"
	safe_date = re.sub(r"[^A-Za-z0-9_-]+", "_", date_part).strip("_")
	return f"{safe_company}_{statement_slug}_{safe_branch}_{safe_date}"


def _build_palette() -> dict[str, Any]:
	"""Shared institutional Big-4 CFO workbook styles (crisp white paper, deep navy, calm slate)."""
	font_name = "Calibri"
	hairline = Side(border_style="thin", color="E2E8F0")
	rule_slate = Side(border_style="thin", color="64748B")
	rule_navy = Side(border_style="medium", color="0F2942")
	rule_dark_thin = Side(border_style="thin", color="1E293B")
	rule_dark_med = Side(border_style="medium", color="0F172A")
	rule_double = Side(border_style="double", color="0F172A")

	return {
		"fills": {
			"navy": PatternFill(start_color="0F2942", end_color="0F2942", fill_type="solid"),
			"white": PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid"),
			"sub_banner": PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid"),
			"header": PatternFill(start_color="EDF2F7", end_color="EDF2F7", fill_type="solid"),
			"section": PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid"),
			"subtotal": PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid"),
			"grand": PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid"),
			"total_col": PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid"),
			"pct_col": PatternFill(start_color="FCFCFD", end_color="FCFCFD", fill_type="solid"),
			"check_ok": PatternFill(start_color="ECFDF5", end_color="ECFDF5", fill_type="solid"),
			"check_warn": PatternFill(start_color="FEF2F2", end_color="FEF2F2", fill_type="solid"),
			"zebra": PatternFill(start_color="FAFBFC", end_color="FAFBFC", fill_type="solid"),
		},
		"fonts": {
			"banner_title": Font(name=font_name, size=13.5, bold=True, color="FFFFFF"),
			"banner_sub": Font(name=font_name, size=9.5, italic=True, color="334155"),
			"meta_lbl": Font(name=font_name, size=9, bold=True, color="64748B"),
			"meta_val": Font(name=font_name, size=9, bold=True, color="0F172A"),
			"meta_reg": Font(name=font_name, size=9, bold=False, color="334155"),
			"header": Font(name=font_name, size=9.5, bold=True, color="0F2942"),
			"section": Font(name=font_name, size=9.5, bold=True, color="0F2942"),
			"group": Font(name=font_name, size=10, bold=True, color="0F172A"),
			"leaf": Font(name=font_name, size=9.5, bold=False, color="1F2937"),
			"subtotal": Font(name=font_name, size=10, bold=True, color="0F172A"),
			"metric": Font(name=font_name, size=10, bold=True, color="0F2942"),
			"grand": Font(name=font_name, size=10.5, bold=True, color="0F172A"),
			"neg": Font(name=font_name, size=9.5, bold=False, color="B91C1C"),
			"neg_bold": Font(name=font_name, size=10, bold=True, color="B91C1C"),
			"ok": Font(name=font_name, size=9.5, bold=True, color="047857"),
			"warn": Font(name=font_name, size=9.5, bold=True, color="B91C1C"),
			"muted": Font(name=font_name, size=8.5, color="64748B"),
			"pct": Font(name=font_name, size=9, bold=False, color="475569"),
			"pct_bold": Font(name=font_name, size=9, bold=True, color="0F2942"),
			"note_italic": Font(name=font_name, size=8.5, italic=True, color="64748B"),
		},
		"borders": {
			"banner_bottom": Border(bottom=rule_navy),
			"header": Border(top=rule_slate, bottom=rule_navy),
			"section": Border(top=rule_slate, bottom=hairline),
			"row": Border(bottom=hairline),
			"subtotal": Border(top=rule_dark_thin, bottom=rule_dark_thin),
			"grand": Border(top=rule_dark_thin, bottom=rule_double),
			"sig": Border(bottom=rule_slate),
			"card_top": Border(top=rule_navy, bottom=hairline),
		},
		"formats": {
			"currency": '#,##0.00;(#,##0.00);"-"',
			"pct": "0.0%",
		},
	}


def _write_statement_sheet(
	ws: Any,
	report_data: dict[str, Any],
	*,
	include_summary_box: bool = True,
) -> dict[str, Any]:
	"""Populate an openpyxl worksheet with a Big-4 CPA-grade Financial Statement & live vertical % formulas."""
	pal = _build_palette()
	F = pal["fills"]
	T = pal["fonts"]
	B = pal["borders"]
	num_currency_fmt = pal["formats"]["currency"]
	num_pct_fmt = pal["formats"]["pct"]

	meta = report_data.get("meta") or {}
	columns = report_data.get("columns") or []
	rows = report_data.get("rows") or []
	kpis = report_data.get("kpis") or {}

	statement = meta.get("statement") or "profit_and_loss"
	is_pnl = statement == "profit_and_loss"
	view_mode = meta.get("view_mode") or "comparative"
	currency = (meta.get("currency") or "AFN").strip() or "AFN"
	company = sanitize_excel_text(meta.get("company") or "Jahan Kodak")
	stmt_label = meta.get("statement_title") or (
		"BRANCH-WISE PROFIT & LOSS STATEMENT" if is_pnl else "BRANCH-WISE BALANCE SHEET"
	)
	title = sanitize_excel_text(meta.get("report_title") or f"{company.upper()} — {stmt_label}")
	from_date = meta.get("from_date") or ""
	to_date = meta.get("to_date") or ""
	branch_scope = sanitize_excel_text(meta.get("branch_scope_label") or "All Branches")
	generated_at = meta.get("generated_at") or ""
	generated_by = sanitize_excel_text(meta.get("generated_by_name") or meta.get("generated_by") or "")

	ws.sheet_properties.tabColor = "0F766E" if is_pnl else "334155"

	if is_pnl:
		subtitle = f"For the Period {from_date} to {to_date}  |  Reporting Currency: {currency}"
		basis_label = "Accrual Basis — General Ledger (Excluding Period Closing Vouchers)"
		period_display = f"{from_date} to {to_date}"
		pct_col_label = "% of Rev."
	else:
		subtitle = f"Statement of Financial Position as of {to_date}  |  Reporting Currency: {currency}"
		basis_label = "Cumulative General Ledger — With Inter-Branch Clearing Reconciliation"
		period_display = f"As of {to_date}"
		pct_col_label = "% of Assets"

	# Column layout: Col 1 = Account, Col 2..(1+len(columns)) = Branch/Period/Total cols, last col = Vertical %
	pct_col_idx = 2 + len(columns)
	total_cols = max(pct_col_idx, 4)
	last_col_letter = get_column_letter(total_cols)

	# Row 1: Deep Navy Institutional Title Banner
	ws.merge_cells(f"A1:{last_col_letter}1")
	ws["A1"].value = f"  {title}"
	ws["A1"].font = T["banner_title"]
	ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[1].height = 30
	for c in range(1, total_cols + 1):
		ws.cell(row=1, column=c).fill = F["navy"]

	# Row 2: Clean Subtitle Strip + Navy Bottom Rule
	ws.merge_cells(f"A2:{last_col_letter}2")
	ws["A2"].value = f"  {subtitle}"
	ws["A2"].font = T["banner_sub"]
	ws["A2"].alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[2].height = 20
	for c in range(1, total_cols + 1):
		cell = ws.cell(row=2, column=c)
		cell.fill = F["sub_banner"]
		cell.border = B["banner_bottom"]

	# Row 3: Breathing Spacer
	ws.row_dimensions[3].height = 7

	# Rows 4-5: Aligned Metadata Block
	ws.row_dimensions[4].height = 17
	ws.row_dimensions[5].height = 17
	meta_rows = [
		("Entity:", company, "Branch Scope:", branch_scope),
		("Period:", period_display, "Prepared:", f"{generated_by} ({generated_at})"),
	]
	mid_col = max(3, (total_cols // 2) + 1)
	for offset, (l1, v1, l2, v2) in enumerate(meta_rows):
		r_idx = 4 + offset
		ws.cell(row=r_idx, column=1, value=f"{l1}  {v1}").font = T["meta_val"]
		ws.cell(row=r_idx, column=1).alignment = Alignment(horizontal="left", vertical="center")
		if mid_col <= total_cols:
			ws.merge_cells(start_row=r_idx, start_column=mid_col, end_row=r_idx, end_column=total_cols)
			right_cell = ws.cell(row=r_idx, column=mid_col, value=f"{l2}  {v2}")
			right_cell.font = T["meta_reg"] if offset == 1 else T["meta_val"]
			right_cell.alignment = Alignment(horizontal="right", vertical="center")
		for c in range(1, total_cols + 1):
			ws.cell(row=r_idx, column=c).fill = F["white"]

	# Row 6: Accounting Basis Note
	ws.merge_cells(f"A6:{last_col_letter}6")
	ws["A6"].value = f"Accounting Basis: {basis_label}"
	ws["A6"].font = T["note_italic"]
	ws["A6"].alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[6].height = 15
	ws.row_dimensions[7].height = 8

	# Row 8: Table Header Row
	header_row = 8
	ws.row_dimensions[header_row].height = 25
	acct_hdr = ws.cell(row=header_row, column=1, value="Account / Line Item")
	acct_hdr.font = T["header"]
	acct_hdr.fill = F["header"]
	acct_hdr.border = B["header"]
	acct_hdr.alignment = Alignment(horizontal="left", vertical="center")

	data_col_indices: list[int] = []
	total_col_idx: int | None = None
	for idx, col in enumerate(columns, start=2):
		cell = ws.cell(row=header_row, column=idx, value=sanitize_excel_text(col.get("label") or col.get("key")))
		cell.font = T["header"]
		cell.fill = F["header"]
		cell.border = B["header"]
		cell.alignment = Alignment(horizontal="right", vertical="center", wrap_text=True)
		if col.get("is_total"):
			total_col_idx = idx
		else:
			data_col_indices.append(idx)

	# Vertical Analysis Header Column
	pct_hdr = ws.cell(row=header_row, column=pct_col_idx, value=pct_col_label)
	pct_hdr.font = T["header"]
	pct_hdr.fill = F["header"]
	pct_hdr.border = B["header"]
	pct_hdr.alignment = Alignment(horizontal="right", vertical="center")

	# Track row indices for live Excel vertical & cross-sheet formulas
	current_row = header_row + 1
	section_root_rows: dict[str, list[int]] = {
		"Income": [],
		"Expense": [],
		"Asset": [],
		"Liability": [],
		"Equity": [],
	}
	special_row_map: dict[str, int] = {}
	pct_target_rows: list[tuple[int, str]] = []

	is_bs_period = (not is_pnl) and (view_mode == "period")
	first_data_col_letter = get_column_letter(data_col_indices[0]) if data_col_indices else None
	last_data_col_letter = get_column_letter(data_col_indices[-1]) if data_col_indices else None
	agg_col_idx = total_col_idx or (data_col_indices[-1] if data_col_indices else 2)
	agg_col_letter = get_column_letter(agg_col_idx)

	def _write_horizontal_total_formula(r_idx: int, col_idx: int, fallback_val: float) -> None:
		cell = ws.cell(row=r_idx, column=col_idx)
		if first_data_col_letter and last_data_col_letter:
			if is_bs_period:
				cell.value = f"={last_data_col_letter}{r_idx}"
			else:
				cell.value = f"=SUM({first_data_col_letter}{r_idx}:{last_data_col_letter}{r_idx})"
		else:
			cell.value = fallback_val

	for row in rows:
		rtype = row.get("row_type") or "account"
		indent = int(row.get("indent") or 0)
		label_raw = sanitize_excel_text(row.get("display_name") or row.get("account") or "")
		values = row.get("values") or {}
		account_key = row.get("account") or ""
		root_type = row.get("root_type") or ""

		if rtype == "section":
			ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=pct_col_idx)
			sec_cell = ws.cell(row=current_row, column=1, value=label_raw)
			sec_cell.font = T["section"]
			sec_cell.alignment = Alignment(horizontal="left", vertical="center")
			for c in range(1, pct_col_idx + 1):
				cell = ws.cell(row=current_row, column=c)
				cell.fill = F["section"]
				cell.border = B["section"]
			ws.row_dimensions[current_row].height = 21
			current_row += 1
			continue

		if account_key:
			special_row_map[account_key] = current_row
		if rtype in ("group", "account") and indent == 0 and root_type in section_root_rows:
			section_root_rows[root_type].append(current_row)

		# Account label cell
		lbl_cell = ws.cell(row=current_row, column=1, value=label_raw)
		lbl_cell.alignment = Alignment(horizontal="left", vertical="center", indent=min(indent * 2, 12))

		if rtype == "grand_total":
			lbl_cell.font = T["grand"]
			row_fill = F["grand"]
			border_style = B["grand"]
			ws.row_dimensions[current_row].height = 23
		elif rtype == "subtotal":
			lbl_cell.font = T["subtotal"]
			row_fill = F["subtotal"]
			border_style = B["subtotal"]
			ws.row_dimensions[current_row].height = 21
		elif rtype == "metric":
			lbl_cell.font = T["metric"]
			row_fill = F["white"]
			border_style = B["row"]
			ws.row_dimensions[current_row].height = 20
		elif rtype == "check":
			any_var = any(abs(float(values.get(c["key"], 0.0) or 0.0)) >= 0.005 for c in columns)
			lbl_cell.font = T["warn"] if any_var else T["ok"]
			row_fill = F["check_warn"] if any_var else F["check_ok"]
			border_style = B["subtotal"]
			ws.row_dimensions[current_row].height = 21
		elif rtype == "group":
			lbl_cell.font = T["group"]
			row_fill = F["white"]
			border_style = B["row"]
			ws.row_dimensions[current_row].height = 19
		else:
			lbl_cell.font = T["leaf"]
			row_fill = F["white"]
			border_style = B["row"]
			ws.row_dimensions[current_row].height = 18.5

		lbl_cell.fill = row_fill
		lbl_cell.border = border_style

		for c_idx, col in enumerate(columns, start=2):
			ckey = col["key"]
			col_letter = get_column_letter(c_idx)
			val = float(values.get(ckey, 0.0) or 0.0)
			cell = ws.cell(row=current_row, column=c_idx)

			if col.get("is_total"):
				_write_horizontal_total_formula(current_row, c_idx, val)
			elif account_key == "__TOTAL_INCOME__" and section_root_rows["Income"]:
				cell.value = "=" + "+".join(f"{col_letter}{r}" for r in section_root_rows["Income"])
			elif account_key == "__TOTAL_EXPENSE__" and section_root_rows["Expense"]:
				cell.value = "=" + "+".join(f"{col_letter}{r}" for r in section_root_rows["Expense"])
			elif account_key == "__NET_PROFIT__" and "__TOTAL_INCOME__" in special_row_map and "__TOTAL_EXPENSE__" in special_row_map:
				cell.value = f"={col_letter}{special_row_map['__TOTAL_INCOME__']}-{col_letter}{special_row_map['__TOTAL_EXPENSE__']}"
			elif account_key == "__TOTAL_ASSETS__" and section_root_rows["Asset"]:
				cell.value = "=" + "+".join(f"{col_letter}{r}" for r in section_root_rows["Asset"])
			elif account_key == "__TOTAL_LIABILITIES__" and section_root_rows["Liability"]:
				cell.value = "=" + "+".join(f"{col_letter}{r}" for r in section_root_rows["Liability"])
			elif account_key == "__TOTAL_EQUITY__" and section_root_rows["Equity"]:
				cell.value = "=" + "+".join(f"{col_letter}{r}" for r in section_root_rows["Equity"])
			elif account_key == "__TOTAL_LIAB_EQUITY__":
				parts = []
				for sk in ("__TOTAL_LIABILITIES__", "__TOTAL_EQUITY__", "__PRIOR_FY_PL__", "__PROVISIONAL_PL__"):
					if sk in special_row_map:
						parts.append(f"{col_letter}{special_row_map[sk]}")
				cell.value = ("=" + "+".join(parts)) if parts else val
			elif account_key == "__BALANCE_VARIANCE__" and "__TOTAL_ASSETS__" in special_row_map and "__TOTAL_LIAB_EQUITY__" in special_row_map:
				cell.value = f"={col_letter}{special_row_map['__TOTAL_ASSETS__']}-{col_letter}{special_row_map['__TOTAL_LIAB_EQUITY__']}"
			else:
				cell.value = val

			cell.number_format = num_currency_fmt
			cell.alignment = Alignment(horizontal="right", vertical="center")
			cell.border = border_style
			cell.fill = (
				F["total_col"]
				if (col.get("is_total") and rtype in ("group", "account", "metric"))
				else row_fill
			)

			if rtype == "check":
				cell.font = T["warn"] if abs(val) >= 0.005 else T["ok"]
			elif rtype == "grand_total":
				cell.font = T["neg_bold"] if val < -0.005 else T["grand"]
			elif rtype in ("subtotal", "metric", "group"):
				cell.font = T["neg_bold"] if val < -0.005 else (T["metric"] if rtype == "metric" else T["subtotal"])
			else:
				cell.font = T["neg"] if val < -0.005 else T["leaf"]

		# Vertical analysis column styling & deferred formula binding
		pct_cell = ws.cell(row=current_row, column=pct_col_idx)
		pct_cell.alignment = Alignment(horizontal="right", vertical="center")
		pct_cell.border = border_style
		pct_cell.fill = row_fill if rtype in ("grand_total", "subtotal", "check") else F["pct_col"]
		if rtype == "check":
			pct_cell.value = ""
			pct_cell.font = T["pct"]
		else:
			pct_cell.number_format = num_pct_fmt
			pct_cell.font = T["pct_bold"] if rtype in ("grand_total", "subtotal", "metric", "group") else T["pct"]
			pct_target_rows.append((current_row, rtype))

		current_row += 1

	# Populate live =IFERROR(agg_col/base_row, 0) vertical analysis formulas
	base_key = "__TOTAL_INCOME__" if is_pnl else "__TOTAL_ASSETS__"
	base_row_idx = special_row_map.get(base_key)
	for r_idx, _rt in pct_target_rows:
		cell = ws.cell(row=r_idx, column=pct_col_idx)
		if base_row_idx:
			cell.value = f"=IFERROR({agg_col_letter}{r_idx}/${agg_col_letter}${base_row_idx},0)"
		else:
			cell.value = 0.0

	# Executive Key Ratios Schedule below statement (included on single-sheet export; Sheet 1 covers this in packages)
	if include_summary_box:
		current_row += 1
		ws.row_dimensions[current_row].height = 21
		ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=2)
		ws.cell(row=current_row, column=1, value="EXECUTIVE SUMMARY & KEY RATIOS").font = T["section"]
		for c in range(1, 3):
			ws.cell(row=current_row, column=c).border = B["section"]
			ws.cell(row=current_row, column=c).fill = F["section"]
		current_row += 1

		ratio_start_row = current_row
		if is_pnl:
			inc_r = special_row_map.get("__TOTAL_INCOME__")
			gp_r = special_row_map.get("__GROSS_PROFIT__")
			np_r = special_row_map.get("__NET_PROFIT__")
			ratio_items = [
				("Net Revenue", f"={agg_col_letter}{inc_r}" if inc_r else float(kpis.get("net_revenue") or 0.0), num_currency_fmt),
				("Cost of Goods Sold (COGS)", float(kpis.get("cogs") or 0.0), num_currency_fmt),
				("Gross Profit", f"={agg_col_letter}{gp_r}" if gp_r else float(kpis.get("gross_profit") or 0.0), num_currency_fmt),
				("Gross Margin %", f"=IFERROR(B{ratio_start_row + 2}/B{ratio_start_row},0)", num_pct_fmt),
				("Operating Expenses", float(kpis.get("operating_expenses") or 0.0), num_currency_fmt),
				("Net Profit / (Loss)", f"={agg_col_letter}{np_r}" if np_r else float(kpis.get("net_profit") or 0.0), num_currency_fmt),
				("Net Profit Margin %", f"=IFERROR(B{ratio_start_row + 5}/B{ratio_start_row},0)", num_pct_fmt),
			]
		else:
			ast_r = special_row_map.get("__TOTAL_ASSETS__")
			liab_r = special_row_map.get("__TOTAL_LIABILITIES__")
			var_r = special_row_map.get("__BALANCE_VARIANCE__")
			ratio_items = [
				("Total Assets", f"={agg_col_letter}{ast_r}" if ast_r else float(kpis.get("total_assets") or 0.0), num_currency_fmt),
				("Cash & Bank Balances", float(kpis.get("cash_and_bank") or 0.0), num_currency_fmt),
				("Inventory / Stock Assets", float(kpis.get("inventory_assets") or 0.0), num_currency_fmt),
				("Total Liabilities", f"={agg_col_letter}{liab_r}" if liab_r else float(kpis.get("total_liabilities") or 0.0), num_currency_fmt),
				("Total Equity & Provisional P&L", float(kpis.get("total_equity") or 0.0) + float(kpis.get("provisional_pl") or 0.0), num_currency_fmt),
				("Debt-to-Asset Ratio %", f"=IFERROR(B{ratio_start_row + 3}/B{ratio_start_row},0)", num_pct_fmt),
				("Accounting Equation Variance", f"={agg_col_letter}{var_r}" if var_r else float(kpis.get("balance_variance") or 0.0), num_currency_fmt),
			]

		for idx, (label, val, fmt) in enumerate(ratio_items):
			is_last = idx == len(ratio_items) - 1
			ws.row_dimensions[current_row].height = 19
			k_lbl = ws.cell(row=current_row, column=1, value=label)
			k_lbl.font = T["subtotal"] if is_last else T["leaf"]
			k_lbl.border = B["grand"] if is_last else B["row"]
			k_lbl.alignment = Alignment(horizontal="left", vertical="center")
			k_val = ws.cell(row=current_row, column=2, value=val)
			k_val.number_format = fmt
			k_val.font = T["subtotal"] if is_last else T["group"]
			k_val.border = B["grand"] if is_last else B["row"]
			k_val.alignment = Alignment(horizontal="right", vertical="center")
			current_row += 1

	# Formal CPA Sign-Off Block
	current_row += 2
	ws.row_dimensions[current_row].height = 24
	sig_row = current_row
	ws.cell(row=sig_row, column=1).border = B["sig"]
	if total_cols >= 3:
		ws.cell(row=sig_row, column=3).border = B["sig"]
	if total_cols >= 5:
		ws.cell(row=sig_row, column=5).border = B["sig"]

	lbl_row = sig_row + 1
	ws.row_dimensions[lbl_row].height = 16
	ws.cell(row=lbl_row, column=1, value="Prepared By (Chief Accountant)").font = T["muted"]
	if total_cols >= 3:
		ws.cell(row=lbl_row, column=3, value="Reviewed By (Finance Controller)").font = T["muted"]
	if total_cols >= 5:
		ws.cell(row=lbl_row, column=5, value="Approved By (Managing Director)").font = T["muted"]

	# Generous Column Widths (zero ### truncation and zero account label clipping)
	ws.column_dimensions["A"].width = 50
	for c_idx in range(2, 2 + len(columns)):
		col_letter = get_column_letter(c_idx)
		hdr_len = len(str(ws.cell(row=header_row, column=c_idx).value or ""))
		min_w = 22 if (total_col_idx and c_idx == total_col_idx) else 18
		ws.column_dimensions[col_letter].width = max(min_w, min(hdr_len + 4, 26))
	ws.column_dimensions[get_column_letter(pct_col_idx)].width = 13

	ws.freeze_panes = f"B{header_row + 1}"
	ws.views.sheetView[0].showGridLines = True
	ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
	ws.page_setup.paperSize = ws.PAPERSIZE_A4
	ws.sheet_properties.pageSetUpPr.fitToPage = True
	ws.page_setup.fitToWidth = 1
	ws.page_setup.fitToHeight = 0
	ws.print_title_rows = f"1:{header_row}"

	return {
		"agg_col_letter": agg_col_letter,
		"special_row_map": special_row_map,
		"header_row": header_row,
	}


def _write_executive_summary_sheet(
	ws: Any,
	pnl_data: dict[str, Any],
	bs_data: dict[str, Any],
	pnl_refs: dict[str, Any],
	bs_refs: dict[str, Any],
) -> None:
	"""Build a boardroom Executive Summary cover sheet with cross-sheet formulas and native charts."""
	pal = _build_palette()
	F = pal["fills"]
	T = pal["fonts"]
	B = pal["borders"]
	num_currency_fmt = pal["formats"]["currency"]
	num_pct_fmt = pal["formats"]["pct"]

	ws.sheet_properties.tabColor = "0F2942"
	meta = pnl_data.get("meta") or {}
	bs_meta = bs_data.get("meta") or {}
	pnl_k = pnl_data.get("kpis") or {}
	bs_k = bs_data.get("kpis") or {}

	company = sanitize_excel_text(meta.get("company") or "Jahan Kodak")
	currency = (meta.get("currency") or "AFN").strip() or "AFN"
	from_date = meta.get("from_date") or ""
	to_date = meta.get("to_date") or ""
	branch_scope = sanitize_excel_text(meta.get("branch_scope_label") or "All Branches")
	generated_by = sanitize_excel_text(meta.get("generated_by_name") or meta.get("generated_by") or "")
	generated_at = meta.get("generated_at") or ""

	total_cols = 8
	last_col_letter = get_column_letter(total_cols)

	# Row 1: Deep Navy Cover Banner
	ws.merge_cells(f"A1:{last_col_letter}1")
	ws["A1"].value = f"  {company.upper()} — EXECUTIVE FINANCIAL STATEMENTS PACKAGE"
	ws["A1"].font = T["banner_title"]
	ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[1].height = 32
	for c in range(1, total_cols + 1):
		ws.cell(row=1, column=c).fill = F["navy"]

	# Row 2: Subtitle
	ws.merge_cells(f"A2:{last_col_letter}2")
	ws["A2"].value = f"  Profit & Loss ({from_date} to {to_date})  &  Balance Sheet (As of {bs_meta.get('to_date') or to_date})  |  Currency: {currency}"
	ws["A2"].font = T["banner_sub"]
	ws["A2"].alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[2].height = 20
	for c in range(1, total_cols + 1):
		cell = ws.cell(row=2, column=c)
		cell.fill = F["sub_banner"]
		cell.border = B["banner_bottom"]

	ws.row_dimensions[3].height = 7

	# Rows 4-5: Package Metadata
	ws.row_dimensions[4].height = 17
	ws.row_dimensions[5].height = 17
	ws.merge_cells("A4:D4")
	ws["A4"].value = f"Entity:  {company}    |    Scope:  {branch_scope}"
	ws["A4"].font = T["meta_val"]
	ws.merge_cells("E4:H4")
	ws["E4"].value = f"Reporting Currency:  {currency}"
	ws["E4"].font = T["meta_val"]
	ws["E4"].alignment = Alignment(horizontal="right", vertical="center")

	ws.merge_cells("A5:D5")
	ws["A5"].value = "Contents:  1. Executive Summary   •   2. Profit & Loss   •   3. Balance Sheet"
	ws["A5"].font = T["meta_reg"]
	ws.merge_cells("E5:H5")
	ws["E5"].value = f"Prepared:  {generated_by} ({generated_at})"
	ws["E5"].font = T["meta_reg"]
	ws["E5"].alignment = Alignment(horizontal="right", vertical="center")

	ws.row_dimensions[6].height = 10

	# Side-by-side Live Cross-Sheet Summary Cards (Rows 7..14)
	ws.row_dimensions[7].height = 22
	ws.merge_cells("A7:C7")
	ws["A7"].value = "INCOME STATEMENT HIGHLIGHTS (LIVE LINKED)"
	ws["A7"].font = T["section"]
	for c in range(1, 4):
		ws.cell(row=7, column=c).fill = F["section"]
		ws.cell(row=7, column=c).border = B["card_top"]

	ws.merge_cells("E7:H7")
	ws["E7"].value = "BALANCE SHEET & SOLVENCY HIGHLIGHTS (LIVE LINKED)"
	ws["E7"].font = T["section"]
	for c in range(5, 9):
		ws.cell(row=7, column=c).fill = F["section"]
		ws.cell(row=7, column=c).border = B["card_top"]

	p_col = pnl_refs["agg_col_letter"]
	p_map = pnl_refs["special_row_map"]
	b_col = bs_refs["agg_col_letter"]
	b_map = bs_refs["special_row_map"]

	def _ref(sheet_name: str, col_l: str, row_num: int | None, fallback: float) -> Any:
		if row_num:
			return f"='{sheet_name}'!{col_l}{row_num}"
		return fallback

	pnl_summary = [
		("Net Revenue", _ref("Profit & Loss", p_col, p_map.get("__TOTAL_INCOME__"), float(pnl_k.get("net_revenue") or 0.0)), num_currency_fmt, False),
		("Cost of Goods Sold (COGS)", float(pnl_k.get("cogs") or 0.0), num_currency_fmt, False),
		("Gross Profit", _ref("Profit & Loss", p_col, p_map.get("__GROSS_PROFIT__"), float(pnl_k.get("gross_profit") or 0.0)), num_currency_fmt, True),
		("Gross Margin %", "=IFERROR(C10/C8,0)", num_pct_fmt, False),
		("Total Expenses", _ref("Profit & Loss", p_col, p_map.get("__TOTAL_EXPENSE__"), float(pnl_k.get("total_expenses") or 0.0)), num_currency_fmt, False),
		("Net Profit / (Loss)", _ref("Profit & Loss", p_col, p_map.get("__NET_PROFIT__"), float(pnl_k.get("net_profit") or 0.0)), num_currency_fmt, True),
		("Net Profit Margin %", "=IFERROR(C13/C8,0)", num_pct_fmt, False),
	]

	bs_summary = [
		("Total Assets", _ref("Balance Sheet", b_col, b_map.get("__TOTAL_ASSETS__"), float(bs_k.get("total_assets") or 0.0)), num_currency_fmt, True),
		("Cash & Bank Balances", float(bs_k.get("cash_and_bank") or 0.0), num_currency_fmt, False),
		("Inventory / Stock Assets", float(bs_k.get("inventory_assets") or 0.0), num_currency_fmt, False),
		("Total Liabilities", _ref("Balance Sheet", b_col, b_map.get("__TOTAL_LIABILITIES__"), float(bs_k.get("total_liabilities") or 0.0)), num_currency_fmt, False),
		("Total Liab., Equity & Profit", _ref("Balance Sheet", b_col, b_map.get("__TOTAL_LIAB_EQUITY__"), float(bs_k.get("total_liab_and_equity") or 0.0)), num_currency_fmt, True),
		("Debt-to-Asset Ratio %", "=IFERROR(H11/H8,0)", num_pct_fmt, False),
		("Equation Variance", _ref("Balance Sheet", b_col, b_map.get("__BALANCE_VARIANCE__"), float(bs_k.get("balance_variance") or 0.0)), num_currency_fmt, True),
	]

	for i in range(7):
		r_idx = 8 + i
		ws.row_dimensions[r_idx].height = 20

		# Left block: A-B merged label, C value
		p_lbl, p_val, p_fmt, p_bold = pnl_summary[i]
		ws.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=2)
		lc = ws.cell(row=r_idx, column=1, value=p_lbl)
		lc.font = T["subtotal"] if p_bold else T["leaf"]
		lc.alignment = Alignment(horizontal="left", vertical="center")
		vc = ws.cell(row=r_idx, column=3, value=p_val)
		vc.number_format = p_fmt
		vc.font = T["grand"] if i == 5 else (T["group"] if p_bold else T["leaf"])
		vc.alignment = Alignment(horizontal="right", vertical="center")
		bdr = B["grand"] if i == 5 else B["row"]
		fl = F["subtotal"] if p_bold else F["white"]
		for c in (1, 2, 3):
			ws.cell(row=r_idx, column=c).border = bdr
			ws.cell(row=r_idx, column=c).fill = fl

		# Right block: E-G merged label, H value
		b_lbl, b_val, b_fmt, b_bold = bs_summary[i]
		ws.merge_cells(start_row=r_idx, start_column=5, end_row=r_idx, end_column=7)
		rlc = ws.cell(row=r_idx, column=5, value=b_lbl)
		rlc.font = T["subtotal"] if b_bold else T["leaf"]
		rlc.alignment = Alignment(horizontal="left", vertical="center")
		rvc = ws.cell(row=r_idx, column=8, value=b_val)
		rvc.number_format = b_fmt
		is_var_row = i == 6
		if is_var_row:
			balanced = bool(bs_k.get("is_balanced", True))
			rvc.font = T["ok"] if balanced else T["warn"]
			rlc.font = T["ok"] if balanced else T["warn"]
			r_fl = F["check_ok"] if balanced else F["check_warn"]
			r_bdr = B["subtotal"]
		else:
			rvc.font = T["grand"] if i in (0, 4) else (T["group"] if b_bold else T["leaf"])
			r_fl = F["subtotal"] if b_bold else F["white"]
			r_bdr = B["grand"] if i == 4 else B["row"]
		for c in (5, 6, 7, 8):
			ws.cell(row=r_idx, column=c).border = r_bdr
			ws.cell(row=r_idx, column=c).fill = r_fl

	# Branch Comparative Performance Matrix (Row 16+)
	ws.row_dimensions[15].height = 12
	tbl_title_row = 16
	ws.row_dimensions[tbl_title_row].height = 22
	ws.merge_cells(f"A{tbl_title_row}:{last_col_letter}{tbl_title_row}")
	ws.cell(row=tbl_title_row, column=1, value="BRANCH COMPARATIVE FINANCIAL PERFORMANCE & POSITION").font = T["section"]
	for c in range(1, total_cols + 1):
		ws.cell(row=tbl_title_row, column=c).fill = F["section"]
		ws.cell(row=tbl_title_row, column=c).border = B["card_top"]

	hdr_row = tbl_title_row + 1
	ws.row_dimensions[hdr_row].height = 24
	tbl_headers = [
		"Branch / Scope",
		f"Net Revenue ({currency})",
		"Total Expenses",
		"Net Profit / (Loss)",
		"Net Margin %",
		"Total Assets",
		"Total Liabilities",
		"Eq. Variance",
	]
	for idx, htxt in enumerate(tbl_headers, start=1):
		c = ws.cell(row=hdr_row, column=idx, value=htxt)
		c.font = T["header"]
		c.fill = F["header"]
		c.border = B["header"]
		c.alignment = Alignment(horizontal="left" if idx == 1 else "right", vertical="center", wrap_text=True)

	# Merge comparative branch rows cleanly from P&L & Balance Sheet charts/rows
	pnl_cols = [c for c in (pnl_data.get("columns") or []) if not c.get("is_total")]
	bs_cols = [c for c in (bs_data.get("columns") or []) if not c.get("is_total")]
	scope_keys: list[tuple[str, str]] = []
	seen_keys: set[str] = set()
	for col in pnl_cols + bs_cols:
		if col["key"] not in seen_keys:
			seen_keys.add(col["key"])
			scope_keys.append((col["key"], col.get("label") or col["key"]))

	def _row_vals(stmt: dict[str, Any], acc_key: str) -> dict[str, float]:
		for r in stmt.get("rows") or []:
			if r.get("account") == acc_key:
				return r.get("values") or {}
		return {}

	inc_v = _row_vals(pnl_data, "__TOTAL_INCOME__")
	exp_v = _row_vals(pnl_data, "__TOTAL_EXPENSE__")
	ast_v = _row_vals(bs_data, "__TOTAL_ASSETS__")
	liab_v = _row_vals(bs_data, "__TOTAL_LIABILITIES__")
	var_v = _row_vals(bs_data, "__BALANCE_VARIANCE__")

	data_start_row = hdr_row + 1
	cur_r = data_start_row
	for idx, (skey, slabel) in enumerate(scope_keys):
		ws.row_dimensions[cur_r].height = 19.5
		rev = float(inc_v.get(skey, 0.0) or 0.0)
		exp = float(exp_v.get(skey, 0.0) or 0.0)
		ast = float(ast_v.get(skey, 0.0) or 0.0)
		liab = float(liab_v.get(skey, 0.0) or 0.0)
		var = float(var_v.get(skey, 0.0) or 0.0)
		row_fl = F["zebra"] if idx % 2 == 1 else F["white"]

		vals = [
			(sanitize_excel_text(slabel), None, "left", T["group"]),
			(rev, num_currency_fmt, "right", T["leaf"]),
			(exp, num_currency_fmt, "right", T["leaf"]),
			(f"=B{cur_r}-C{cur_r}", num_currency_fmt, "right", T["neg_bold"] if (rev - exp) < -0.005 else T["group"]),
			(f"=IFERROR(D{cur_r}/B{cur_r},0)", num_pct_fmt, "right", T["pct_bold"]),
			(ast, num_currency_fmt, "right", T["leaf"]),
			(liab, num_currency_fmt, "right", T["leaf"]),
			(var, num_currency_fmt, "right", T["warn"] if abs(var) >= 0.005 else T["ok"]),
		]
		for c_i, (val, fmt, align, fnt) in enumerate(vals, start=1):
			cell = ws.cell(row=cur_r, column=c_i, value=val)
			if fmt:
				cell.number_format = fmt
			cell.font = fnt
			cell.fill = row_fl
			cell.border = B["row"]
			cell.alignment = Alignment(horizontal=align, vertical="center")
		cur_r += 1

	data_end_row = cur_r - 1

	# Consolidated Total Row on Branch Matrix
	if data_end_row >= data_start_row:
		ws.row_dimensions[cur_r].height = 22
		is_bs_period = (bs_meta.get("view_mode") or "comparative") == "period"
		tot_cells = [
			("Consolidated Total", None, "left"),
			(f"=SUM(B{data_start_row}:B{data_end_row})", num_currency_fmt, "right"),
			(f"=SUM(C{data_start_row}:C{data_end_row})", num_currency_fmt, "right"),
			(f"=B{cur_r}-C{cur_r}", num_currency_fmt, "right"),
			(f"=IFERROR(D{cur_r}/B{cur_r},0)", num_pct_fmt, "right"),
			(f"=F{data_end_row}" if is_bs_period else f"=SUM(F{data_start_row}:F{data_end_row})", num_currency_fmt, "right"),
			(f"=G{data_end_row}" if is_bs_period else f"=SUM(G{data_start_row}:G{data_end_row})", num_currency_fmt, "right"),
			(f"=H{data_end_row}" if is_bs_period else f"=SUM(H{data_start_row}:H{data_end_row})", num_currency_fmt, "right"),
		]
		for c_i, (val, fmt, align) in enumerate(tot_cells, start=1):
			cell = ws.cell(row=cur_r, column=c_i, value=val)
			if fmt:
				cell.number_format = fmt
			cell.font = T["grand"]
			cell.fill = F["grand"]
			cell.border = B["grand"]
			cell.alignment = Alignment(horizontal=align, vertical="center")

		# Embed Native Excel Charts cleanly below the table when branches exist
		chart_anchor_row = cur_r + 2
		if len(scope_keys) >= 1:
			# Chart 1: Profitability Comparison (Cols B, C, D)
			ch_pnl = BarChart()
			ch_pnl.type = "col"
			ch_pnl.grouping = "clustered"
			ch_pnl.title = f"Profitability Comparison ({currency})"
			ch_pnl.style = 10
			ch_pnl.y_axis.title = currency
			ch_pnl.y_axis.majorGridlines = None
			ch_pnl.x_axis.tickLblPos = "low"
			ch_pnl.legend.position = "b"
			ch_pnl.width = 15.8
			ch_pnl.height = 9.5
			data_ref = Reference(ws, min_col=2, max_col=4, min_row=hdr_row, max_row=data_end_row)
			cats_ref = Reference(ws, min_col=1, min_row=data_start_row, max_row=data_end_row)
			ch_pnl.add_data(data_ref, titles_from_data=True)
			ch_pnl.set_categories(cats_ref)
			pnl_colors = ["0F2942", "94A3B8", "047857"]
			for s_idx, s in enumerate(ch_pnl.series):
				if s_idx < len(pnl_colors):
					s.graphicalProperties.solidFill = pnl_colors[s_idx]
			ws.add_chart(ch_pnl, f"A{chart_anchor_row}")

			# Chart 2: Financial Position (Assets vs Liabilities, Cols F & G)
			ch_bs = BarChart()
			ch_bs.type = "col"
			ch_bs.grouping = "clustered"
			ch_bs.title = f"Financial Position: Assets vs. Liabilities ({currency})"
			ch_bs.style = 10
			ch_bs.y_axis.title = currency
			ch_bs.y_axis.majorGridlines = None
			ch_bs.x_axis.tickLblPos = "low"
			ch_bs.legend.position = "b"
			ch_bs.width = 14.4
			ch_bs.height = 9.5
			bs_data_ref = Reference(ws, min_col=6, max_col=7, min_row=hdr_row, max_row=data_end_row)
			ch_bs.add_data(bs_data_ref, titles_from_data=True)
			ch_bs.set_categories(cats_ref)
			bs_colors = ["1E3A5F", "B45309"]
			for s_idx, s in enumerate(ch_bs.series):
				if s_idx < len(bs_colors):
					s.graphicalProperties.solidFill = bs_colors[s_idx]
			ws.add_chart(ch_bs, f"E{chart_anchor_row}")

	# Crisp column widths (tuned so nothing truncates and charts align flush to A:H)
	col_widths = {
		"A": 25,
		"B": 19,
		"C": 19,
		"D": 19,
		"E": 15,
		"F": 19,
		"G": 19,
		"H": 19,
	}
	for col_l, w in col_widths.items():
		ws.column_dimensions[col_l].width = w

	ws.views.sheetView[0].showGridLines = True
	ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
	ws.page_setup.paperSize = ws.PAPERSIZE_A4
	ws.sheet_properties.pageSetUpPr.fitToPage = True
	ws.page_setup.fitToWidth = 1
	ws.page_setup.fitToHeight = 1


def build_statement_xlsx(report_data: dict[str, Any]) -> bytes:
	"""Generate a single-sheet CPA-grade Excel (.xlsx) workbook for P&L or Balance Sheet."""
	wb = Workbook()
	ws = wb.active
	statement = (report_data.get("meta") or {}).get("statement") or "profit_and_loss"
	ws.title = "Profit & Loss" if statement == "profit_and_loss" else "Balance Sheet"
	_write_statement_sheet(ws, report_data, include_summary_box=True)

	buffer = io.BytesIO()
	wb.save(buffer)
	return buffer.getvalue()


def build_financial_package_xlsx(pnl_data: dict[str, Any], bs_data: dict[str, Any]) -> bytes:
	"""Generate a 3-sheet CFO Financial Package (Executive Summary + Profit & Loss + Balance Sheet)."""
	wb = Workbook()
	ws_exec = wb.active
	ws_exec.title = "Executive Summary"

	ws_pnl = wb.create_sheet(title="Profit & Loss")
	pnl_refs = _write_statement_sheet(ws_pnl, pnl_data, include_summary_box=False)

	ws_bs = wb.create_sheet(title="Balance Sheet")
	bs_refs = _write_statement_sheet(ws_bs, bs_data, include_summary_box=False)

	_write_executive_summary_sheet(ws_exec, pnl_data, bs_data, pnl_refs, bs_refs)

	buffer = io.BytesIO()
	wb.save(buffer)
	return buffer.getvalue()
