import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import POSClosingEntry
import erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry as pce

from jahan_kodak.api.pos_consolidation import (
	CLOSING_BG_CONSOLIDATION_THRESHOLD,
	cancel_closing_entry_merge_logs_in_tx,
	consolidate_closing_entry_1to1_bg,
	consolidate_single_pos_invoice_in_tx,
	enqueue_1to1_consolidation_for_closing,
	ensure_opening_entry_closed_in_tx,
	get_unconsolidated_pos_invoices_for_closing,
	order_unconsolidated_invoices_for_closing as _order_unconsolidated_invoices_for_closing,
)


def auto_consolidate_pos_invoice(doc, method=None):
	"""
	Synchronously consolidates a submitted POS Invoice immediately upon submission,
	creating the corresponding Sales Invoice (with update_stock=1), Stock Ledger Entries (SLE),
	General Ledger Entries (GLE), and Payment Ledger Entries (PLE) in real-time inside the
	caller's transaction (no internal commit).
	"""
	if doc.docstatus != 1:
		return

	if getattr(frappe.flags, "skip_pos_auto_consolidation", False):
		return

	# Prevent re-entry / recursion if already consolidated or currently consolidating
	if doc.consolidated_invoice or getattr(frappe.flags, "in_pos_consolidation", False):
		return

	# Check DB to be 100% sure it's not already consolidated
	already_consolidated = frappe.db.get_value("POS Invoice", doc.name, "consolidated_invoice")
	if already_consolidated:
		return

	consolidate_single_pos_invoice_in_tx(
		doc.name,
		preserve_owner=True,
	)


@frappe.whitelist()
def get_pos_invoices_for_closing(start, end, pos_profile, user):
	"""
	Returns all submitted POS Invoices for the cashier/profile in the specified timeframe,
	including those already consolidated in real-time, so POS Closing Entry can accurately
	display pos_transactions, payment reconciliation, taxes, and expected cash amounts.
	"""
	data = frappe.db.sql(
		"""
		select
			name, timestamp(posting_date, posting_time) as "timestamp"
		from
			`tabPOS Invoice`
		where
			owner = %s and docstatus = 1 and pos_profile = %s
		order by
			timestamp
		""",
		(user, pos_profile),
		as_dict=1,
	)

	data = list(filter(lambda d: get_datetime(start) <= get_datetime(d.timestamp) <= get_datetime(end), data))
	data = [frappe.get_doc("POS Invoice", d.name).as_dict() for d in data]

	return data

# Monkey-patch ERPNext's internal get_pos_invoices so backend functions (like make_closing_entry_from_opening)
# and frontend RPC calls both receive all shift invoices for complete reconciliation calculations.
pce.get_pos_invoices = get_pos_invoices_for_closing


class CustomPOSClosingEntry(POSClosingEntry):
	def validate(self):
		super().validate()
		self.validate_no_duplicate_closing_entry(lock_opening=False)

	def before_submit(self):
		# Serialize concurrent closing submissions on the single POS Opening Entry row
		# (primary-key FOR UPDATE current read in MariaDB InnoDB) before docstatus=1 is written.
		self.validate_no_duplicate_closing_entry(lock_opening=True)

	def validate_no_duplicate_closing_entry(self, *, lock_opening: bool = False):
		"""Reject submitting/saving a second POS Closing Entry against the same Opening Entry.

		When ``lock_opening=True`` (called from ``before_submit``), acquires a primary-key
		``FOR UPDATE`` lock on ``tabPOS Opening Entry`` so two concurrent submissions cannot
		both read ``status = 'Open'`` from stale MVCC snapshots and both close the same shift.
		The duplicate-closing check on ``tabPOS Closing Entry`` intentionally omits ``FOR UPDATE``
		to avoid full-table lock scans and lock-order inversion with ``Document.load_doc_before_save()``.
		"""
		if not self.pos_opening_entry:
			return

		if lock_opening:
			rows = frappe.db.sql(
				"""
				SELECT name, docstatus, status, pos_closing_entry
				FROM `tabPOS Opening Entry`
				WHERE name = %s
				FOR UPDATE
				""",
				(self.pos_opening_entry,),
				as_dict=True,
			)
			if not rows:
				frappe.throw(
					_("POS Opening Entry {0} does not exist.").format(
						frappe.bold(self.pos_opening_entry)
					),
					title=_("Invalid Opening Entry"),
				)
			poe = rows[0]
			if cint(poe.docstatus) != 1:
				frappe.throw(
					_("Selected POS Opening Entry should be submitted."),
					title=_("Invalid Opening Entry"),
				)
			if poe.pos_closing_entry and poe.pos_closing_entry != self.name:
				frappe.throw(
					_("POS Opening Entry {0} is already closed by POS Closing Entry {1}.").format(
						frappe.bold(self.pos_opening_entry),
						frappe.bold(poe.pos_closing_entry),
					),
					title=_("Duplicate POS Closing Entry"),
				)
			if poe.status != "Open":
				frappe.throw(
					_("Selected POS Opening Entry should be open."),
					title=_("Invalid Opening Entry"),
				)

		existing_closing = frappe.db.sql(
			"""
			SELECT name
			FROM `tabPOS Closing Entry`
			WHERE pos_opening_entry = %s
				AND docstatus = 1
				AND name != %s
			LIMIT 1
			""",
			(self.pos_opening_entry, self.name or ""),
		)
		if existing_closing:
			frappe.throw(
				_("POS Opening Entry {0} is already referenced by submitted POS Closing Entry {1}.").format(
					frappe.bold(self.pos_opening_entry),
					frappe.bold(existing_closing[0][0]),
				),
				title=_("Duplicate POS Closing Entry"),
			)

	def validate_pos_invoices(self):
		invalid_rows = []
		for d in self.pos_transactions:
			invalid_row = {"idx": d.idx}
			pos_invoice = frappe.db.get_values(
				"POS Invoice",
				d.pos_invoice,
				["consolidated_invoice", "pos_profile", "docstatus", "owner"],
				as_dict=1,
			)[0]
			# Notice: We intentionally do NOT block invoices that have consolidated_invoice populated,
			# because under our real-time architecture, POS Invoices are consolidated immediately at checkout.
			if pos_invoice.pos_profile != self.pos_profile:
				invalid_row.setdefault("msg", []).append(
					_("POS Profile doesn't match {}").format(frappe.bold(self.pos_profile))
				)
			if pos_invoice.docstatus != 1:
				invalid_row.setdefault("msg", []).append(_("POS Invoice is not submitted"))
			if pos_invoice.owner != self.user:
				invalid_row.setdefault("msg", []).append(
					_("POS Invoice isn't created by user {}").format(frappe.bold(self.user))
				)

			if invalid_row.get("msg"):
				invalid_rows.append(invalid_row)

		if not invalid_rows:
			return

		error_list = []
		for row in invalid_rows:
			for msg in row.get("msg"):
				error_list.append(_("Row #{}: {}").format(row.get("idx"), msg))

		frappe.throw(error_list, title=_("Invalid POS Invoices"), as_list=True)

	def on_submit(self):
		unconsolidated_invoices = get_unconsolidated_pos_invoices_for_closing(self)

		if len(unconsolidated_invoices) >= CLOSING_BG_CONSOLIDATION_THRESHOLD:
			enqueue_1to1_consolidation_for_closing(self)
		else:
			if unconsolidated_invoices:
				for d in _order_unconsolidated_invoices_for_closing(unconsolidated_invoices):
					consolidate_single_pos_invoice_in_tx(
						d.pos_invoice,
						posting_date=self.posting_date,
						posting_time=self.posting_time,
						closing_entry=self,
						preserve_owner=True,
					)
			self.set_status(update=True, status="Submitted")
			self.db_set("error_message", "")

		# Close the linked POS Opening Entry immediately inside this submit transaction for
		# BOTH synchronous (<10) and background (>=10) closing paths so no duplicate Closing
		# Entry or stray POS Invoice can be submitted while background consolidation is Queued
		# or Failed. If submission rolls back, the Opening Entry remains Open atomically.
		ensure_opening_entry_closed_in_tx(self)

		if not getattr(frappe.flags, "is_syncing", False):
			frappe.publish_realtime(
				f"poe_{self.pos_opening_entry}_closed",
				self,
				docname=f"POS Opening Entry/{self.pos_opening_entry}",
				after_commit=True,
			)

	def on_cancel(self):
		"""Cancel linked submitted merge logs deterministically inside the caller's transaction.

		Credit Note merge logs are always cancelled before Sales Invoice merge logs via
		``cancel_closing_entry_merge_logs_in_tx()``. Neither this override nor its helper calls
		``frappe.db.commit()`` or ``frappe.db.rollback()``; the outer Frappe transaction owns
		atomicity so any failure rolls back completely without committing ``docstatus = 1``
		alongside ``status = "Cancelled"``.
		"""
		cancel_closing_entry_merge_logs_in_tx(self.name)

		if self.pos_opening_entry:
			self.update_opening_entry(for_cancel=True)

		self.set_status(update=True, status="Cancelled")
		self.db_set("error_message", "")

		if not getattr(frappe.flags, "is_syncing", False):
			frappe.publish_realtime(
				"closing_process_complete",
				user=frappe.session.user,
				after_commit=True,
			)

	@frappe.whitelist()
	def retry(self):
		"""Retry consolidation for a submitted POS Closing Entry in ``Failed`` status.

		Rejects non-submitted, cancelled, and non-Failed closing entries cleanly without
		mutating database state. Filters strictly to still-unconsolidated POS Invoices so
		real-time-consolidated invoices and invoices already committed by a prior partial
		background run are skipped safely.

		Transaction ownership:
		- ``>= 10`` remaining invoices: marks ``Queued``, clears ``error_message``, and
		  schedules the 1:1 RQ background worker with ``enqueue_after_commit=True`` (no
		  inner commit/rollback).
		- ``< 10`` remaining invoices: consolidates synchronously via
		  ``consolidate_single_pos_invoice_in_tx()`` inside the caller-owned transaction
		  (no inner commit/rollback); on error the outer transaction rolls back so the
		  closing entry remains cleanly in ``Failed`` status and the opening entry remains
		  unchanged.
		"""
		db_state = frappe.db.get_value(
			"POS Closing Entry",
			self.name,
			["docstatus", "status"],
			as_dict=True,
		)
		if not db_state:
			frappe.throw(
				_("POS Closing Entry {0} does not exist.").format(frappe.bold(self.name)),
				title=_("Retry Not Allowed"),
			)

		db_docstatus = cint(db_state.docstatus)
		db_status = db_state.status

		if db_docstatus == 2 or cint(self.docstatus) == 2:
			frappe.throw(
				_("Cannot retry a cancelled POS Closing Entry."),
				title=_("Retry Not Allowed"),
			)
		if db_docstatus != 1 or cint(self.docstatus) != 1:
			frappe.throw(
				_("Only submitted POS Closing Entries in Failed status can be retried."),
				title=_("Retry Not Allowed"),
			)
		if db_status != "Failed":
			frappe.throw(
				_("POS Closing Entry {0} is in {1} status. Only Failed closing entries can be retried.").format(
					frappe.bold(self.name),
					frappe.bold(db_status or ""),
				),
				title=_("Retry Not Allowed"),
			)

		# Reload authoritative DB state before reading pos_transactions / posting timestamps
		self.reload()

		unconsolidated_invoices = get_unconsolidated_pos_invoices_for_closing(self)

		if len(unconsolidated_invoices) >= CLOSING_BG_CONSOLIDATION_THRESHOLD:
			enqueue_1to1_consolidation_for_closing(self)
			ensure_opening_entry_closed_in_tx(self)
			return

		if unconsolidated_invoices:
			for d in _order_unconsolidated_invoices_for_closing(unconsolidated_invoices):
				consolidate_single_pos_invoice_in_tx(
					d.pos_invoice,
					posting_date=self.posting_date,
					posting_time=self.posting_time,
					closing_entry=self,
					preserve_owner=True,
				)

		self.set_status(update=True, status="Submitted")
		self.db_set("error_message", "")
		ensure_opening_entry_closed_in_tx(self)

		if not getattr(frappe.flags, "is_syncing", False):
			frappe.publish_realtime(
				"closing_process_complete",
				user=frappe.session.user,
				after_commit=True,
			)

	@frappe.whitelist()
	def get_payment_reconciliation_details(self):
		currency = frappe.get_cached_value("Company", self.company, "default_currency")
		html = super().get_payment_reconciliation_details()

		total_return = sum(
			flt(d.grand_total)
			for d in (self.pos_transactions or [])
			if cint(d.get("is_return")) or flt(d.grand_total) < 0
		)

		return_row_html = f"""\t\t\t\t\t\t\t\t\t<tr>
\t\t\t\t\t\t\t\t\t\t<td class="text-left font-bold">{_("Total Return")}</td>
\t\t\t\t\t\t\t\t\t\t<td class='text-right'> {frappe.utils.fmt_money(total_return, currency=currency)}</td>
\t\t\t\t\t\t\t\t\t</tr>
\t\t\t\t\t\t\t</tbody>"""

		return html.replace("\t\t\t\t\t\t\t</tbody>", return_row_html, 1)

