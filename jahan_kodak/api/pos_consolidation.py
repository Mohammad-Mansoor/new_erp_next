"""Shared no-commit 1:1 POS Invoice consolidation helper (Phase 1C).

Used by:
- Local real-time ``auto_consolidate_pos_invoice()`` on ``POS Invoice.on_submit``
- Local ``CustomPOSClosingEntry.on_submit()`` fallback path for ``< 10`` unconsolidated invoices
- Sync v2 Cloud Stage 3 consolidation workers (via ``jk_sync.sync.consolidation``)

Guarantees:
- Never calls ``frappe.db.commit()`` or ``frappe.db.rollback()`` internally; caller owns
  the transaction (compatible with ``strict_sync_transaction(forbid_inner_commit=True)``,
  ``POS Exchange`` savepoints, and Frappe request transactions).
- Accounting B1: replays exact ``posting_date`` and ``posting_time`` onto the
  ``POS Invoice Merge Log`` (and therefore onto consolidated Credit Notes, while normal
  Sales Invoices preserve the POS Invoice's own ``posting_date``/``posting_time``).
- Accounting B2: always sets ``merge_log.company = pos_invoice.company``.
- Preserves the native cashier ``owner`` on the merge log, consolidated Sales Invoice /
  Credit Note, and generated ledger entries without corrupting active HTTP sessions.
- Idempotent under concurrent or repeated calls via ``FOR UPDATE`` on ``tabPOS Invoice``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
from typing import Any, Iterator

import frappe
from frappe import _
from frappe.utils import cint, get_time, getdate, nowdate, nowtime
from frappe.utils.background_jobs import enqueue, is_job_enqueued

from erpnext.accounts.doctype.pos_invoice_merge_log.pos_invoice_merge_log import (
	POSInvoiceMergeLog,
	check_scheduler_status,
)


@dataclass(frozen=True)
class ConsolidationResult:
	"""Result returned by ``consolidate_single_pos_invoice_in_tx``."""

	pos_invoice: str
	consolidated_invoice: str
	merge_log: str | None
	already_consolidated: bool
	posting_date: str | None
	posting_time: str | None


class _SyncPOSInvoiceMergeLog(POSInvoiceMergeLog):
	"""No-commit, permission-safe POS Invoice Merge Log subclass preserving ERPNext logic."""

	def get_new_sales_invoice(self):
		sales_invoice = super().get_new_sales_invoice()
		sales_invoice.flags.ignore_permissions = True
		if getattr(self.flags, "suppress_notifications", False):
			sales_invoice.flags.notifications = []
		if getattr(self.flags, "suppress_notify_update", False):
			sales_invoice.flags.notify_update = False
		return sales_invoice

	def update_pos_invoices(self, invoice_docs, sales_invoice="", credit_notes=None):
		for doc in invoice_docs:
			doc.load_from_db()
			inv = sales_invoice
			if doc.is_return and credit_notes:
				for key, value in credit_notes.items():
					if doc.name in value:
						inv = key
						break
			doc.flags.ignore_permissions = True
			if getattr(self.flags, "suppress_notifications", False):
				doc.flags.notifications = []
			if getattr(self.flags, "suppress_notify_update", False):
				doc.flags.notify_update = False
			doc.update({"consolidated_invoice": None if self.docstatus == 2 else inv})
			doc.set_status(update=True)
			doc.save()


@contextmanager
def _temporary_session_user(target_user: str | None) -> Iterator[None]:
	"""Temporarily switch session user for document ownership without wiping HTTP form_dict/sid.

	``frappe.set_user()`` resets ``frappe.local.form_dict`` and ``session.sid``, which breaks
	in-flight Desk HTTP requests if called inside a ``doc_event`` hook. This helper swaps only
	the user identity and permission caches and restores everything cleanly in ``finally``.
	"""
	current_user = getattr(frappe.session, "user", None)
	if not target_user or target_user == current_user or not frappe.db.exists("User", target_user):
		yield
		return

	prev_user = frappe.local.session.user
	prev_role_permissions = getattr(frappe.local, "role_permissions", None)
	prev_user_perms = getattr(frappe.local, "user_perms", None)
	prev_new_doc_templates = getattr(frappe.local, "new_doc_templates", None)

	frappe.local.session.user = target_user
	frappe.local.role_permissions = {}
	frappe.local.user_perms = None
	frappe.local.new_doc_templates = {}
	try:
		yield
	finally:
		frappe.local.session.user = prev_user
		frappe.local.role_permissions = prev_role_permissions if prev_role_permissions is not None else {}
		frappe.local.user_perms = prev_user_perms
		frappe.local.new_doc_templates = prev_new_doc_templates if prev_new_doc_templates is not None else {}


def _find_existing_merge_log(pos_invoice_name: str) -> frappe._dict | None:
	rows = frappe.db.sql(
		"""
		SELECT ml.name, ml.posting_date, ml.posting_time, ml.consolidated_invoice, ml.consolidated_credit_note
		FROM `tabPOS Invoice Reference` pir
		INNER JOIN `tabPOS Invoice Merge Log` ml ON ml.name = pir.parent
		WHERE pir.pos_invoice = %s
			AND pir.parenttype = 'POS Invoice Merge Log'
			AND ml.docstatus = 1
		ORDER BY ml.creation DESC
		LIMIT 1
		""",
		(pos_invoice_name,),
		as_dict=True,
	)
	return rows[0] if rows else None


def consolidate_single_pos_invoice_in_tx(
	pos_invoice_name: str,
	*,
	posting_date: Any = None,
	posting_time: Any = None,
	closing_entry: Any = None,
	owner: str | None = None,
	preserve_owner: bool = True,
	suppress_notifications: bool = False,
	suppress_notify_update: bool = False,
) -> ConsolidationResult:
	"""Consolidate a single submitted POS Invoice 1:1 inside the caller's open transaction.

	Does NOT commit or roll back the database transaction. Acquires a row lock (``FOR UPDATE``)
	on ``tabPOS Invoice`` to guarantee idempotency under duplicate or concurrent requests.
	"""
	rows = frappe.db.sql(
		"""
		SELECT
			name, docstatus, status, company, customer, posting_date, posting_time,
			grand_total, is_return, return_against, consolidated_invoice, owner
		FROM `tabPOS Invoice`
		WHERE name = %s
		FOR UPDATE
		""",
		(pos_invoice_name,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(_("POS Invoice {0} not found").format(frappe.bold(pos_invoice_name)))

	pos_inv = rows[0]

	# Idempotent short-circuit if already consolidated
	if pos_inv.consolidated_invoice:
		existing_ml = _find_existing_merge_log(pos_invoice_name)
		return ConsolidationResult(
			pos_invoice=pos_invoice_name,
			consolidated_invoice=pos_inv.consolidated_invoice,
			merge_log=existing_ml.name if existing_ml else None,
			already_consolidated=True,
			posting_date=str(existing_ml.posting_date) if existing_ml and existing_ml.posting_date else None,
			posting_time=str(existing_ml.posting_time) if existing_ml and existing_ml.posting_time else None,
		)

	if int(pos_inv.docstatus or 0) != 1:
		frappe.throw(_("POS Invoice {0} is not submitted yet").format(frappe.bold(pos_invoice_name)))

	if pos_inv.status == "Consolidated":
		frappe.throw(
			_("POS Invoice {0} is marked Consolidated but has no linked consolidated_invoice").format(
				frappe.bold(pos_invoice_name)
			)
		)

	# Accounting B1: exact posting_date / posting_time preservation
	if posting_date is not None:
		ml_posting_date = getdate(posting_date)
	elif closing_entry and closing_entry.get("posting_date"):
		ml_posting_date = getdate(closing_entry.get("posting_date"))
	else:
		ml_posting_date = getdate(nowdate())

	if posting_time is not None:
		ml_posting_time = get_time(posting_time)
	elif closing_entry and closing_entry.get("posting_time"):
		ml_posting_time = get_time(closing_entry.get("posting_time"))
	else:
		ml_posting_time = get_time(nowtime())

	# Determine native cashier owner
	target_owner = owner if owner is not None else (pos_inv.owner if preserve_owner else None)

	pos_invoice_row = {
		"pos_invoice": pos_inv.name,
		"posting_date": pos_inv.posting_date,
		"grand_total": pos_inv.grand_total,
		"customer": pos_inv.customer,
		"is_return": pos_inv.is_return,
	}

	prev_in_consolidation = getattr(frappe.flags, "in_pos_consolidation", False)
	frappe.flags.in_pos_consolidation = True
	try:
		with _temporary_session_user(target_owner):
			merge_log = _SyncPOSInvoiceMergeLog({"doctype": "POS Invoice Merge Log"})
			merge_log.posting_date = ml_posting_date
			merge_log.posting_time = ml_posting_time
			# Accounting B2: always match the POS Invoice's company explicitly
			merge_log.company = pos_inv.company
			merge_log.customer = pos_inv.customer
			merge_log.merge_invoices_based_on = "Customer"
			merge_log.pos_closing_entry = closing_entry.get("name") if closing_entry else None
			merge_log.set("pos_invoices", [pos_invoice_row])

			merge_log.flags.ignore_permissions = True
			merge_log.flags.suppress_notifications = suppress_notifications
			merge_log.flags.suppress_notify_update = suppress_notify_update
			if suppress_notifications:
				merge_log.flags.notifications = []
			if suppress_notify_update:
				merge_log.flags.notify_update = False

			merge_log.save(ignore_permissions=True)
			merge_log.submit()

		consolidated_name = (
			merge_log.consolidated_credit_note
			if int(pos_inv.is_return or 0) == 1
			else merge_log.consolidated_invoice
		)
		if not consolidated_name:
			consolidated_name = frappe.db.get_value("POS Invoice", pos_invoice_name, "consolidated_invoice") or ""

		return ConsolidationResult(
			pos_invoice=pos_invoice_name,
			consolidated_invoice=consolidated_name,
			merge_log=merge_log.name,
			already_consolidated=False,
			posting_date=str(merge_log.posting_date),
			posting_time=str(merge_log.posting_time),
		)
	except Exception:
		# Clear cached POS Invoice so in-place item mutations inside ERPNext's
		# merge_pos_invoice_into() cannot leak into subsequent attempts after rollback.
		frappe.clear_document_cache("POS Invoice", pos_invoice_name)
		raise
	finally:
		frappe.flags.in_pos_consolidation = prev_in_consolidation


def get_submitted_merge_logs_for_closing_entry(
	closing_entry_name: str,
	*,
	for_update: bool = False,
) -> list[str]:
	"""Return submitted POS Invoice Merge Logs for a closing entry in deterministic cancel order.

	Ordering guarantees Credit Note merge logs are always cancelled before Sales Invoice merge logs,
	regardless of ``creation`` timestamp ties or ordering:
	- Tier 0: Pure Credit Note merge logs (``consolidated_credit_note`` set, ``consolidated_invoice`` empty)
	- Tier 1: Legacy mixed merge logs (both ``consolidated_credit_note`` and ``consolidated_invoice`` set)
	- Tier 2: Pure Sales Invoice merge logs
	- Tie-breaker: ``creation DESC, name DESC``
	"""
	if not closing_entry_name:
		return []

	lock_clause = " FOR UPDATE" if for_update else ""
	rows = frappe.db.sql(
		f"""
		SELECT name
		FROM `tabPOS Invoice Merge Log`
		WHERE pos_closing_entry = %s
			AND docstatus = 1
		ORDER BY
			CASE
				WHEN IFNULL(consolidated_credit_note, '') != '' AND IFNULL(consolidated_invoice, '') = '' THEN 0
				WHEN IFNULL(consolidated_credit_note, '') != '' THEN 1
				ELSE 2
			END ASC,
			creation DESC,
			name DESC{lock_clause}
		""",
		(closing_entry_name,),
	)
	return [row[0] for row in rows]


def cancel_closing_entry_merge_logs_in_tx(closing_entry_name: str) -> list[str]:
	"""Cancel all submitted merge logs linked to a closing entry inside the caller's transaction.

	Does NOT call ``frappe.db.commit()`` or ``frappe.db.rollback()``. Preserves the full ERPNext
	``POS Invoice Merge Log`` and linked ``Sales Invoice`` / Credit Note cancellation lifecycle,
	ledger reversals, and back-link validation while delegating transaction atomicity to the outer
	Frappe transaction.
	"""
	merge_log_names = get_submitted_merge_logs_for_closing_entry(
		closing_entry_name,
		for_update=True,
	)
	cancelled: list[str] = []
	touched_pos_invoices: set[str] = set()

	try:
		for log_name in merge_log_names:
			merge_log = frappe.get_doc("POS Invoice Merge Log", log_name)
			if int(merge_log.docstatus or 0) != 1:
				continue

			for row in merge_log.get("pos_invoices") or []:
				if row.get("pos_invoice"):
					touched_pos_invoices.add(row.pos_invoice)

			merge_log.flags.ignore_permissions = True
			merge_log.cancel()
			cancelled.append(log_name)
	except Exception:
		# Clear cached POS Invoices so any in-memory state mutated prior to outer rollback
		# cannot leak into subsequent retry attempts.
		for pos_inv_name in touched_pos_invoices:
			frappe.clear_document_cache("POS Invoice", pos_inv_name)
		raise

	return cancelled


CLOSING_BG_CONSOLIDATION_THRESHOLD = 10
CLOSING_BG_JOB_TIMEOUT = 10000
_PENDING_CLOSING_JOB_ATTR = "_pending_pos_closing_merge_jobs"


def get_unconsolidated_pos_invoices_for_closing(closing_entry: Any) -> list[Any]:
	"""Return only ``pos_transactions`` rows whose POS Invoice is not yet consolidated in DB.

	Always reads fresh ``consolidated_invoice`` values from MariaDB so already-consolidated
	real-time POS Invoices and invoices committed by an earlier partial background run are
	skipped automatically.
	"""
	rows = list(closing_entry.get("pos_transactions") or [])
	if not rows:
		return []

	names = [row.pos_invoice for row in rows if row.get("pos_invoice")]
	if not names:
		return []

	db_rows = frappe.db.get_all(
		"POS Invoice",
		filters={"name": ["in", names]},
		fields=["name", "consolidated_invoice"],
	)
	consolidated_by_name = {r.name: r.consolidated_invoice for r in db_rows}

	return [
		row
		for row in rows
		if row.get("pos_invoice") and not consolidated_by_name.get(row.pos_invoice)
	]


def order_unconsolidated_invoices_for_closing(rows: list[Any]) -> list[Any]:
	"""Ensure sales consolidate before returns so ``return_against`` is always consolidated first."""
	if len(rows) <= 1:
		return list(rows)

	names = [d.pos_invoice for d in rows]
	meta_rows = frappe.db.get_all(
		"POS Invoice",
		filters={"name": ["in", names]},
		fields=["name", "is_return", "posting_date", "posting_time"],
	)
	meta_by_name = {r.name: r for r in meta_rows}

	def _sort_key(item):
		idx, row = item
		meta = meta_by_name.get(row.pos_invoice)
		is_ret = cint(meta.is_return) if meta else cint(row.get("is_return"))
		pdate = str(meta.posting_date) if meta and meta.posting_date else str(row.get("posting_date") or "")
		ptime = str(meta.posting_time) if meta and meta.posting_time else ""
		return (is_ret, pdate, ptime, idx)

	return [row for _idx, row in sorted(enumerate(rows), key=_sort_key)]


def _extract_closing_error_message(
	exc: Exception,
	new_messages: list[Any],
	pos_invoice_name: str | None = None,
) -> str:
	"""Build a concise, human-readable error message for ``POS Closing Entry.error_message``."""
	raw_msg: Any = None
	if new_messages:
		candidate = new_messages[-1]
		if isinstance(candidate, dict):
			raw_msg = candidate.get("message") or str(candidate)
		elif isinstance(candidate, str):
			try:
				parsed = json.loads(candidate)
				raw_msg = parsed.get("message") if isinstance(parsed, dict) else candidate
			except Exception:
				raw_msg = candidate
		else:
			raw_msg = str(candidate)

	if not raw_msg:
		raw_msg = str(exc) or exc.__class__.__name__

	if isinstance(raw_msg, list):
		raw_msg = json.dumps(raw_msg)
	else:
		raw_msg = str(raw_msg)

	if pos_invoice_name and pos_invoice_name not in raw_msg:
		raw_msg = f"POS Invoice {pos_invoice_name}: {raw_msg}"

	return raw_msg[:2000]


def _get_pending_closing_jobs() -> set[str]:
	pending = getattr(frappe.local, _PENDING_CLOSING_JOB_ATTR, None)
	if pending is None:
		pending = set()
		setattr(frappe.local, _PENDING_CLOSING_JOB_ATTR, pending)
	return pending


def enqueue_1to1_consolidation_for_closing(closing_entry: Any) -> bool:
	"""Enqueue the 1:1 background consolidation worker for a ``POS Closing Entry``.

	Preserves ERPNext's UX/job protocol (``check_scheduler_status()``, ``status = "Queued"``,
	``job_id = pos_invoice_merge::{name}``, duplicate-job guard, ``queue = "long"``,
	``timeout = 10000``) while fixing two Frappe v15 lifecycle hazards present in ERPNext's
	``enqueue_job()``:
	1. Uses ``enqueue_after_commit=True`` with ``now=False`` (never ``now=developer_mode``),
	   because Frappe's ``enqueue()`` short-circuits directly to ``frappe.call()`` when
	   ``now=True``, which would bypass ``enqueue_after_commit`` and execute before commit.
	2. Passes only ``closing_entry_name`` (not a pickled Document) so the worker reloads
	   authoritative committed state from MariaDB.

	Does NOT call ``frappe.db.commit()`` or ``frappe.db.rollback()``; the caller's request
	transaction owns committing ``status = "Queued"``, and Frappe's ``after_commit`` hook
	pushes the job to RQ only after that commit succeeds.

	Returns ``True`` if a new job was scheduled for enqueue, ``False`` if an active or
	already-scheduled job for this closing entry exists.
	"""
	check_scheduler_status()

	if isinstance(closing_entry, str):
		closing_entry = frappe.get_doc("POS Closing Entry", closing_entry)

	closing_entry_name = closing_entry.get("name")
	if not closing_entry_name:
		frappe.throw(_("POS Closing Entry name is required to enqueue background consolidation."))

	job_id = f"pos_invoice_merge::{closing_entry_name}"
	pending_jobs = _get_pending_closing_jobs()

	# Guard against duplicates both in Redis RQ (QUEUED/STARTED) and within the same
	# uncommitted transaction before after_commit pushes the callback to Redis.
	if is_job_enqueued(job_id) or job_id in pending_jobs:
		return False

	closing_entry.set_status(update=True, status="Queued")
	closing_entry.db_set("error_message", "")

	pending_jobs.add(job_id)

	def _clear_pending_job() -> None:
		pending_jobs.discard(job_id)

	enqueue(
		"jahan_kodak.api.pos_consolidation.consolidate_closing_entry_1to1_bg",
		closing_entry_name=closing_entry_name,
		queue="long",
		timeout=CLOSING_BG_JOB_TIMEOUT,
		event="processing_merge_logs",
		job_id=job_id,
		deduplicate=True,
		enqueue_after_commit=True,
		now=False,
	)

	# Register cleanup AFTER enqueue() so after_commit pushes the job to RQ first and then
	# releases the per-request guard; after_rollback clears the guard if the request aborts.
	frappe.db.after_commit.add(_clear_pending_job)
	frappe.db.after_rollback.add(_clear_pending_job)

	frappe.msgprint(_("POS Invoices will be consolidated in a background process"), alert=1)
	return True


def ensure_opening_entry_closed_in_tx(closing_entry: Any) -> bool:
	"""Idempotently ensure the linked ``POS Opening Entry`` is ``Closed`` for ``closing_entry``.

	Runs inside the caller's open transaction (no internal commit/rollback). Acquires a
	primary-key ``FOR UPDATE`` row lock on ``tabPOS Opening Entry`` so concurrent callers
	read the latest committed state (InnoDB current read).

	Behavior:
	- If already ``Closed`` and linked to ``closing_entry.name``: returns ``False`` without
	  performing a redundant ``save()``.
	- If already linked to a *different* ``POS Closing Entry``: raises ``ValidationError``
	  rather than silently overwriting or reopening.
	- Otherwise calls ``closing_entry.update_opening_entry()`` to link and close it, and
	  returns ``True``.
	- Never clears ``pos_closing_entry`` or reopens the Opening Entry.
	"""
	opening_name = closing_entry.get("pos_opening_entry")
	closing_name = closing_entry.get("name")
	if not opening_name or not closing_name:
		return False

	rows = frappe.db.sql(
		"""
		SELECT name, docstatus, status, pos_closing_entry
		FROM `tabPOS Opening Entry`
		WHERE name = %s
		FOR UPDATE
		""",
		(opening_name,),
		as_dict=True,
	)
	if not rows:
		frappe.throw(
			_("POS Opening Entry {0} does not exist.").format(frappe.bold(opening_name)),
			title=_("Invalid Opening Entry"),
		)

	poe = rows[0]
	if poe.pos_closing_entry and poe.pos_closing_entry != closing_name:
		frappe.throw(
			_("POS Opening Entry {0} is already closed by POS Closing Entry {1}.").format(
				frappe.bold(opening_name),
				frappe.bold(poe.pos_closing_entry),
			),
			title=_("Invalid Opening Entry"),
		)

	if poe.pos_closing_entry == closing_name and poe.status == "Closed":
		return False

	closing_entry.update_opening_entry()
	return True


def _mark_closing_entry_failed_in_worker(closing_entry_name: str, error_message: str) -> None:
	"""Persist ``Failed`` status and ``error_message`` in a fresh worker transaction.

	Executed ONLY after rolling back the failing invoice's transaction. Commits explicitly
	before the worker re-raises so Frappe RQ's ``execute_job()`` exception handler
	(``frappe.db.rollback()``) cannot discard the ``Failed`` status and diagnostic message.
	Leaves ``POS Opening Entry`` untouched (stays ``Closed`` while shift awaits retry/cancel).
	"""
	fresh_closing = frappe.get_doc("POS Closing Entry", closing_entry_name, for_update=True)
	if int(fresh_closing.docstatus or 0) == 1:
		fresh_closing.set_status(update=True, status="Failed")
		fresh_closing.db_set("error_message", error_message)

	if not getattr(frappe.flags, "is_syncing", False):
		frappe.publish_realtime(
			"closing_process_complete",
			user=frappe.session.user,
			after_commit=True,
		)
	frappe.db.commit()


def consolidate_closing_entry_1to1_bg(closing_entry_name: str) -> dict[str, Any]:
	"""RQ background worker for 1:1 POS Closing Entry consolidation (Option A: per-invoice tx).

	Transaction boundaries (explicitly owned by this worker, never hidden inside
	``consolidate_single_pos_invoice_in_tx()``):
	1. Reloads ``POS Closing Entry`` from MariaDB and aborts safely if ``docstatus != 1``.
	2. Identifies only unconsolidated POS Invoices and orders sales before returns.
	3. Processes each invoice in its own short transaction:
	   - Calls ``consolidate_single_pos_invoice_in_tx(..., preserve_owner=True)``.
	   - Commits immediately on success so stock/ledger locks are released per invoice.
	   - On failure: rolls back ONLY the current invoice, marks ``POS Closing Entry`` as
	     ``Failed`` with a useful ``error_message`` in a clean transaction, commits that
	     failure state, publishes ``closing_process_complete``, and re-raises.
	     Previously committed invoices remain valid and consolidated; subsequent ``retry()``
	     skips them automatically.
	4. After all remaining invoices succeed, runs one finalization transaction locking the
	   closing entry (re-verifying ``docstatus == 1``), setting ``status = "Submitted"``,
	   clearing ``error_message``, idempotently verifying ``POS Opening Entry`` is closed
	   via ``ensure_opening_entry_closed_in_tx()``, publishing ``closing_process_complete``,
	   and committing.
	"""
	closing_doc = frappe.get_doc("POS Closing Entry", closing_entry_name)
	if int(closing_doc.docstatus or 0) != 1:
		return {
			"closing_entry": closing_entry_name,
			"status": "skipped",
			"reason": "not_submitted",
			"processed": [],
			"skipped": [],
		}

	posting_date = closing_doc.posting_date
	posting_time = closing_doc.posting_time
	closing_ref = frappe._dict(
		name=closing_doc.name,
		posting_date=posting_date,
		posting_time=posting_time,
	)

	unconsolidated_rows = get_unconsolidated_pos_invoices_for_closing(closing_doc)
	ordered_rows = order_unconsolidated_invoices_for_closing(unconsolidated_rows)

	processed_invoices: list[str] = []
	skipped_invoices: list[str] = []

	for row in ordered_rows:
		pos_inv_name = row.pos_invoice
		msg_log_start = len(frappe.message_log or [])
		try:
			result = consolidate_single_pos_invoice_in_tx(
				pos_inv_name,
				posting_date=posting_date,
				posting_time=posting_time,
				closing_entry=closing_ref,
				preserve_owner=True,
			)
			# Option A: commit each invoice in its own transaction to avoid holding
			# stock/accounting locks across the entire batch.
			frappe.db.commit()
			if result.already_consolidated:
				skipped_invoices.append(pos_inv_name)
			else:
				processed_invoices.append(pos_inv_name)
		except Exception as exc:
			# Roll back ONLY the failing invoice; earlier committed invoices remain intact.
			frappe.db.rollback()
			new_msgs = []
			if frappe.message_log and len(frappe.message_log) > msg_log_start:
				new_msgs = frappe.message_log[msg_log_start:]
				del frappe.message_log[msg_log_start:]

			error_message = _extract_closing_error_message(
				exc,
				new_msgs,
				pos_invoice_name=pos_inv_name,
			)
			_mark_closing_entry_failed_in_worker(closing_entry_name, error_message)
			raise

	# Finalization transaction: mark Closing Entry Submitted & verify Opening Entry is Closed
	msg_log_start = len(frappe.message_log or [])
	try:
		fresh_closing = frappe.get_doc("POS Closing Entry", closing_entry_name, for_update=True)
		if int(fresh_closing.docstatus or 0) != 1:
			frappe.db.rollback()
			return {
				"closing_entry": closing_entry_name,
				"status": "skipped",
				"reason": "cancelled_during_processing",
				"processed": processed_invoices,
				"skipped": skipped_invoices,
			}

		fresh_closing.set_status(update=True, status="Submitted")
		fresh_closing.db_set("error_message", "")
		ensure_opening_entry_closed_in_tx(fresh_closing)

		if not getattr(frappe.flags, "is_syncing", False):
			frappe.publish_realtime(
				"closing_process_complete",
				user=frappe.session.user,
				after_commit=True,
			)
		frappe.db.commit()
	except Exception as exc:
		frappe.db.rollback()
		new_msgs = []
		if frappe.message_log and len(frappe.message_log) > msg_log_start:
			new_msgs = frappe.message_log[msg_log_start:]
			del frappe.message_log[msg_log_start:]

		error_message = _extract_closing_error_message(exc, new_msgs)
		_mark_closing_entry_failed_in_worker(closing_entry_name, error_message)
		raise

	return {
		"closing_entry": closing_entry_name,
		"status": "Submitted",
		"processed": processed_invoices,
		"skipped": skipped_invoices,
	}


