from __future__ import annotations

import io
import re
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_excel_text(value: Any) -> str:
	"""Sanitize untrusted text values against Excel/CSV formula injection."""
	if value is None:
		return ""
	text = str(value)
	if text and text[0] in _FORMULA_PREFIXES:
		return "'" + text
	return text


def build_export_filename(branch_label: str, from_date: str, to_date: str) -> str:
	"""Build a clean, filesystem-safe base filename (without .xlsx extension)."""
	safe_branch = re.sub(r"[^A-Za-z0-9_-]+", "_", (branch_label or "ALL_BRANCHES").strip()).strip("_")
	if not safe_branch:
		safe_branch = "ALL_BRANCHES"
	date_part = from_date if from_date == to_date else f"{from_date}_to_{to_date}"
	safe_date = re.sub(r"[^A-Za-z0-9_-]+", "_", date_part).strip("_")
	return f"JahanKodak_{safe_branch}_POS_Closing_Report_{safe_date}"


def build_closing_summary_xlsx(report_data: dict[str, Any]) -> bytes:
	"""Generate a clean, classic accountant-grade Excel (.xlsx) schedule for POS Closings."""
	meta = report_data.get("meta") or {}
	summary = report_data.get("summary") or {}
	rows = report_data.get("rows") or []

	currency = (meta.get("currency") or "AFN").strip() or "AFN"
	title = sanitize_excel_text(meta.get("report_title") or "JAHAN KODAK — POS CLOSING REPORT")
	from_date = meta.get("from_date") or ""
	to_date = meta.get("to_date") or ""
	date_display = from_date if from_date == to_date else f"{from_date} to {to_date}"
	branch_display = meta.get("branch_label") or "All Branches"
	status_display = meta.get("shift_status_label") or "All Shifts"
	generated_at = meta.get("generated_at") or ""
	generated_by = meta.get("generated_by_name") or meta.get("generated_by") or ""

	wb = Workbook()
	ws = wb.active
	ws.title = "Closing Summary"

	# Classic financial statement palette (crisp white paper, dark charcoal ink, subtle stone tints)
	white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
	header_fill = PatternFill(start_color="EEF2F6", end_color="EEF2F6", fill_type="solid")
	zebra_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
	total_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")

	font_family = "Calibri"
	title_font = Font(name=font_family, size=14, bold=True, color="111827")
	subtitle_font = Font(name=font_family, size=9.5, italic=True, color="4B5563")
	meta_label_font = Font(name=font_family, size=9.5, bold=True, color="6B7280")
	meta_value_font = Font(name=font_family, size=9.5, bold=True, color="111827")
	meta_value_regular_font = Font(name=font_family, size=9.5, bold=False, color="111827")
	header_font = Font(name=font_family, size=9.5, bold=True, color="111827")
	body_font = Font(name=font_family, size=10, color="111827")
	body_bold_font = Font(name=font_family, size=10, bold=True, color="111827")
	muted_font = Font(name=font_family, size=9.5, color="6B7280")
	note_italic_font = Font(name=font_family, size=9, italic=True, color="6B7280")
	return_font = Font(name=font_family, size=10, color="991B1B")
	closed_status_font = Font(name=font_family, size=9.5, bold=False, color="1F2937")
	open_status_font = Font(name=font_family, size=9.5, bold=True, color="92400E")
	total_font = Font(name=font_family, size=10, bold=True, color="111827")
	total_return_font = Font(name=font_family, size=10, bold=True, color="991B1B")
	net_total_font = Font(name=font_family, size=10.5, bold=True, color="111827")
	section_heading_font = Font(name=font_family, size=9.5, bold=True, color="1F2937")

	hairline_gray = Side(border_style="thin", color="E5E7EB")
	rule_muted = Side(border_style="thin", color="CBD5E1")
	rule_slate = Side(border_style="thin", color="64748B")
	rule_dark_thin = Side(border_style="thin", color="1F2937")
	rule_dark_medium = Side(border_style="medium", color="1F2937")
	rule_double = Side(border_style="double", color="111827")

	letterhead_border = Border(bottom=rule_dark_medium)
	header_border = Border(top=rule_slate, bottom=rule_dark_medium)
	row_border = Border(bottom=hairline_gray)
	total_border = Border(top=rule_dark_thin, bottom=rule_double)
	summary_header_border = Border(top=rule_slate, bottom=rule_dark_thin)
	summary_row_border = Border(bottom=hairline_gray)
	summary_net_border = Border(top=rule_dark_thin, bottom=rule_double)
	notes_header_border = Border(bottom=rule_muted)

	# Standard CPA accounting formats: comma grouping, parentheses for negatives, dash for zero
	num_int_fmt = '#,##0;(#,##0);"-"'
	num_currency_fmt = '#,##0.00;(#,##0.00);"-"'

	total_cols = 14
	last_col_letter = get_column_letter(total_cols)

	# Row 1: Crisp Financial Letterhead Title
	ws.merge_cells(f"A1:{last_col_letter}1")
	title_cell = ws["A1"]
	title_cell.value = title
	title_cell.font = title_font
	title_cell.fill = white_fill
	title_cell.alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[1].height = 26

	# Row 2: Formal Schedule Subtitle with Clean Bottom Rule
	ws.merge_cells(f"A2:{last_col_letter}2")
	sub_cell = ws["A2"]
	sub_cell.value = "Daily Point of Sale Opening & Closing Reconciliation Schedule"
	sub_cell.font = subtitle_font
	sub_cell.alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[2].height = 19
	for c in range(1, total_cols + 1):
		cell = ws.cell(row=2, column=c)
		cell.fill = white_fill
		cell.border = letterhead_border

	# Row 3: Visual Spacer
	ws.row_dimensions[3].height = 7

	# Rows 4-5: Clean Accounting Metadata Grid (tightly paired labels and values)
	meta_blocks = [
		(4, 1, 2, "Report Period:", meta_label_font, "left"),
		(4, 3, 5, sanitize_excel_text(date_display), meta_value_font, "left"),
		(4, 6, 6, "Branch:", meta_label_font, "right"),
		(4, 7, 9, sanitize_excel_text(branch_display), meta_value_font, "left"),
		(4, 12, 13, "Currency:", meta_label_font, "right"),
		(4, 14, 14, sanitize_excel_text(currency), meta_value_font, "right"),
		(5, 1, 2, "Shift Scope:", meta_label_font, "left"),
		(5, 3, 5, sanitize_excel_text(status_display), meta_value_regular_font, "left"),
		(5, 6, 6, "Prepared By:", meta_label_font, "right"),
		(5, 7, 9, sanitize_excel_text(generated_by), meta_value_regular_font, "left"),
		(5, 12, 13, "Prepared On:", meta_label_font, "right"),
		(5, 14, 14, sanitize_excel_text(generated_at), meta_value_regular_font, "right"),
	]
	ws.row_dimensions[4].height = 18
	ws.row_dimensions[5].height = 18
	for row_idx, c_start, c_end, text_val, font_style, h_align in meta_blocks:
		if c_end > c_start:
			ws.merge_cells(start_row=row_idx, start_column=c_start, end_row=row_idx, end_column=c_end)
		mc = ws.cell(row=row_idx, column=c_start, value=text_val)
		mc.font = font_style
		mc.alignment = Alignment(horizontal=h_align, vertical="center")
		for c in range(c_start, c_end + 1):
			ws.cell(row=row_idx, column=c).fill = white_fill

	# Row 6: Visual Spacer
	ws.row_dimensions[6].height = 10

	# Row 7: Ledger Column Headers
	header_row = 7
	start_data_row = 8
	has_rows = len(rows) > 0
	end_data_row = start_data_row + len(rows) - 1 if has_rows else start_data_row
	footer_row = end_data_row + 1

	headers = [
		"#",
		"Branch",
		"Cashier",
		"POS Profile",
		"POS Opening Entry",
		"Opening Time",
		"POS Closing Entry",
		"Closing Time",
		"Status",
		"Sales Invoices",
		"Return / Exch. Invoices",
		f"Total Sales ({currency})",
		f"Returns & Exch. ({currency})",
		f"Net Total ({currency})",
	]

	ws.row_dimensions[header_row].height = 28
	for col_idx, header_text in enumerate(headers, start=1):
		cell = ws.cell(row=header_row, column=col_idx, value=header_text)
		cell.font = header_font
		cell.fill = header_fill
		cell.border = header_border
		horizontal = "right" if col_idx >= 10 else ("center" if col_idx in (1, 9) else "left")
		cell.alignment = Alignment(horizontal=horizontal, vertical="center", wrap_text=True)

	col_widths = [max(len(h) + 3, 8) for h in headers]
	col_widths[0] = 5

	# Rows 8..N: Shift Ledger Detail Rows
	if has_rows:
		for idx, row in enumerate(rows, start=1):
			r = start_data_row + idx - 1
			ws.row_dimensions[r].height = 21
			row_fill = zebra_fill if idx % 2 == 0 else white_fill

			cashier_name = (row.get("cashier_name") or "").strip()
			cashier_id = (row.get("user") or "").strip()
			cashier_display = (
				f"{cashier_name} ({cashier_id})"
				if cashier_name and cashier_name.lower() != cashier_id.lower()
				else cashier_id
			)

			status_text = (row.get("shift_status") or "Closed").strip()
			closing_entry_text = row.get("pos_closing_entry") or "—"
			closing_time_text = row.get("closing_time") or "Open"
			branch_text = row.get("branch_id") or "—"

			sales_count = int(row.get("sales_invoice_count") or 0)
			return_count = int(row.get("return_exchange_count") or 0)
			total_sales = float(row.get("total_sales") or 0.0)
			total_return = float(row.get("total_return_exchange") or 0.0)

			values = [
				idx,
				sanitize_excel_text(branch_text),
				sanitize_excel_text(cashier_display),
				sanitize_excel_text(row.get("pos_profile") or ""),
				sanitize_excel_text(row.get("pos_opening_entry") or ""),
				sanitize_excel_text(row.get("opening_time") or ""),
				sanitize_excel_text(closing_entry_text),
				sanitize_excel_text(closing_time_text),
				sanitize_excel_text(status_text),
				sales_count,
				return_count,
				total_sales,
				total_return,
				f"=L{r}+M{r}",
			]

			for col_idx, val in enumerate(values, start=1):
				cell = ws.cell(row=r, column=col_idx, value=val)
				cell.fill = row_fill
				cell.border = row_border

				if col_idx == 1:
					cell.font = muted_font
					cell.alignment = Alignment(horizontal="center", vertical="center")
				elif col_idx == 9:
					cell.font = open_status_font if status_text == "Open" else closed_status_font
					cell.alignment = Alignment(horizontal="center", vertical="center")
				elif col_idx in (10, 11):
					cell.font = body_font
					cell.number_format = num_int_fmt
					cell.alignment = Alignment(horizontal="right", vertical="center")
				elif col_idx == 12:
					cell.font = body_font
					cell.number_format = num_currency_fmt
					cell.alignment = Alignment(horizontal="right", vertical="center")
				elif col_idx == 13:
					cell.font = return_font if total_return < 0 else body_font
					cell.number_format = num_currency_fmt
					cell.alignment = Alignment(horizontal="right", vertical="center")
				elif col_idx == 14:
					cell.font = body_bold_font
					cell.number_format = num_currency_fmt
					cell.alignment = Alignment(horizontal="right", vertical="center")
				else:
					cell.font = muted_font if (col_idx in (7, 8) and status_text == "Open") else body_font
					cell.alignment = Alignment(horizontal="left", vertical="center")

				if col_idx == 14:
					display_len = len(f"{total_sales + total_return:,.2f}") + 5
				elif col_idx in (12, 13):
					display_len = len(f"{abs(float(val)):,.2f}") + 6
				else:
					display_len = len(str(val)) + 3
				if display_len > col_widths[col_idx - 1]:
					col_widths[col_idx - 1] = display_len
	else:
		ws.merge_cells(f"A{start_data_row}:{last_col_letter}{start_data_row}")
		empty_cell = ws.cell(
			row=start_data_row,
			column=1,
			value="No POS openings or closings found for the selected branch and period.",
		)
		empty_cell.font = subtitle_font
		empty_cell.alignment = Alignment(horizontal="center", vertical="center")
		ws.row_dimensions[start_data_row].height = 28
		for c in range(1, total_cols + 1):
			ec = ws.cell(row=start_data_row, column=c)
			ec.fill = white_fill
			ec.border = row_border

	# Totals & Net Ledger Footer Row (classic thin top + double bottom accounting rule)
	ws.row_dimensions[footer_row].height = 25
	ws.merge_cells(f"A{footer_row}:I{footer_row}")
	footer_label_cell = ws.cell(row=footer_row, column=1, value="TOTALS & NET")
	footer_label_cell.font = total_font
	footer_label_cell.alignment = Alignment(horizontal="right", vertical="center")

	for c in range(1, 10):
		fc = ws.cell(row=footer_row, column=c)
		fc.fill = total_fill
		fc.border = total_border

	footer_cells = [
		(10, f"=SUM(J{start_data_row}:J{end_data_row})" if has_rows else 0, num_int_fmt, total_font),
		(11, f"=SUM(K{start_data_row}:K{end_data_row})" if has_rows else 0, num_int_fmt, total_font),
		(12, f"=SUM(L{start_data_row}:L{end_data_row})" if has_rows else 0.0, num_currency_fmt, total_font),
		(
			13,
			f"=SUM(M{start_data_row}:M{end_data_row})" if has_rows else 0.0,
			num_currency_fmt,
			total_return_font,
		),
		(14, f"=SUM(N{start_data_row}:N{end_data_row})" if has_rows else 0.0, num_currency_fmt, net_total_font),
	]

	for col_idx, val, num_fmt, font_style in footer_cells:
		c = ws.cell(row=footer_row, column=col_idx, value=val)
		c.font = font_style
		c.fill = total_fill
		c.border = total_border
		c.number_format = num_fmt
		c.alignment = Alignment(horizontal="right", vertical="center")

	# Breathing space before Period Reconciliation Summary & Sign-Off Block
	spacer_row = footer_row + 1
	ws.row_dimensions[spacer_row].height = 14

	summary_top = footer_row + 2

	# Right Side (J..N): Classic Period Reconciliation Schedule (live Excel formulas)
	ws.merge_cells(start_row=summary_top, start_column=10, end_row=summary_top, end_column=14)
	sum_hdr = ws.cell(row=summary_top, column=10, value="PERIOD RECONCILIATION SUMMARY")
	sum_hdr.font = section_heading_font
	sum_hdr.alignment = Alignment(horizontal="left", vertical="center")
	ws.row_dimensions[summary_top].height = 22
	for c in range(10, 15):
		sc = ws.cell(row=summary_top, column=c)
		sc.fill = header_fill
		sc.border = summary_header_border

	recon_lines = [
		(
			"Total Shifts Processed",
			f"=COUNTA(E{start_data_row}:E{end_data_row})" if has_rows else 0,
			num_int_fmt,
			body_font,
			body_font,
			white_fill,
			summary_row_border,
		),
		(
			"Total Sales Invoices",
			f"=J{footer_row}" if has_rows else 0,
			num_int_fmt,
			body_font,
			body_font,
			white_fill,
			summary_row_border,
		),
		(
			"Total Return / Exchange Invoices",
			f"=K{footer_row}" if has_rows else 0,
			num_int_fmt,
			body_font,
			body_font,
			white_fill,
			summary_row_border,
		),
		(
			f"Gross Sales ({currency})",
			f"=L{footer_row}" if has_rows else 0.0,
			num_currency_fmt,
			body_font,
			body_font,
			white_fill,
			summary_row_border,
		),
		(
			f"Less: Returns & Exchanges ({currency})",
			f"=M{footer_row}" if has_rows else 0.0,
			num_currency_fmt,
			body_font,
			return_font,
			white_fill,
			summary_row_border,
		),
		(
			f"Net Period Total ({currency})",
			f"=N{footer_row}" if has_rows else 0.0,
			num_currency_fmt,
			net_total_font,
			net_total_font,
			total_fill,
			summary_net_border,
		),
	]

	for offset, (lbl, formula_val, fmt, lbl_font, val_font, fill_style, bdr_style) in enumerate(
		recon_lines, start=1
	):
		r = summary_top + offset
		ws.row_dimensions[r].height = 23 if offset == len(recon_lines) else 20
		ws.merge_cells(start_row=r, start_column=10, end_row=r, end_column=12)
		ws.merge_cells(start_row=r, start_column=13, end_row=r, end_column=14)

		lc = ws.cell(row=r, column=10, value=lbl)
		lc.font = lbl_font
		lc.alignment = Alignment(horizontal="left", vertical="center")

		vc = ws.cell(row=r, column=13, value=formula_val)
		vc.font = val_font
		vc.number_format = fmt
		vc.alignment = Alignment(horizontal="right", vertical="center")

		for c in range(10, 15):
			cell = ws.cell(row=r, column=c)
			cell.fill = fill_style
			cell.border = bdr_style

	# Left Side (A..H): Audit Notes & Formal Sign-Off Block
	ws.merge_cells(start_row=summary_top, start_column=1, end_row=summary_top, end_column=8)
	notes_hdr = ws.cell(row=summary_top, column=1, value="NOTES & VERIFICATION")
	notes_hdr.font = section_heading_font
	notes_hdr.alignment = Alignment(horizontal="left", vertical="center")
	for c in range(1, 9):
		nc = ws.cell(row=summary_top, column=c)
		nc.fill = white_fill
		nc.border = notes_header_border

	closed_cnt = int(summary.get("closed_shifts") or 0)
	open_cnt = int(summary.get("open_shifts") or 0)

	ws.merge_cells(start_row=summary_top + 1, start_column=1, end_row=summary_top + 1, end_column=8)
	n1 = ws.cell(
		row=summary_top + 1,
		column=1,
		value=f"Shift Status Breakdown: {closed_cnt} Closed, {open_cnt} Open",
	)
	n1.font = body_font
	n1.alignment = Alignment(horizontal="left", vertical="center")

	ws.merge_cells(start_row=summary_top + 2, start_column=1, end_row=summary_top + 2, end_column=8)
	n2 = ws.cell(
		row=summary_top + 2,
		column=1,
		value="Basis: Net Total = Gross Sales + Returns & Exchanges (negative amounts shown in parentheses).",
	)
	n2.font = note_italic_font
	n2.alignment = Alignment(horizontal="left", vertical="center")

	sig_line_border = Border(bottom=rule_slate)

	ws.merge_cells(start_row=summary_top + 4, start_column=1, end_row=summary_top + 4, end_column=2)
	s1_lbl = ws.cell(row=summary_top + 4, column=1, value="Prepared By:")
	s1_lbl.font = meta_label_font
	s1_lbl.alignment = Alignment(horizontal="left", vertical="bottom")
	ws.merge_cells(start_row=summary_top + 4, start_column=3, end_row=summary_top + 4, end_column=4)
	for c in (3, 4):
		ws.cell(row=summary_top + 4, column=c).border = sig_line_border

	s2_lbl = ws.cell(row=summary_top + 4, column=6, value="Date:")
	s2_lbl.font = meta_label_font
	s2_lbl.alignment = Alignment(horizontal="right", vertical="bottom")
	ws.merge_cells(start_row=summary_top + 4, start_column=7, end_row=summary_top + 4, end_column=8)
	for c in (7, 8):
		ws.cell(row=summary_top + 4, column=c).border = sig_line_border

	ws.merge_cells(start_row=summary_top + 6, start_column=1, end_row=summary_top + 6, end_column=2)
	s3_lbl = ws.cell(row=summary_top + 6, column=1, value="Verified By:")
	s3_lbl.font = meta_label_font
	s3_lbl.alignment = Alignment(horizontal="left", vertical="bottom")
	ws.merge_cells(start_row=summary_top + 6, start_column=3, end_row=summary_top + 6, end_column=4)
	for c in (3, 4):
		ws.cell(row=summary_top + 6, column=c).border = sig_line_border

	s4_lbl = ws.cell(row=summary_top + 6, column=6, value="Signature:")
	s4_lbl.font = meta_label_font
	s4_lbl.alignment = Alignment(horizontal="right", vertical="bottom")
	ws.merge_cells(start_row=summary_top + 6, start_column=7, end_row=summary_top + 6, end_column=8)
	for c in (7, 8):
		ws.cell(row=summary_top + 6, column=c).border = sig_line_border

	# Ensure currency columns are wide enough for totals
	for col_idx, total_key in ((12, "total_sales"), (13, "total_return_exchange"), (14, "net_total")):
		total_str_len = len(f"{abs(float(summary.get(total_key) or 0.0)):,.2f}") + 6
		if total_str_len > col_widths[col_idx - 1]:
			col_widths[col_idx - 1] = total_str_len

	# Apply bounded, well-proportioned column widths
	max_col_widths = [6, 15, 32, 24, 28, 21, 28, 21, 11, 15, 19, 21, 23, 21]
	min_col_widths = [5, 10, 18, 16, 20, 19, 20, 19, 10, 13, 17, 18, 20, 18]
	for idx, width in enumerate(col_widths):
		clamped = max(min_col_widths[idx], min(width, max_col_widths[idx]))
		ws.column_dimensions[get_column_letter(idx + 1)].width = clamped

	# Sheet view, print & page setup (clean paper appearance — hide default screen gridlines too for crisp look!)
	ws.freeze_panes = f"A{start_data_row}"
	ws.views.sheetView[0].showGridLines = True
	ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
	ws.page_setup.paperSize = ws.PAPERSIZE_A4
	ws.page_margins.left = 0.4
	ws.page_margins.right = 0.4
	ws.page_margins.top = 0.5
	ws.page_margins.bottom = 0.5
	ws.sheet_properties.pageSetUpPr.fitToPage = True
	ws.page_setup.fitToWidth = 1
	ws.page_setup.fitToHeight = 0
	ws.print_title_rows = f"1:{header_row}"
	ws.print_options.gridLines = False

	buf = io.BytesIO()
	wb.save(buf)
	return buf.getvalue()
