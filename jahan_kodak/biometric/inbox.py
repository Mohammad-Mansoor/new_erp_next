# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Cloud HQ durable Attendance Sync Inbox service, Direct Push capture, and worker engine.

Step 3.2 responsibilities:
- Provide internal Cloud HQ service interfaces (NO HTTP endpoints in this step;
  wired to ``api.py`` in Step 3.3) for:
  1. Mode B durable Inbox ingestion (``ingest_inbox_event``, ``ingest_inbox_batch``).
  2. Mode A Direct Push two-phase durable capture + fenced synchronous processing
     (``capture_and_process_direct_event``, ``capture_and_process_direct_batch``).
  3. Background Cloud Inbox worker (``process_inbox_batch``) with expired-lease
     reclamation, ``FOR UPDATE SKIP LOCKED`` claiming, ``claim_token`` fencing
     with mandatory rollback on fence failure, exponential backoff retries, and
     Dead Letter escalation.
  4. Cloud stale-device health monitoring (``check_stale_devices``).
  5. Auditable System Manager Dead Letter recovery (``retry_failed_inbox_entries``).

Architectural invariants:
- Strictly Cloud (HQ) role ONLY (rejects ``Local Branch`` servers).
- Reuses Phase 1 ``auth.validate_branch_ownership()``, ``locks.*``,
  ``processor.process_punch_on_cloud()``, Step 3.1 ``transport.compute_next_retry_at()``,
  and Step 3.2 ``watermark.*`` without duplicating logic or modifying closed phases.
- Enforces lifetime ``event_id`` uniqueness and ``payload_hash`` integrity:
  identical duplicates return idempotently; conflicting payloads for an existing
  ``event_id`` are rejected with ``PAYLOAD_CONFLICT`` without overwriting history.
- Preserves D1 (accept punches from unregistered devices of authenticated branches;
  reject cross-branch devices with ``DEVICE_BRANCH_MISMATCH``).
- Never modifies ``Shift Type.last_sync_of_checkin`` (Phase 4 only).
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.auth import AttendanceAuthError, validate_branch_ownership
from jahan_kodak.biometric.constants import (
	INBOX_STATUS_DEAD_LETTER,
	INBOX_STATUS_FAILED,
	INBOX_STATUS_PROCESSED,
	INBOX_STATUS_PROCESSING,
	INBOX_STATUS_RECEIVED,
	INBOX_STATUS_RETRY,
	MAX_BATCH_EVENTS,
	PUNCH_STATUS_DUPLICATE,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_INACTIVE,
	PUNCH_STATUS_PROCESSED,
	PUNCH_STATUS_UNMAPPED,
	SERVER_ROLE_CLOUD,
	canonical_json_bytes,
	compute_payload_hash,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.locks import (
	claim_batch_with_lease,
	complete_leased_row,
	reclaim_expired_leases,
)
from jahan_kodak.biometric.processor import PunchProcessResult, process_punch_on_cloud
from jahan_kodak.biometric.transport import FAILURE_SERVER_ERROR, compute_next_retry_at
from jahan_kodak.biometric.watermark import (
	advance_cloud_watermark_from_processed_inbox,
	check_and_record_late_arrival,
)

DELIVERY_MODE_INBOX_DIRECT = "Direct to Cloud"
DELIVERY_MODE_INBOX_OUTBOX = "Local Queue Sync"
VALID_INBOX_DELIVERY_MODES = frozenset({DELIVERY_MODE_INBOX_DIRECT, DELIVERY_MODE_INBOX_OUTBOX})

RUN_TYPE_CLOUD_BATCH_RECEIVE = "Cloud Batch Receive"
RUN_TYPE_CLOUD_INBOX_PROCESS = "Cloud Inbox Process"

DEFAULT_INBOX_LEASE_SECONDS = 180
DEFAULT_INBOX_BATCH_SIZE = 100
DEFAULT_MAX_BATCHES_PER_RUN = 10
DEFAULT_WORKER_TIME_BUDGET_SECONDS = 50.0
MAX_DEAD_LETTER_RECOVERY_LIMIT = 250


@dataclass(frozen=True)
class NormalizedInboxEvent:
	"""Validated, canonicalized branch attendance event ready for durable Cloud Inbox storage."""

	event_id: str
	branch_id: str
	device_serial_number: str
	device_user_id: str
	punch_time: datetime
	punch_state_code: int
	verify_type_code: int
	branch_source_channel: str
	raw_payload: str
	canonical_dict: dict[str, Any]
	payload_json: str
	payload_hash: str
	device_name: str | None
	branch_name: str | None
	device_registered: bool
	warning: str | None = None


def _assert_cloud_sync_enabled(*, require_enabled: bool = True) -> Any:
	config = frappe.get_single("Attendance Sync Config")
	server_role = (getattr(config, "server_role", "") or "").strip()
	if server_role != SERVER_ROLE_CLOUD:
		frappe.throw(
			_("Cloud Attendance Inbox operations are permitted only when Server Role is '{0}' (current: '{1}').").format(
				SERVER_ROLE_CLOUD,
				server_role or "<unset>",
			),
			frappe.PermissionError,
		)
	if require_enabled and not cint(getattr(config, "enabled", 0)):
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	return config


def _assert_system_manager() -> str:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required for Cloud Inbox recovery operations."), frappe.PermissionError)
	if user == "Administrator":
		return user
	roles = set(frappe.get_roles(user))
	if "System Manager" not in roles:
		frappe.throw(
			_("Only System Manager may execute Cloud Inbox recovery operations."),
			frappe.PermissionError,
		)
	return user


def _is_duplicate_entry_error(exc: BaseException) -> bool:
	if isinstance(exc, (frappe.DuplicateEntryError, frappe.UniqueValidationError)):
		return True
	args = getattr(exc, "args", ())
	if args and args[0] == 1062:
		return True
	return "Duplicate entry" in str(exc)


def build_canonical_event_dict(
	*,
	branch_id: str,
	device_serial_number: str,
	device_user_id: str,
	punch_time: datetime | str,
	punch_state_code: int = 0,
	verify_type_code: int = 0,
	branch_source_channel: str = "LAN Pull",
	raw_payload: str | None = None,
) -> dict[str, Any]:
	"""Build the deterministic canonical event dictionary hashed into ``payload_hash``."""
	clean_bid = (branch_id or "").strip()
	clean_sn = (device_serial_number or "").strip()
	clean_pin = str(device_user_id if device_user_id is not None else "").strip()
	ts_str = format_punch_time(punch_time)
	clean_channel = (branch_source_channel or "LAN Pull").strip() or "LAN Pull"

	if raw_payload is None or raw_payload == "":
		raw_payload_str = canonical_json_bytes(
			{
				"branch_id": clean_bid,
				"device_serial_number": clean_sn,
				"device_user_id": clean_pin,
				"punch_time": ts_str,
				"punch_state_code": cint(punch_state_code),
				"verify_type_code": cint(verify_type_code),
				"branch_source_channel": clean_channel,
			}
		).decode("utf-8")
	elif isinstance(raw_payload, str):
		raw_payload_str = raw_payload
	else:
		raw_payload_str = canonical_json_bytes(raw_payload).decode("utf-8")

	return {
		"branch_id": clean_bid,
		"device_serial_number": clean_sn,
		"device_user_id": clean_pin,
		"punch_time": ts_str,
		"punch_state_code": cint(punch_state_code),
		"verify_type_code": cint(verify_type_code),
		"branch_source_channel": clean_channel,
		"raw_payload": raw_payload_str,
	}


def compute_event_payload_hash(canonical_event: dict[str, Any]) -> str:
	"""Return deterministic SHA-256 hex digest for a canonical attendance event."""
	return compute_payload_hash(canonical_event)


def validate_and_normalize_inbox_event(
	authenticated_branch_id: str,
	event: dict[str, Any],
) -> tuple[NormalizedInboxEvent | None, str | None, str | None]:
	"""Validate an incoming branch punch event, enforcing identity, ownership (D1), and payload hash.

	Returns ``(normalized_event, error_code, error_message)``.
	"""
	if not isinstance(event, dict):
		return None, "INVALID_PUNCH_PAYLOAD", "Event entry must be a JSON object."

	auth_bid = (authenticated_branch_id or "").strip()
	if not auth_bid:
		return None, "INVALID_BRANCH_ID", "Authenticated branch_id is required."

	device_serial = (event.get("device_serial_number") or "").strip()
	device_user_id = str(event.get("device_user_id") if event.get("device_user_id") is not None else "").strip()
	raw_punch_time = event.get("punch_time")

	if not device_serial or not device_user_id or not raw_punch_time:
		return (
			None,
			"INVALID_PUNCH_PAYLOAD",
			"device_serial_number, device_user_id, and punch_time are required.",
		)

	try:
		punch_dt = normalize_punch_time(raw_punch_time)
	except Exception:
		return None, "INVALID_PUNCH_TIME", f"Invalid punch_time value: {raw_punch_time!r}."

	try:
		computed_uid = compute_punch_uid(device_serial, device_user_id, punch_dt)
	except ValueError as exc:
		return None, "INVALID_PUNCH_UID", str(exc)

	supplied_event_id = (str(event.get("event_id")).strip() if event.get("event_id") is not None else "")
	supplied_punch_uid = (str(event.get("punch_uid")).strip() if event.get("punch_uid") is not None else "")

	if supplied_event_id and supplied_event_id != computed_uid:
		return (
			None,
			"INVALID_PUNCH_UID",
			f"Supplied event_id '{supplied_event_id}' does not match deterministic UID '{computed_uid}'.",
		)
	if supplied_punch_uid and supplied_punch_uid != computed_uid:
		return (
			None,
			"INVALID_PUNCH_UID",
			f"Supplied punch_uid '{supplied_punch_uid}' does not match deterministic UID '{computed_uid}'.",
		)

	payload_branch_id = event.get("branch_id")
	try:
		device_meta = validate_branch_ownership(
			auth_bid,
			payload_branch_id=str(payload_branch_id).strip() if payload_branch_id is not None else auth_bid,
			device_serial_number=device_serial,
		)
	except AttendanceAuthError as exc:
		return None, exc.error_code, redact_sensitive_text(exc.message, max_length=300)

	branch_source_channel = (
		str(event.get("branch_source_channel") or event.get("source_channel") or "LAN Pull").strip() or "LAN Pull"
	)
	canonical_dict = build_canonical_event_dict(
		branch_id=auth_bid,
		device_serial_number=device_serial,
		device_user_id=device_user_id,
		punch_time=punch_dt,
		punch_state_code=cint(event.get("punch_state_code", 0)),
		verify_type_code=cint(event.get("verify_type_code", 0)),
		branch_source_channel=branch_source_channel,
		raw_payload=event.get("raw_payload"),
	)
	computed_hash = compute_event_payload_hash(canonical_dict)
	supplied_hash = (str(event.get("payload_hash")).strip().lower() if event.get("payload_hash") else "")
	if supplied_hash and not hmac.compare_digest(supplied_hash, computed_hash):
		return (
			None,
			"PAYLOAD_HASH_MISMATCH",
			f"Supplied payload_hash does not match canonical SHA-256 for event '{computed_uid}'.",
		)

	payload_json = canonical_json_bytes(canonical_dict).decode("utf-8")
	device_registered = bool(device_meta)
	warning = (
		None
		if device_registered
		else f"DEVICE_NOT_REGISTERED_ON_CLOUD: Biometric Device '{device_serial}' is not registered on Cloud HQ; punch preserved."
	)

	return (
		NormalizedInboxEvent(
			event_id=computed_uid,
			branch_id=auth_bid,
			device_serial_number=device_serial,
			device_user_id=device_user_id,
			punch_time=punch_dt,
			punch_state_code=cint(event.get("punch_state_code", 0)),
			verify_type_code=cint(event.get("verify_type_code", 0)),
			branch_source_channel=branch_source_channel,
			raw_payload=canonical_dict["raw_payload"],
			canonical_dict=canonical_dict,
			payload_json=payload_json,
			payload_hash=computed_hash,
			device_name=device_meta["name"] if device_meta else None,
			branch_name=device_meta.get("branch") if device_meta else None,
			device_registered=device_registered,
			warning=warning,
		),
		None,
		None,
	)


def _hashes_match(existing_hash: str | None, incoming_hash: str) -> bool:
	stored = (existing_hash or "").strip().lower()
	incoming = (incoming_hash or "").strip().lower()
	return bool(stored and incoming and hmac.compare_digest(stored, incoming))


def _map_punch_result_to_direct_status(res: PunchProcessResult) -> str:
	if res.status == PUNCH_STATUS_PROCESSED:
		return "RECONCILED" if res.reconciled_existing else "PROCESSED"
	if res.status == PUNCH_STATUS_DUPLICATE:
		return "DUPLICATE_SUPPRESSED"
	if res.status == PUNCH_STATUS_UNMAPPED:
		return "UNMAPPED_EMPLOYEE"
	if res.status == PUNCH_STATUS_INACTIVE:
		return "INACTIVE_EMPLOYEE"
	return "CLOUD_BUSINESS_ERROR"


def _map_stored_punch_to_direct_status(punch_status: str | None, outcome_code: str | None) -> str:
	st = (punch_status or "").strip()
	code = (outcome_code or "").strip().upper()
	if st == PUNCH_STATUS_PROCESSED:
		return "RECONCILED" if code == "RECONCILED_EXISTING_CHECKIN" else "PROCESSED"
	if st == PUNCH_STATUS_DUPLICATE:
		return "DUPLICATE_SUPPRESSED"
	if st == PUNCH_STATUS_UNMAPPED:
		return "UNMAPPED_EMPLOYEE"
	if st == PUNCH_STATUS_INACTIVE:
		return "INACTIVE_EMPLOYEE"
	if st == PUNCH_STATUS_ERROR:
		return "CLOUD_BUSINESS_ERROR"
	return "PROCESSED"


def _record_inbox_run_log(
	*,
	run_type: str,
	branch_id: str | None,
	status: str,
	started_at: datetime,
	duration_ms: int,
	records_fetched: int = 0,
	records_new: int = 0,
	records_synced: int = 0,
	records_failed: int = 0,
	message: str = "",
) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": run_type,
			"server_role": SERVER_ROLE_CLOUD,
			"branch_id": (branch_id or "").strip(),
			"status": status,
			"started_at": started_at,
			"duration_ms": max(0, cint(duration_ms)),
			"records_fetched": max(0, cint(records_fetched)),
			"records_new": max(0, cint(records_new)),
			"records_synced": max(0, cint(records_synced)),
			"records_failed": max(0, cint(records_failed)),
			"message": redact_sensitive_text(message, max_length=2000),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


# ----------------------------------------------------------------------
# Mode B: Durable Attendance Sync Inbox Ingestion (Service Interface)
# ----------------------------------------------------------------------
def ingest_inbox_event(
	authenticated_branch_id: str,
	event: dict[str, Any],
	*,
	delivery_mode: str = DELIVERY_MODE_INBOX_OUTBOX,
	received_at: datetime | None = None,
) -> dict[str, Any]:
	"""Durably ingest one authenticated branch punch into ``Attendance Sync Inbox``.

	- Validates identity, branch/device ownership (D1), and ``payload_hash``.
	- Uses a MariaDB savepoint so duplicate-PK races (``1062``) never abort a caller's batch.
	- Returns ``DUPLICATE_INBOX`` for idempotent re-deliveries with matching ``payload_hash``,
	  or ``PERMANENT_REJECTED`` (``PAYLOAD_CONFLICT``) when the same ``event_id`` arrives
	  with a conflicting payload hash (never overwriting existing evidence).
	- Does NOT commit internally; caller controls transaction commit boundaries.
	"""
	_assert_cloud_sync_enabled(require_enabled=True)

	if delivery_mode not in VALID_INBOX_DELIVERY_MODES:
		delivery_mode = DELIVERY_MODE_INBOX_OUTBOX

	ref_now = normalize_punch_time(received_at or now_datetime())
	norm, err_code, err_msg = validate_and_normalize_inbox_event(authenticated_branch_id, event)
	if norm is None:
		fallback_id = ""
		if isinstance(event, dict):
			fallback_id = str(event.get("event_id") or event.get("punch_uid") or "").strip()
		return {
			"event_id": fallback_id,
			"status": "PERMANENT_REJECTED",
			"inbox_id": None,
			"inbox_status": None,
			"punch_outcome": None,
			"employee_checkin": None,
			"error_code": err_code,
			"error_message": err_msg,
		}

	sp_name = f"inbox_ins_{secrets.token_hex(5)}"
	frappe.db.sql(f"SAVEPOINT `{sp_name}`")
	try:
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Inbox",
				"event_id": norm.event_id,
				"branch_id": norm.branch_id,
				"branch": norm.branch_name,
				"device_serial_number": norm.device_serial_number,
				"device": norm.device_name,
				"delivery_mode": delivery_mode,
				"punch_time": norm.punch_time,
				"status": INBOX_STATUS_RECEIVED,
				"received_at": ref_now,
				"payload_hash": norm.payload_hash,
				"payload_json": norm.payload_json,
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		return {
			"event_id": norm.event_id,
			"status": "ACCEPTED",
			"inbox_id": doc.name,
			"inbox_status": INBOX_STATUS_RECEIVED,
			"punch_outcome": None,
			"employee_checkin": None,
			"device_registered": norm.device_registered,
			"warning": norm.warning,
			"error_code": None,
			"error_message": None,
		}
	except Exception as exc:
		frappe.db.sql(f"ROLLBACK TO SAVEPOINT `{sp_name}`")
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		if _is_duplicate_entry_error(exc):
			# Locking current read so REPEATABLE READ observes concurrent commits cleanly.
			rows = frappe.db.sql(
				"""
				SELECT `name`, `status`, `payload_hash`, `punch_log`, `punch_outcome`, `employee_checkin`
				FROM `tabAttendance Sync Inbox`
				WHERE `name` = %s
				LOCK IN SHARE MODE
				""",
				(norm.event_id,),
				as_dict=True,
			)
			existing = rows[0] if rows else None
			if existing and not _hashes_match(existing.get("payload_hash"), norm.payload_hash):
				return {
					"event_id": norm.event_id,
					"status": "PERMANENT_REJECTED",
					"inbox_id": existing["name"],
					"inbox_status": existing.get("status"),
					"punch_outcome": existing.get("punch_outcome"),
					"employee_checkin": existing.get("employee_checkin"),
					"error_code": "PAYLOAD_CONFLICT",
					"error_message": (
						f"Event '{norm.event_id}' already exists in Attendance Sync Inbox with a "
						"different payload_hash; conflicting payload rejected without overwriting."
					),
				}
			return {
				"event_id": norm.event_id,
				"status": "DUPLICATE_INBOX",
				"inbox_id": existing["name"] if existing else norm.event_id,
				"inbox_status": existing.get("status") if existing else None,
				"punch_outcome": existing.get("punch_outcome") if existing else None,
				"employee_checkin": existing.get("employee_checkin") if existing else None,
				"error_code": None,
				"error_message": None,
			}

		return {
			"event_id": norm.event_id,
			"status": "RETRYABLE_ERROR",
			"inbox_id": None,
			"inbox_status": None,
			"punch_outcome": None,
			"employee_checkin": None,
			"error_code": "INBOX_INSERT_ERROR",
			"error_message": redact_sensitive_text(str(exc), max_length=300),
		}


def ingest_inbox_batch(
	authenticated_branch_id: str,
	events: list[dict[str, Any]],
	*,
	batch_id: str | None = None,
	delivery_mode: str = DELIVERY_MODE_INBOX_OUTBOX,
	received_at: datetime | None = None,
	record_run_log: bool = True,
) -> dict[str, Any]:
	"""Ingest a bounded batch (1..250) of authenticated branch events into Cloud Inbox."""
	started_mono = time.monotonic()
	_assert_cloud_sync_enabled(require_enabled=True)

	if not isinstance(events, list) or not events:
		frappe.throw(_("events must be a non-empty list."))
	if len(events) > MAX_BATCH_EVENTS:
		frappe.throw(_("Batch exceeds maximum allowed size of {0} events.").format(MAX_BATCH_EVENTS))

	ref_now = normalize_punch_time(received_at or now_datetime())
	accepted = 0
	duplicates = 0
	rejected = 0
	retryable_errors = 0
	results: list[dict[str, Any]] = []

	for ev in events:
		item_res = ingest_inbox_event(
			authenticated_branch_id,
			ev,
			delivery_mode=delivery_mode,
			received_at=ref_now,
		)
		results.append(item_res)
		st = item_res["status"]
		if st == "ACCEPTED":
			accepted += 1
		elif st == "DUPLICATE_INBOX":
			duplicates += 1
		elif st == "PERMANENT_REJECTED":
			rejected += 1
		else:
			retryable_errors += 1

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	run_log_name = None
	if record_run_log:
		failed_total = rejected + retryable_errors
		run_status = "Success" if failed_total == 0 else ("Partial" if (accepted + duplicates) > 0 else "Failed")
		run_log_name = _record_inbox_run_log(
			run_type=RUN_TYPE_CLOUD_BATCH_RECEIVE,
			branch_id=authenticated_branch_id,
			status=run_status,
			started_at=ref_now,
			duration_ms=duration_ms,
			records_fetched=len(events),
			records_new=accepted,
			records_synced=accepted + duplicates,
			records_failed=failed_total,
			message=(
				f"batch={batch_id or '-'}; accepted={accepted}; dup={duplicates}; "
				f"rejected={rejected}; retryable={retryable_errors}"
			),
		)

	return {
		"status": "OK",
		"batch_id": batch_id,
		"branch_id": (authenticated_branch_id or "").strip(),
		"accepted": accepted,
		"duplicates": duplicates,
		"rejected": rejected,
		"retryable_errors": retryable_errors,
		"run_log": run_log_name,
		"results": results,
	}


# ----------------------------------------------------------------------
# Shared Atomic TX #2 Helper (HR Processing + Late-Arrival + Fenced Completion)
# ----------------------------------------------------------------------
def _execute_claimed_inbox_tx2(
	*,
	event_id: str,
	claim_token: str,
	punch_data: dict[str, Any],
	source_channel: str,
	device_serial_number: str,
	device_name: str | None,
	previous_retry_count: int,
	max_retry_attempts: int,
	ref_now: datetime,
	actor: str = "Administrator",
	rand_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
	"""Execute atomic TX #2 for a leased ``Attendance Sync Inbox`` row with strict fencing.

	Guarantees:
	- ``processor.process_punch_on_cloud()``, late-arrival audit recording, and
	  fenced ``locks.complete_leased_row(..., status='Processed')`` all execute in
	  ONE database transaction.
	- If ``complete_leased_row()`` returns ``False`` (stale ``claim_token``), executes
	  ``frappe.db.rollback()`` so the stale worker commits NOTHING.
	- Advances Cloud ``Biometric Device.last_sync_watermark`` ONLY AFTER TX #2 commits
	  (separate short commit) so cross-worker deadlocks cannot occur and failed/fenced
	  transactions never advance the watermark.
	- On unexpected exception: rolls back TX #2 completely, then executes short TX #3
	  transitioning the Inbox row to ``Retry`` (exponential backoff) or ``Dead Letter``.
	"""
	try:
		proc_res = process_punch_on_cloud(
			punch_data,
			source_channel=source_channel,
			actor=actor,
		)
		late_info = check_and_record_late_arrival(
			device_serial_number=device_serial_number,
			punch_uid=proc_res.punch_uid,
			punch_time=punch_data["punch_time"],
			device_name=device_name,
			source_channel=source_channel,
			actor=actor,
			ignore_links_for_reconciled=proc_res.reconciled_existing,
		)
		fenced_ok = complete_leased_row(
			"Attendance Sync Inbox",
			name=event_id,
			claim_token=claim_token,
			expected_locked_status=INBOX_STATUS_PROCESSING,
			new_status=INBOX_STATUS_PROCESSED,
			extra_fields={
				"punch_log": proc_res.punch_uid,
				"punch_outcome": proc_res.outcome_code,
				"employee_checkin": proc_res.employee_checkin,
				"processed_at": ref_now,
				"last_error": "",
			},
			now_dt=ref_now,
		)

		if not fenced_ok:
			# Stale worker detected: rollback ALL uncommitted HR/Punch/Inbox writes!
			frappe.db.rollback()
			current_rows = frappe.db.sql(
				"""
				SELECT `status`, `punch_log`, `punch_outcome`, `employee_checkin`
				FROM `tabAttendance Sync Inbox`
				WHERE `name` = %s
				LOCK IN SHARE MODE
				""",
				(event_id,),
				as_dict=True,
			)
			cur = current_rows[0] if current_rows else {}
			return {
				"outcome": "FENCED_OUT",
				"event_id": event_id,
				"inbox_status": cur.get("status"),
				"punch_log": cur.get("punch_log"),
				"punch_outcome": cur.get("punch_outcome"),
				"employee_checkin": cur.get("employee_checkin"),
				"is_late_arrival": False,
				"watermark_advanced": False,
			}

		# Atomic commit of Employee Checkin + Biometric Punch Log + Late-Arrival + Inbox(Processed).
		frappe.db.commit()
	except Exception as exc:
		# Roll back ALL partial HR/Punch writes from TX #2; TX #1 durable Inbox row stays intact.
		frappe.db.rollback()
		err_msg = redact_sensitive_text(str(exc) or exc.__class__.__name__, max_length=500)
		new_retry = cint(previous_retry_count) + 1
		if new_retry >= max(1, cint(max_retry_attempts)):
			next_status = INBOX_STATUS_DEAD_LETTER
			next_retry_dt = None
		else:
			next_status = INBOX_STATUS_RETRY
			next_retry_dt = compute_next_retry_at(
				new_retry,
				failure_class=FAILURE_SERVER_ERROR,
				now_dt=ref_now,
				rand_fn=rand_fn,
			)

		# Short TX #3: fenced failure state update on Inbox row.
		fenced_fail = complete_leased_row(
			"Attendance Sync Inbox",
			name=event_id,
			claim_token=claim_token,
			expected_locked_status=INBOX_STATUS_PROCESSING,
			new_status=next_status,
			extra_fields={
				"retry_count": new_retry,
				"next_retry_at": next_retry_dt,
				"last_error": err_msg,
			},
			now_dt=ref_now,
		)
		if fenced_fail:
			frappe.db.commit()
		else:
			frappe.db.rollback()

		return {
			"outcome": "DEAD_LETTER" if next_status == INBOX_STATUS_DEAD_LETTER else "RETRY_SCHEDULED",
			"event_id": event_id,
			"inbox_status": next_status,
			"retry_count": new_retry,
			"next_retry_at": format_punch_time(next_retry_dt) if next_retry_dt else None,
			"fenced_fail": fenced_fail,
			"error_message": err_msg,
			"is_late_arrival": False,
			"watermark_advanced": False,
		}

	# Post-TX #2 tiny commit: advance Cloud watermark strictly from durably committed Processed rows.
	wm_comp = advance_cloud_watermark_from_processed_inbox(
		device_serial_number=device_serial_number,
		device_name=device_name,
	)
	frappe.db.commit()

	return {
		"outcome": "PROCESSED",
		"event_id": event_id,
		"inbox_status": INBOX_STATUS_PROCESSED,
		"punch_result": proc_res,
		"is_late_arrival": bool(late_info.get("is_late_arrival")),
		"watermark_advanced": wm_comp.advanced,
		"effective_watermark": (
			format_punch_time(wm_comp.effective_watermark) if wm_comp.effective_watermark else None
		),
	}


# ----------------------------------------------------------------------
# Mode A: Direct Push Two-Phase Durable Capture & Fenced Processing
# ----------------------------------------------------------------------
def capture_and_process_direct_event(
	authenticated_branch_id: str,
	event: dict[str, Any],
	*,
	lease_seconds: int = DEFAULT_INBOX_LEASE_SECONDS,
	reference_now: datetime | None = None,
	worker_id: str | None = None,
	rand_fn: Callable[[], float] | None = None,
	after_tx1_hook: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
	"""Durably capture (TX #1) then synchronously process (TX #2) one Direct Push punch.

	Guarantees:
	- TX #1 inserts (or claims idle/expired) the ``Attendance Sync Inbox`` row directly
	  in ``Processing`` with a fresh ``claim_token`` and commits BEFORE HR processing runs.
	- Crash after TX #1 leaves the row durably in MariaDB for automatic lease reclamation.
	- Duplicate submissions with matching ``payload_hash`` return stored idempotent results
	  without re-running HR check-in creation; conflicting hashes are rejected with
	  ``PAYLOAD_CONFLICT``.
	- Concurrent background Inbox workers cannot steal an actively leased Direct Push row.
	- ``after_tx1_hook`` is an optional test-injection point invoked strictly AFTER TX #1
	  commits and BEFORE TX #2 runs (enabling deterministic crash/fencing verification).
	"""
	config = _assert_cloud_sync_enabled(require_enabled=True)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	max_retries = max(1, cint(getattr(config, "max_retry_attempts", 10) or 10))
	eff_worker = worker_id or f"direct_http::{os.getpid()}"

	norm, err_code, err_msg = validate_and_normalize_inbox_event(authenticated_branch_id, event)
	if norm is None:
		fallback_id = ""
		if isinstance(event, dict):
			fallback_id = str(event.get("event_id") or event.get("punch_uid") or "").strip()
		return {
			"event_id": fallback_id,
			"status": "PERMANENT_REJECTED",
			"inbox_id": None,
			"punch_status": None,
			"outcome_code": err_code,
			"employee": None,
			"employee_checkin": None,
			"log_type": None,
			"error_code": err_code,
			"error_message": err_msg,
		}

	claim_token = secrets.token_hex(12)
	lease_until = ref_now + timedelta(seconds=max(10, cint(lease_seconds)))
	prev_retry_count = 0

	# ---------------- TX #1: Durable Capture & Exclusive Lease ----------------
	sp_tx1 = f"dir_tx1_{secrets.token_hex(5)}"
	frappe.db.sql(f"SAVEPOINT `{sp_tx1}`")
	try:
		inbox_doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Inbox",
				"event_id": norm.event_id,
				"branch_id": norm.branch_id,
				"branch": norm.branch_name,
				"device_serial_number": norm.device_serial_number,
				"device": norm.device_name,
				"delivery_mode": DELIVERY_MODE_INBOX_DIRECT,
				"punch_time": norm.punch_time,
				"status": INBOX_STATUS_PROCESSING,
				"received_at": ref_now,
				"locked_by": eff_worker,
				"claim_token": claim_token,
				"lease_expires_at": lease_until,
				"payload_hash": norm.payload_hash,
				"payload_json": norm.payload_json,
			}
		)
		inbox_doc.insert(ignore_permissions=True)
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_tx1}`")
		frappe.db.commit()
	except Exception as exc:
		frappe.db.sql(f"ROLLBACK TO SAVEPOINT `{sp_tx1}`")
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_tx1}`")
		if not _is_duplicate_entry_error(exc):
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": "RETRYABLE_ERROR",
				"inbox_id": None,
				"punch_status": None,
				"outcome_code": "INBOX_CAPTURE_ERROR",
				"employee": None,
				"employee_checkin": None,
				"log_type": None,
				"error_code": "INBOX_CAPTURE_ERROR",
				"error_message": redact_sensitive_text(str(exc), max_length=300),
			}

		# Duplicate PK: lock existing Inbox row with FOR UPDATE to inspect state safely.
		existing_rows = frappe.db.sql(
			"""
			SELECT `name`, `status`, `payload_hash`, `punch_log`, `punch_outcome`,
			       `employee_checkin`, `retry_count`, `lease_expires_at`
			FROM `tabAttendance Sync Inbox`
			WHERE `name` = %s
			FOR UPDATE
			""",
			(norm.event_id,),
			as_dict=True,
		)
		existing = existing_rows[0] if existing_rows else None
		if not existing:
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": "RETRYABLE_ERROR",
				"inbox_id": None,
				"punch_status": None,
				"outcome_code": "INBOX_RACE_RETRY",
				"employee": None,
				"employee_checkin": None,
				"log_type": None,
				"error_code": "INBOX_RACE_RETRY",
				"error_message": "Concurrent inbox state changed; retry safely.",
			}

		# Payload conflict detection FIRST (even after D4 retention cleared payload_json).
		if not _hashes_match(existing.get("payload_hash"), norm.payload_hash):
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": "PERMANENT_REJECTED",
				"inbox_id": existing["name"],
				"punch_status": None,
				"outcome_code": "PAYLOAD_CONFLICT",
				"employee": None,
				"employee_checkin": existing.get("employee_checkin"),
				"log_type": None,
				"error_code": "PAYLOAD_CONFLICT",
				"error_message": (
					f"Event '{norm.event_id}' already exists on Cloud HQ with a different payload_hash; "
					"conflicting payload rejected."
				),
			}

		ex_status = existing.get("status")

		# Case 4a: Already Processed -> return stored idempotent outcome with zero re-execution.
		if ex_status == INBOX_STATUS_PROCESSED:
			punch_meta = (
				frappe.db.get_value(
					"Biometric Punch Log",
					existing.get("punch_log") or norm.event_id,
					["status", "employee", "employee_checkin", "log_type", "last_outcome_code"],
					as_dict=True,
				)
				or {}
			)
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": _map_stored_punch_to_direct_status(
					punch_meta.get("status"),
					existing.get("punch_outcome") or punch_meta.get("last_outcome_code"),
				),
				"inbox_id": existing["name"],
				"punch_status": punch_meta.get("status") or PUNCH_STATUS_PROCESSED,
				"outcome_code": existing.get("punch_outcome") or punch_meta.get("last_outcome_code") or "ALREADY_PROCESSED",
				"employee": punch_meta.get("employee"),
				"employee_checkin": existing.get("employee_checkin") or punch_meta.get("employee_checkin"),
				"log_type": punch_meta.get("log_type"),
				"error_code": None,
				"error_message": None,
			}

		# Case 4b: Actively leased by another worker -> do not contend; durable capture already exists.
		ex_lease = existing.get("lease_expires_at")
		if ex_status == INBOX_STATUS_PROCESSING and ex_lease is not None and normalize_punch_time(ex_lease) >= ref_now:
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": "ACCEPTED_QUEUED",
				"inbox_id": existing["name"],
				"inbox_status": INBOX_STATUS_PROCESSING,
				"punch_status": None,
				"outcome_code": "ALREADY_IN_PROGRESS",
				"employee": None,
				"employee_checkin": None,
				"log_type": None,
				"error_code": None,
				"error_message": None,
			}

		# Case 4d: Terminal Cloud Inbox failure/Dead Letter -> durable on Cloud HQ awaiting Cloud ops recovery.
		if ex_status in (INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER):
			frappe.db.rollback()
			return {
				"event_id": norm.event_id,
				"status": "ACCEPTED_QUEUED",
				"inbox_id": existing["name"],
				"inbox_status": ex_status,
				"punch_status": None,
				"outcome_code": "EXISTING_INBOX_TERMINAL_FAILURE",
				"employee": None,
				"employee_checkin": existing.get("employee_checkin"),
				"log_type": None,
				"error_code": "EXISTING_INBOX_TERMINAL_FAILURE",
				"error_message": None,
			}

		# Case 4c: Idle (Received / Retry) or expired Processing lease -> atomically take ownership in TX #1.
		prev_retry_count = cint(existing.get("retry_count"))
		frappe.db.sql(
			"""
			UPDATE `tabAttendance Sync Inbox`
			SET `status` = %s,
			    `locked_by` = %s,
			    `claim_token` = %s,
			    `lease_expires_at` = %s,
			    `modified` = %s
			WHERE `name` = %s
			""",
			(INBOX_STATUS_PROCESSING, eff_worker, claim_token, lease_until, ref_now, norm.event_id),
		)
		frappe.db.commit()

	# Optional deterministic test hook strictly between TX #1 commit and TX #2 execution.
	if after_tx1_hook is not None:
		after_tx1_hook(norm.event_id, claim_token)

	# ---------------- TX #2: Atomic HR Processing + Fenced Completion ----------------
	punch_data = {
		"punch_uid": norm.event_id,
		"device": norm.device_name,
		"device_serial_number": norm.device_serial_number,
		"branch": norm.branch_name,
		"branch_id": norm.branch_id,
		"device_user_id": norm.device_user_id,
		"punch_time": norm.punch_time,
		"punch_state_code": norm.punch_state_code,
		"verify_type_code": norm.verify_type_code,
		"raw_payload": norm.raw_payload,
	}

	tx2 = _execute_claimed_inbox_tx2(
		event_id=norm.event_id,
		claim_token=claim_token,
		punch_data=punch_data,
		source_channel="Direct Push",
		device_serial_number=norm.device_serial_number,
		device_name=norm.device_name,
		previous_retry_count=prev_retry_count,
		max_retry_attempts=max_retries,
		ref_now=ref_now,
		actor="Administrator",
		rand_fn=rand_fn,
	)

	if tx2["outcome"] == "PROCESSED":
		proc_res: PunchProcessResult = tx2["punch_result"]
		return {
			"event_id": norm.event_id,
			"status": _map_punch_result_to_direct_status(proc_res),
			"inbox_id": norm.event_id,
			"inbox_status": INBOX_STATUS_PROCESSED,
			"punch_status": proc_res.status,
			"outcome_code": proc_res.outcome_code,
			"employee": proc_res.employee,
			"employee_checkin": proc_res.employee_checkin,
			"log_type": proc_res.log_type,
			"is_late_arrival": tx2["is_late_arrival"],
			"device_registered": norm.device_registered,
			"warning": norm.warning,
			"error_code": None if proc_res.status == PUNCH_STATUS_PROCESSED else proc_res.outcome_code,
			"error_message": proc_res.error_message,
		}

	if tx2["outcome"] == "FENCED_OUT":
		if tx2.get("inbox_status") == INBOX_STATUS_PROCESSED:
			return {
				"event_id": norm.event_id,
				"status": "PROCESSED",
				"inbox_id": norm.event_id,
				"inbox_status": INBOX_STATUS_PROCESSED,
				"punch_status": PUNCH_STATUS_PROCESSED,
				"outcome_code": tx2.get("punch_outcome") or "PROCESSED_BY_PEER",
				"employee": None,
				"employee_checkin": tx2.get("employee_checkin"),
				"log_type": None,
				"error_code": None,
				"error_message": None,
			}
		return {
			"event_id": norm.event_id,
			"status": "ACCEPTED_QUEUED",
			"inbox_id": norm.event_id,
			"inbox_status": tx2.get("inbox_status"),
			"punch_status": None,
			"outcome_code": "LEASE_RECLAIMED_BY_PEER",
			"employee": None,
			"employee_checkin": tx2.get("employee_checkin"),
			"log_type": None,
			"error_code": None,
			"error_message": None,
		}

	# Unexpected TX #2 error -> TX #1 Inbox row is durably persisted in Retry/Dead Letter.
	return {
		"event_id": norm.event_id,
		"status": "ACCEPTED_QUEUED",
		"inbox_id": norm.event_id,
		"inbox_status": tx2.get("inbox_status"),
		"punch_status": None,
		"outcome_code": "DEFERRED_TO_INBOX_RETRY",
		"employee": None,
		"employee_checkin": None,
		"log_type": None,
		"error_code": "DEFERRED_TO_INBOX_RETRY",
		"error_message": tx2.get("error_message"),
	}


def capture_and_process_direct_batch(
	authenticated_branch_id: str,
	events: list[dict[str, Any]],
	*,
	batch_id: str | None = None,
	lease_seconds: int = DEFAULT_INBOX_LEASE_SECONDS,
	reference_now: datetime | None = None,
	record_run_log: bool = True,
) -> dict[str, Any]:
	"""Capture and process a bounded Direct Push batch (1..250 events) with per-item isolation."""
	started_mono = time.monotonic()
	_assert_cloud_sync_enabled(require_enabled=True)

	if not isinstance(events, list) or not events:
		frappe.throw(_("events must be a non-empty list."))
	if len(events) > MAX_BATCH_EVENTS:
		frappe.throw(_("Batch exceeds maximum allowed size of {0} events.").format(MAX_BATCH_EVENTS))

	ref_now = normalize_punch_time(reference_now or now_datetime())
	processed = 0
	accepted_queued = 0
	business_exceptions = 0
	rejected = 0
	retryable_errors = 0
	results: list[dict[str, Any]] = []

	for ev in events:
		res = capture_and_process_direct_event(
			authenticated_branch_id,
			ev,
			lease_seconds=lease_seconds,
			reference_now=ref_now,
		)
		results.append(res)
		st = res["status"]
		if st in ("PROCESSED", "RECONCILED", "DUPLICATE_SUPPRESSED"):
			processed += 1
		elif st in ("UNMAPPED_EMPLOYEE", "INACTIVE_EMPLOYEE", "CLOUD_BUSINESS_ERROR"):
			business_exceptions += 1
		elif st == "ACCEPTED_QUEUED":
			accepted_queued += 1
		elif st == "PERMANENT_REJECTED":
			rejected += 1
		else:
			retryable_errors += 1

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	run_log_name = None
	if record_run_log:
		failed_total = rejected + retryable_errors
		ok_total = processed + business_exceptions + accepted_queued
		run_status = "Success" if failed_total == 0 else ("Partial" if ok_total > 0 else "Failed")
		run_log_name = _record_inbox_run_log(
			run_type=RUN_TYPE_CLOUD_INBOX_PROCESS,
			branch_id=authenticated_branch_id,
			status=run_status,
			started_at=ref_now,
			duration_ms=duration_ms,
			records_fetched=len(events),
			records_new=processed + business_exceptions,
			records_synced=ok_total,
			records_failed=failed_total,
			message=(
				f"direct_batch={batch_id or '-'}; processed={processed}; "
				f"business_exc={business_exceptions}; queued={accepted_queued}; "
				f"rejected={rejected}; retryable={retryable_errors}"
			),
		)

	return {
		"status": "OK",
		"batch_id": batch_id,
		"branch_id": (authenticated_branch_id or "").strip(),
		"processed": processed,
		"accepted_queued": accepted_queued,
		"business_exceptions": business_exceptions,
		"rejected": rejected,
		"retryable_errors": retryable_errors,
		"run_log": run_log_name,
		"results": results,
	}


# ----------------------------------------------------------------------
# Cloud HQ Background Inbox Worker (Lease Reclaim + Fenced Processing)
# ----------------------------------------------------------------------
def process_single_claimed_inbox_row(
	event_id: str,
	claim_token: str,
	*,
	max_retry_attempts: int = 10,
	reference_now: datetime | None = None,
	actor: str = "Administrator",
	rand_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
	"""Process one already-leased ``Attendance Sync Inbox`` row with payload integrity & fencing checks."""
	ref_now = normalize_punch_time(reference_now or now_datetime())
	row = frappe.db.get_value(
		"Attendance Sync Inbox",
		event_id,
		[
			"name",
			"branch_id",
			"branch",
			"device",
			"device_serial_number",
			"delivery_mode",
			"punch_time",
			"retry_count",
			"payload_hash",
			"payload_json",
		],
		as_dict=True,
	)
	if not row:
		return {"outcome": "MISSING", "event_id": event_id}

	raw_json = row.get("payload_json") or ""
	try:
		parsed = json.loads(raw_json) if raw_json else None
	except Exception:
		parsed = None

	if not isinstance(parsed, dict):
		fenced = complete_leased_row(
			"Attendance Sync Inbox",
			name=event_id,
			claim_token=claim_token,
			expected_locked_status=INBOX_STATUS_PROCESSING,
			new_status=INBOX_STATUS_DEAD_LETTER,
			extra_fields={"last_error": "INVALID_STORED_PAYLOAD_JSON: missing or corrupt payload_json."},
			now_dt=ref_now,
		)
		if fenced:
			frappe.db.commit()
		else:
			frappe.db.rollback()
		return {
			"outcome": "DEAD_LETTER" if fenced else "FENCED_OUT",
			"event_id": event_id,
			"inbox_status": INBOX_STATUS_DEAD_LETTER if fenced else None,
			"error_message": "INVALID_STORED_PAYLOAD_JSON",
		}

	# Re-verify stored payload_json against stored payload_hash (tamper/corruption guard).
	computed_stored_hash = compute_event_payload_hash(parsed)
	if not _hashes_match(row.get("payload_hash"), computed_stored_hash):
		fenced = complete_leased_row(
			"Attendance Sync Inbox",
			name=event_id,
			claim_token=claim_token,
			expected_locked_status=INBOX_STATUS_PROCESSING,
			new_status=INBOX_STATUS_DEAD_LETTER,
			extra_fields={
				"last_error": "STORED_PAYLOAD_HASH_MISMATCH: stored payload_json does not match payload_hash.",
			},
			now_dt=ref_now,
		)
		if fenced:
			frappe.db.commit()
		else:
			frappe.db.rollback()
		return {
			"outcome": "DEAD_LETTER" if fenced else "FENCED_OUT",
			"event_id": event_id,
			"inbox_status": INBOX_STATUS_DEAD_LETTER if fenced else None,
			"error_message": "STORED_PAYLOAD_HASH_MISMATCH",
		}

	source_channel = (
		"Direct Push" if row.get("delivery_mode") == DELIVERY_MODE_INBOX_DIRECT else "Branch Sync"
	)
	punch_data = {
		"punch_uid": event_id,
		"device": row.get("device"),
		"device_serial_number": (parsed.get("device_serial_number") or row.get("device_serial_number") or "").strip(),
		"branch": row.get("branch"),
		"branch_id": (parsed.get("branch_id") or row.get("branch_id") or "").strip(),
		"device_user_id": str(parsed.get("device_user_id") if parsed.get("device_user_id") is not None else "").strip(),
		"punch_time": parsed.get("punch_time") or row.get("punch_time"),
		"punch_state_code": cint(parsed.get("punch_state_code", 0)),
		"verify_type_code": cint(parsed.get("verify_type_code", 0)),
		"raw_payload": parsed.get("raw_payload") or raw_json,
	}

	return _execute_claimed_inbox_tx2(
		event_id=event_id,
		claim_token=claim_token,
		punch_data=punch_data,
		source_channel=source_channel,
		device_serial_number=punch_data["device_serial_number"],
		device_name=row.get("device"),
		previous_retry_count=cint(row.get("retry_count")),
		max_retry_attempts=max_retry_attempts,
		ref_now=ref_now,
		actor=actor,
		rand_fn=rand_fn,
	)


def process_inbox_batch(
	*,
	batch_size: int = DEFAULT_INBOX_BATCH_SIZE,
	max_batches: int = DEFAULT_MAX_BATCHES_PER_RUN,
	lease_seconds: int = DEFAULT_INBOX_LEASE_SECONDS,
	time_budget_seconds: float = DEFAULT_WORKER_TIME_BUDGET_SECONDS,
	worker_id: str | None = None,
	reference_now: datetime | None = None,
	rand_fn: Callable[[], float] | None = None,
	record_run_log: bool = True,
) -> dict[str, Any]:
	"""Reclaim expired Inbox leases and process ready ``Attendance Sync Inbox`` batches on Cloud HQ."""
	started_mono = time.monotonic()
	config = _assert_cloud_sync_enabled(require_enabled=True)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	max_retries = max(1, cint(getattr(config, "max_retry_attempts", 10) or 10))
	eff_worker = worker_id or f"cloud_inbox::{os.getpid()}"
	bounded_batch = max(1, min(MAX_BATCH_EVENTS, cint(batch_size or DEFAULT_INBOX_BATCH_SIZE)))
	bounded_max_batches = max(1, cint(max_batches or DEFAULT_MAX_BATCHES_PER_RUN))

	# Step 1: Reclaim expired Processing leases back to Retry and commit.
	reclaimed = reclaim_expired_leases(
		"Attendance Sync Inbox",
		locked_status=INBOX_STATUS_PROCESSING,
		reset_status=INBOX_STATUS_RETRY,
		now_dt=ref_now,
	)
	frappe.db.commit()

	claimed_total = 0
	processed_total = 0
	fenced_total = 0
	retried_total = 0
	dead_letter_total = 0
	late_arrivals_total = 0
	watermarks_advanced = 0
	results: list[dict[str, Any]] = []

	for _batch_idx in range(bounded_max_batches):
		if time_budget_seconds > 0 and (time.monotonic() - started_mono) >= time_budget_seconds:
			break

		# Step 2: Claim a bounded batch via FOR UPDATE SKIP LOCKED and COMMIT claim before processing.
		claim_token, claimed_names = claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=(INBOX_STATUS_RECEIVED, INBOX_STATUS_RETRY),
			locked_status=INBOX_STATUS_PROCESSING,
			worker_id=eff_worker,
			lease_seconds=max(10, cint(lease_seconds)),
			limit=bounded_batch,
			now_dt=ref_now,
		)
		frappe.db.commit()

		if not claimed_names:
			break

		claimed_total += len(claimed_names)

		# Step 3: Process each claimed row in its own isolated atomic transaction.
		for event_id in claimed_names:
			row_res = process_single_claimed_inbox_row(
				event_id,
				claim_token,
				max_retry_attempts=max_retries,
				reference_now=ref_now,
				actor="Administrator",
				rand_fn=rand_fn,
			)
			outcome = row_res.get("outcome")
			if outcome == "PROCESSED":
				processed_total += 1
				if row_res.get("is_late_arrival"):
					late_arrivals_total += 1
				if row_res.get("watermark_advanced"):
					watermarks_advanced += 1
				proc_obj: PunchProcessResult | None = row_res.get("punch_result")
				results.append(
					{
						"event_id": event_id,
						"outcome": "PROCESSED",
						"punch_status": proc_obj.status if proc_obj else None,
						"outcome_code": proc_obj.outcome_code if proc_obj else None,
						"employee_checkin": proc_obj.employee_checkin if proc_obj else None,
						"is_late_arrival": bool(row_res.get("is_late_arrival")),
					}
				)
			elif outcome == "FENCED_OUT":
				fenced_total += 1
				results.append({"event_id": event_id, "outcome": "FENCED_OUT"})
			elif outcome == "DEAD_LETTER":
				dead_letter_total += 1
				results.append(
					{
						"event_id": event_id,
						"outcome": "DEAD_LETTER",
						"error_message": row_res.get("error_message"),
					}
				)
			elif outcome == "RETRY_SCHEDULED":
				retried_total += 1
				results.append(
					{
						"event_id": event_id,
						"outcome": "RETRY_SCHEDULED",
						"next_retry_at": row_res.get("next_retry_at"),
						"error_message": row_res.get("error_message"),
					}
				)

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	run_log_name = None
	if record_run_log and (claimed_total > 0 or reclaimed > 0):
		failed_total = retried_total + dead_letter_total
		run_status = "Success" if failed_total == 0 else ("Partial" if processed_total > 0 else "Failed")
		run_log_name = _record_inbox_run_log(
			run_type=RUN_TYPE_CLOUD_INBOX_PROCESS,
			branch_id="",
			status=run_status,
			started_at=ref_now,
			duration_ms=duration_ms,
			records_fetched=claimed_total,
			records_synced=processed_total,
			records_failed=failed_total,
			message=(
				f"reclaimed={reclaimed}; claimed={claimed_total}; processed={processed_total}; "
				f"fenced={fenced_total}; retried={retried_total}; dead_letter={dead_letter_total}; "
				f"late_arrivals={late_arrivals_total}; watermarks_advanced={watermarks_advanced}"
			),
		)
		frappe.db.commit()

	return {
		"status": "OK",
		"reclaimed": reclaimed,
		"claimed": claimed_total,
		"processed": processed_total,
		"fenced_conflicts": fenced_total,
		"retried": retried_total,
		"dead_lettered": dead_letter_total,
		"late_arrivals": late_arrivals_total,
		"watermarks_advanced": watermarks_advanced,
		"duration_ms": duration_ms,
		"run_log": run_log_name,
		"results": results,
	}


# ----------------------------------------------------------------------
# Cloud HQ Stale Device Health Monitor
# ----------------------------------------------------------------------
def check_stale_devices(*, reference_now: datetime | None = None) -> dict[str, Any]:
	"""Transition Cloud ``Biometric Device`` records from ``Online`` to ``Stale`` when silent past threshold.

	Never modifies ``last_sync_watermark`` or ``Shift Type.last_sync_of_checkin``.
	"""
	config = _assert_cloud_sync_enabled(require_enabled=True)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	stale_minutes = max(5, cint(getattr(config, "stale_device_alert_minutes", 120) or 120))
	cutoff = ref_now - timedelta(minutes=stale_minutes)

	stale_rows = frappe.db.sql(
		"""
		SELECT `name`, `serial_number`, `branch_id`, `last_heartbeat_at`
		FROM `tabBiometric Device`
		WHERE `enabled` = 1
		  AND `connection_status` = 'Online'
		  AND `last_heartbeat_at` IS NOT NULL
		  AND `last_heartbeat_at` < %s
		ORDER BY `name` ASC
		""",
		(cutoff,),
		as_dict=True,
	)

	transitioned: list[str] = []
	for row in stale_rows:
		frappe.db.set_value(
			"Biometric Device",
			row["name"],
			"connection_status",
			"Stale",
			update_modified=True,
		)
		transitioned.append(row["name"])

	return {
		"status": "OK",
		"stale_threshold_minutes": stale_minutes,
		"cutoff": format_punch_time(cutoff),
		"marked_stale": transitioned,
	}


# ----------------------------------------------------------------------
# Auditable Cloud Inbox Dead Letter Operator Recovery (Internal Service)
# ----------------------------------------------------------------------
def retry_failed_inbox_entries(
	event_ids: list[str] | None = None,
	*,
	include_dead_letter: bool = False,
	limit: int = 100,
	note: str = "Manual Cloud Inbox Dead Letter recovery",
) -> dict[str, Any]:
	"""Safely reset ``Failed`` / ``Dead Letter`` Cloud Inbox rows to ``Received`` for reprocessing.

	Guarantees:
	- Strictly enforces System Manager role and ``Cloud (HQ)`` server role.
	- Locks selected rows with ``FOR UPDATE`` and rejects ``Processed``, ``Received``,
	  ``Retry``, and actively leased ``Processing`` rows to prevent accidental duplicates.
	- Verifies intact ``payload_json`` and ``payload_hash`` before re-queuing.
	- Preserves exact original ``event_id`` and records an auditable ``Attendance Sync Run Log``.
	"""
	actor = _assert_system_manager()
	_assert_cloud_sync_enabled(require_enabled=False)

	bounded_limit = max(1, min(MAX_DEAD_LETTER_RECOVERY_LIMIT, cint(limit or 100)))
	ref_now = now_datetime()

	allowed_statuses = (
		(INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER)
		if (include_dead_letter or event_ids)
		else (INBOX_STATUS_FAILED,)
	)

	if event_ids is not None:
		clean_ids = [str(eid).strip() for eid in event_ids if str(eid).strip()]
		if not clean_ids or len(clean_ids) > MAX_DEAD_LETTER_RECOVERY_LIMIT:
			frappe.throw(
				_("event_ids must contain between 1 and {0} event IDs.").format(MAX_DEAD_LETTER_RECOVERY_LIMIT)
			)
		placeholders = ", ".join(["%s"] * len(clean_ids))
		locked_rows = frappe.db.sql(
			f"""
			SELECT `name`, `status`, `payload_json`, `payload_hash`
			FROM `tabAttendance Sync Inbox`
			WHERE `name` IN ({placeholders})
			FOR UPDATE
			""",
			tuple(clean_ids),
			as_dict=True,
		)
	else:
		status_ph = ", ".join(["%s"] * len(allowed_statuses))
		locked_rows = frappe.db.sql(
			f"""
			SELECT `name`, `status`, `payload_json`, `payload_hash`
			FROM `tabAttendance Sync Inbox`
			WHERE `status` IN ({status_ph})
			ORDER BY `punch_time` ASC, `creation` ASC
			LIMIT %s
			FOR UPDATE
			""",
			(*allowed_statuses, bounded_limit),
			as_dict=True,
		)

	recovered: list[str] = []
	skipped: list[dict[str, str]] = []

	for row in locked_rows:
		eid = row["name"]
		st = row.get("status")
		if st not in allowed_statuses:
			skipped.append({"event_id": eid, "reason": f"STATUS_NOT_RECOVERABLE:{st}"})
			continue
		if not row.get("payload_json"):
			skipped.append({"event_id": eid, "reason": "MISSING_PAYLOAD_JSON"})
			continue
		try:
			parsed = json.loads(row["payload_json"])
			if not isinstance(parsed, dict) or not _hashes_match(row.get("payload_hash"), compute_event_payload_hash(parsed)):
				skipped.append({"event_id": eid, "reason": "PAYLOAD_HASH_INTEGRITY_FAILED"})
				continue
		except Exception:
			skipped.append({"event_id": eid, "reason": "CORRUPT_PAYLOAD_JSON"})
			continue

		frappe.db.sql(
			"""
			UPDATE `tabAttendance Sync Inbox`
			SET `status` = %s,
			    `retry_count` = 0,
			    `next_retry_at` = NULL,
			    `locked_by` = NULL,
			    `claim_token` = NULL,
			    `lease_expires_at` = NULL,
			    `last_error` = '',
			    `modified` = %s
			WHERE `name` = %s
			""",
			(INBOX_STATUS_RECEIVED, ref_now, eid),
		)
		recovered.append(eid)

	run_log_name = None
	if recovered:
		run_log_name = _record_inbox_run_log(
			run_type=RUN_TYPE_CLOUD_INBOX_PROCESS,
			branch_id="",
			status="Success",
			started_at=ref_now,
			duration_ms=0,
			records_fetched=len(locked_rows),
			records_synced=len(recovered),
			records_failed=len(skipped),
			message=f"DEAD_LETTER_RECOVERY by {actor}: recovered={len(recovered)}; note={note}",
		)

	return {
		"status": "OK",
		"actor": actor,
		"recovered_count": len(recovered),
		"recovered_event_ids": recovered,
		"skipped": skipped,
		"run_log": run_log_name,
	}
