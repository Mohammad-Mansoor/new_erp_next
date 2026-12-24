# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Local Branch Mode B Attendance Sync Outbox enqueue, fenced drain, and recovery engine.

Step 3.4 responsibilities:
- Enqueue staged local ``Biometric Punch Log`` records idempotently into
  ``Attendance Sync Outbox`` preserving canonical ``event_id``, ``punch_uid``,
  ``payload_json``, and ``payload_hash`` (100% compatible with Step 3.2/3.3 Cloud
  ``inbox.py`` and ``api.py``).
- Drain ``Attendance Sync Outbox`` to Cloud HQ ``/receive_attendance_batch`` using:
  - Phase 1 ``locks.reclaim_expired_leases()``, ``locks.claim_batch_with_lease()``,
    and fenced ``locks.complete_leased_row()`` (commits claims before network I/O;
    stale workers cannot overwrite newer claims).
  - Step 3.1 ``transport.post_signed_json()`` and ``transport.compute_next_retry_at()``.
  - Preflight payload size verification and full HTTP 413 adaptive batch-size halving
    with a 15-minute site-scoped Redis hint (never mutating ``Attendance Sync Config``)
    and ``SINGLE_ITEM_TOO_LARGE`` Dead Letter escalation when ``N == 1``.
  - Incomplete HTTP 200 reconciliation: any claimed ``event_id`` absent from Cloud's
    ``results`` is treated as retryable (never falsely marked ``Synced``).
  - Bounded exponential backoff retries distinguishing transient from permanent failures.
- Refresh Local Branch delivery-confirmation watermarks (``W_branch``) monotonically
  via Step 3.2 ``watermark.collect_branch_watermark_snapshots()`` without ever modifying
  ``last_pulled_punch_time`` (device pull watermark) or ``Shift Type.last_sync_of_checkin``.
- Enforce strict Local Branch boundaries: never create local ``Employee Checkin`` records
  and never leak credentials or secrets in logs, DB fields, or return payloads.
"""

from __future__ import annotations

import gzip
import hmac
import json
import os
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.constants import (
	DELIVERY_MODE_OUTBOX,
	MAX_BATCH_EVENTS,
	MAX_COMPRESSED_BODY_BYTES,
	MAX_DECOMPRESSED_BODY_BYTES,
	OUTBOX_STATUS_DEAD_LETTER,
	OUTBOX_STATUS_FAILED,
	OUTBOX_STATUS_PENDING,
	OUTBOX_STATUS_RETRY,
	OUTBOX_STATUS_SENDING,
	OUTBOX_STATUS_SYNCED,
	PUNCH_STATUS_DIRECT_FAILED,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_QUEUED,
	PUNCH_STATUS_SYNCED,
	SERVER_ROLE_BRANCH,
	append_processing_history,
	canonical_json_bytes,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.inbox import (
	build_canonical_event_dict,
	compute_event_payload_hash,
)
from jahan_kodak.biometric.locks import (
	claim_batch_with_lease,
	complete_leased_row,
	make_site_lock_key,
	reclaim_expired_leases,
)
from jahan_kodak.biometric.transport import (
	ENDPOINT_RECEIVE_BATCH,
	FAILURE_CLIENT_REJECTED,
	FAILURE_MALFORMED_RESPONSE,
	FAILURE_PAYLOAD_TOO_LARGE,
	FAILURE_SERVER_ERROR,
	TransportConfig,
	TransportResponse,
	build_http_session,
	compute_next_retry_at,
	load_transport_config,
	post_signed_json,
	redact_transport_text,
)
from jahan_kodak.biometric.watermark import collect_branch_watermark_snapshots

DELIVERY_ORIGIN_ASYNC_OUTBOX = "Async Outbox"
DELIVERY_ORIGIN_DIRECT_FALLBACK = "Direct Push Fallback"
VALID_DELIVERY_ORIGINS = frozenset({DELIVERY_ORIGIN_ASYNC_OUTBOX, DELIVERY_ORIGIN_DIRECT_FALLBACK})

RUN_TYPE_OUTBOX_BATCH_PUSH = "Outbox Batch Push"

DEFAULT_OUTBOX_BATCH_SIZE = 100
DEFAULT_MAX_BATCHES_PER_RUN = 10
DEFAULT_WORKER_TIME_BUDGET_SECONDS = 50.0
MIN_OUTBOX_LEASE_SECONDS = 120
DEFAULT_ENQUEUE_LIMIT = 500
MAX_DEAD_LETTER_RECOVERY_LIMIT = 250

# Temporary adaptive batch-size hint TTL after HTTP 413 batch halving (15 minutes).
ADAPTIVE_BATCH_SIZE_TTL_SECONDS = 900
ADAPTIVE_SUCCESS_CLEAR_THRESHOLD = 3

CLOUD_BATCH_ACCEPTED_STATUSES = frozenset({"ACCEPTED", "DUPLICATE_INBOX"})


# ----------------------------------------------------------------------
# Shared Local Branch Guards, Adaptive Hints & Canonical Wire Helpers
# ----------------------------------------------------------------------
def assert_local_branch_config(*, require_enabled: bool = True) -> Any:
	"""Verify this server is configured as ``Local Branch`` (and optionally enabled)."""
	config = frappe.get_single("Attendance Sync Config")
	server_role = (getattr(config, "server_role", "") or "").strip()
	if server_role != SERVER_ROLE_BRANCH:
		frappe.throw(
			_(
				"Branch attendance delivery operations are permitted only when Server Role is '{0}' (current: '{1}')."
			).format(SERVER_ROLE_BRANCH, server_role or "<unset>"),
			frappe.PermissionError,
		)
	if require_enabled and not cint(getattr(config, "enabled", 0)):
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	return config


def assert_system_manager(operation_label: str = "Outbox recovery") -> str:
	"""Require an authenticated System Manager (or Administrator) for manual recovery actions."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required for {0}.").format(operation_label), frappe.PermissionError)
	if user == "Administrator":
		return user
	roles = set(frappe.get_roles(user))
	if "System Manager" not in roles:
		frappe.throw(
			_("Only System Manager may execute {0}.").format(operation_label),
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


def _hashes_match(existing_hash: str | None, computed_hash: str) -> bool:
	left = (existing_hash or "").strip().lower()
	right = (computed_hash or "").strip().lower()
	return bool(left and right and hmac.compare_digest(left, right))


def adaptive_batch_hint_key(branch_id: str) -> str:
	"""Site-scoped Redis key storing the temporary HTTP 413 adaptive batch-size hint."""
	clean_bid = (branch_id or "default").strip() or "default"
	return make_site_lock_key(f"adaptive_batch_size::{clean_bid}")


def adaptive_success_streak_key(branch_id: str) -> str:
	"""Site-scoped Redis key counting consecutive successful batches while a 413 hint is active."""
	clean_bid = (branch_id or "default").strip() or "default"
	return make_site_lock_key(f"adaptive_batch_streak::{clean_bid}")


def get_adaptive_batch_size_hint(branch_id: str) -> int | None:
	"""Return active temporary Redis adaptive batch-size hint (if set and valid), else None."""
	raw = frappe.cache.get(adaptive_batch_hint_key(branch_id))
	if raw is None:
		return None
	try:
		text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
		val = int(text.strip())
	except (TypeError, ValueError):
		return None
	if 1 <= val <= MAX_BATCH_EVENTS:
		return val
	return None


def get_effective_batch_size(configured_batch_size: int, branch_id: str) -> int:
	"""Return effective batch size bounded by ``[1, MAX_BATCH_EVENTS]`` and any active 413 Redis hint."""
	configured = max(1, min(MAX_BATCH_EVENTS, cint(configured_batch_size or DEFAULT_OUTBOX_BATCH_SIZE)))
	hint = get_adaptive_batch_size_hint(branch_id)
	if hint is not None:
		return min(configured, hint)
	return configured


def set_adaptive_batch_size_hint(
	branch_id: str,
	new_size: int,
	*,
	ttl_seconds: int = ADAPTIVE_BATCH_SIZE_TTL_SECONDS,
) -> int:
	"""Persist temporary adaptive batch-size hint in Redis (15-min TTL) without mutating Config."""
	bounded = max(1, min(MAX_BATCH_EVENTS, cint(new_size)))
	ttl = max(60, cint(ttl_seconds or ADAPTIVE_BATCH_SIZE_TTL_SECONDS))
	frappe.cache.set(adaptive_batch_hint_key(branch_id), str(bounded), ex=ttl)
	frappe.cache.delete(adaptive_success_streak_key(branch_id))
	return bounded


def clear_adaptive_batch_size_hint(branch_id: str) -> None:
	"""Clear temporary HTTP 413 adaptive batch-size hint and streak counter."""
	frappe.cache.delete(adaptive_batch_hint_key(branch_id))
	frappe.cache.delete(adaptive_success_streak_key(branch_id))


def record_adaptive_batch_success(branch_id: str) -> bool:
	"""Track consecutive successful deliveries and auto-clear the 413 hint after threshold."""
	hint_key = adaptive_batch_hint_key(branch_id)
	if frappe.cache.get(hint_key) is None:
		return False
	streak_key = adaptive_success_streak_key(branch_id)
	raw_streak = frappe.cache.get(streak_key)
	current = 0
	if raw_streak is not None:
		try:
			current = int(raw_streak.decode("utf-8") if isinstance(raw_streak, bytes) else str(raw_streak))
		except (TypeError, ValueError):
			current = 0
	next_streak = current + 1
	if next_streak >= ADAPTIVE_SUCCESS_CLEAR_THRESHOLD:
		clear_adaptive_batch_size_hint(branch_id)
		return True
	frappe.cache.set(streak_key, str(next_streak), ex=ADAPTIVE_BATCH_SIZE_TTL_SECONDS)
	return False


def preflight_check_payload_size(
	payload: dict[str, Any],
	*,
	use_gzip: bool = True,
	max_compressed_bytes: int = MAX_COMPRESSED_BODY_BYTES,
	max_decompressed_bytes: int = MAX_DECOMPRESSED_BODY_BYTES,
) -> tuple[bool, str | None, int, int]:
	"""Check canonical JSON and wire-body byte sizes before invoking HTTP transport.

	Returns ``(fits_limit, error_code_or_none, uncompressed_bytes, wire_bytes)``.
	"""
	json_bytes = canonical_json_bytes(payload)
	uncompressed_len = len(json_bytes)
	if uncompressed_len > max_decompressed_bytes:
		return False, "LOCAL_DECOMPRESSED_PAYLOAD_TOO_LARGE", uncompressed_len, 0

	wire_bytes = gzip.compress(json_bytes, compresslevel=6) if use_gzip else json_bytes
	wire_len = len(wire_bytes)
	if wire_len > max_compressed_bytes:
		return False, "LOCAL_PAYLOAD_TOO_LARGE", uncompressed_len, wire_len

	return True, None, uncompressed_len, wire_len


def build_wire_event_from_punch_row(
	punch_row: Mapping[str, Any],
	*,
	branch_id_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
	"""Build canonical event dict, Cloud wire event dict, canonical JSON, and SHA-256 hash.

	Guarantees bit-for-bit identity consistency (``event_id``, ``punch_uid``,
	``payload_json``, ``payload_hash``) with Cloud HQ ``inbox.validate_and_normalize_inbox_event()``.
	"""
	branch_id = (branch_id_override or punch_row.get("branch_id") or "").strip()
	device_serial = (punch_row.get("device_serial_number") or "").strip()
	device_user_id = str(punch_row.get("device_user_id") if punch_row.get("device_user_id") is not None else "").strip()
	punch_time_raw = punch_row.get("punch_time")

	if not branch_id or not device_serial or not device_user_id or not punch_time_raw:
		raise ValueError("branch_id, device_serial_number, device_user_id, and punch_time are required.")

	computed_uid = compute_punch_uid(device_serial, device_user_id, punch_time_raw)
	row_uid = (punch_row.get("punch_uid") or punch_row.get("name") or "").strip()
	if row_uid and row_uid != computed_uid:
		raise ValueError(
			f"Punch UID '{row_uid}' does not match deterministic hash '{computed_uid}'."
		)

	source_channel = (punch_row.get("source_channel") or "LAN Pull").strip() or "LAN Pull"
	canonical = build_canonical_event_dict(
		branch_id=branch_id,
		device_serial_number=device_serial,
		device_user_id=device_user_id,
		punch_time=punch_time_raw,
		punch_state_code=cint(punch_row.get("punch_state_code", 0)),
		verify_type_code=cint(punch_row.get("verify_type_code", 0)),
		branch_source_channel=source_channel,
		raw_payload=punch_row.get("raw_payload"),
	)
	payload_hash = compute_event_payload_hash(canonical)
	payload_json = canonical_json_bytes(canonical).decode("utf-8")

	wire_event = {
		"event_id": computed_uid,
		"punch_uid": computed_uid,
		**canonical,
		"payload_hash": payload_hash,
	}
	return canonical, wire_event, payload_json, payload_hash


def build_wire_event_from_outbox_row(
	outbox_row: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None, str | None]:
	"""Deserialize and integrity-check a stored ``Attendance Sync Outbox`` row into a Cloud wire event."""
	event_id = (outbox_row.get("name") or outbox_row.get("event_id") or "").strip()
	raw_json = outbox_row.get("payload_json")
	if not raw_json:
		return None, "CORRUPT_OUTBOX_PAYLOAD", "Missing payload_json on Attendance Sync Outbox row."

	try:
		parsed = json.loads(raw_json)
	except Exception:
		return None, "CORRUPT_OUTBOX_PAYLOAD", "Invalid JSON in Attendance Sync Outbox payload_json."

	if not isinstance(parsed, dict):
		return None, "CORRUPT_OUTBOX_PAYLOAD", "Outbox payload_json must decode to a JSON object."

	computed_hash = compute_event_payload_hash(parsed)
	stored_hash = (outbox_row.get("payload_hash") or "").strip().lower()
	if not _hashes_match(stored_hash, computed_hash):
		return (
			None,
			"OUTBOX_PAYLOAD_HASH_MISMATCH",
			f"Stored payload_hash mismatch for Outbox event '{event_id}'.",
		)

	try:
		expected_uid = compute_punch_uid(
			parsed.get("device_serial_number") or "",
			parsed.get("device_user_id") if parsed.get("device_user_id") is not None else "",
			parsed.get("punch_time") or "",
		)
	except Exception as exc:
		return None, "CORRUPT_OUTBOX_PAYLOAD", f"Outbox payload failed punch_uid verification: {exc}"

	if expected_uid != event_id:
		return (
			None,
			"OUTBOX_EVENT_ID_MISMATCH",
			f"Outbox event_id '{event_id}' does not match payload punch_uid '{expected_uid}'.",
		)

	wire_event = {
		"event_id": event_id,
		"punch_uid": event_id,
		**parsed,
		"payload_hash": computed_hash,
	}
	return wire_event, None, None


def update_local_punch_log_delivery_state(
	punch_uid: str,
	*,
	new_status: str | None = None,
	last_outcome_code: str | None = None,
	cloud_status: str | None = None,
	cloud_employee_checkin: str | None = None,
	direct_retry_count: int | None = None,
	last_direct_attempt_at: datetime | None = None,
	next_direct_retry_at: datetime | None = None,
	clear_next_direct_retry: bool = False,
	error_message: str | None = None,
	history_entry: dict[str, Any] | None = None,
	allow_downgrade_from_synced: bool = False,
	secrets_to_mask: Iterable[str | None] = (),
) -> bool:
	"""Safely update mutable delivery fields and append history on a local ``Biometric Punch Log``.

	Guarantees:
	- Never modifies any immutable biometric evidence field.
	- Never populates local ``employee``, ``employee_checkin``, or ``log_type``.
	- Never downgrades an already ``Synced to Cloud`` punch unless explicitly authorized.
	- Preserves append-only ``processing_history`` validated by ``BiometricPunchLog.validate()``.
	"""
	uid = (punch_uid or "").strip()
	if not uid or not frappe.db.exists("Biometric Punch Log", uid):
		return False

	doc = frappe.get_doc("Biometric Punch Log", uid)
	if doc.status == PUNCH_STATUS_SYNCED and not allow_downgrade_from_synced:
		if new_status is not None and new_status != PUNCH_STATUS_SYNCED:
			return False

	if new_status is not None:
		doc.status = new_status
	if last_outcome_code is not None:
		doc.last_outcome_code = str(last_outcome_code).strip()[:140]
	if cloud_status is not None:
		doc.cloud_status = str(cloud_status).strip()[:140]
	if cloud_employee_checkin is not None:
		doc.cloud_employee_checkin = str(cloud_employee_checkin).strip()[:140]
	if direct_retry_count is not None:
		doc.direct_retry_count = max(0, cint(direct_retry_count))
	if last_direct_attempt_at is not None:
		doc.last_direct_attempt_at = normalize_punch_time(last_direct_attempt_at)
	if clear_next_direct_retry:
		doc.next_direct_retry_at = None
	elif next_direct_retry_at is not None:
		doc.next_direct_retry_at = normalize_punch_time(next_direct_retry_at)
	if error_message is not None:
		doc.error_message = redact_transport_text(
			error_message,
			secrets_to_mask=secrets_to_mask,
			max_length=500,
		)
	if history_entry is not None:
		clean_entry = dict(history_entry)
		if "error_message" in clean_entry and clean_entry["error_message"]:
			clean_entry["error_message"] = redact_transport_text(
				str(clean_entry["error_message"]),
				secrets_to_mask=secrets_to_mask,
				max_length=400,
			)
		doc.processing_history = append_processing_history(doc.processing_history, clean_entry)

	doc.save(ignore_permissions=True)
	return True


def record_branch_run_log(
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
	secrets_to_mask: Iterable[str | None] = (),
) -> str:
	"""Insert an ``Attendance Sync Run Log`` entry for a Local Branch delivery/recovery run."""
	doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": run_type,
			"server_role": SERVER_ROLE_BRANCH,
			"branch_id": (branch_id or "").strip(),
			"status": status,
			"started_at": normalize_punch_time(started_at),
			"duration_ms": max(0, cint(duration_ms)),
			"records_fetched": max(0, cint(records_fetched)),
			"records_new": max(0, cint(records_new)),
			"records_synced": max(0, cint(records_synced)),
			"records_failed": max(0, cint(records_failed)),
			"message": redact_transport_text(message, secrets_to_mask=secrets_to_mask, max_length=2000),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def refresh_local_branch_watermarks_safely() -> int:
	"""Monotonically advance Local Branch ``Biometric Device.last_sync_watermark`` (``W_branch``).

	Never touches ``last_pulled_punch_time`` (device pull watermark) or
	``Shift Type.last_sync_of_checkin``.
	"""
	try:
		_bid, _mode, snapshots = collect_branch_watermark_snapshots(persist_local_watermark=True)
		return sum(1 for snap in snapshots if snap.advanced)
	except Exception:
		return 0


# ----------------------------------------------------------------------
# Idempotent Outbox Enqueue (Mode B Staging & Mode A Fallback Spill)
# ----------------------------------------------------------------------
def enqueue_punch_to_outbox(
	punch_row_or_uid: Mapping[str, Any] | str,
	*,
	delivery_origin: str = DELIVERY_ORIGIN_ASYNC_OUTBOX,
	branch_id: str | None = None,
	actor: str = "Administrator",
	reason: str | None = None,
	now_dt: datetime | None = None,
) -> dict[str, Any]:
	"""Idempotently enqueue one local ``Biometric Punch Log`` into ``Attendance Sync Outbox``.

	- Uses a MariaDB savepoint so duplicate-PK races (``1062``) never abort the caller's transaction.
	- Reconciles local ``Biometric Punch Log`` to ``Queued for Cloud`` (or ``Synced to Cloud``
	  if an existing Outbox row is already ``Synced``).
	- Does NOT commit internally; caller controls commit boundaries.
	"""
	origin = delivery_origin if delivery_origin in VALID_DELIVERY_ORIGINS else DELIVERY_ORIGIN_ASYNC_OUTBOX
	ref_now = normalize_punch_time(now_dt or now_datetime())

	if isinstance(punch_row_or_uid, str):
		uid = punch_row_or_uid.strip()
		punch_row = frappe.db.get_value(
			"Biometric Punch Log",
			uid,
			[
				"name",
				"punch_uid",
				"device",
				"device_serial_number",
				"branch_id",
				"device_user_id",
				"punch_time",
				"punch_state_code",
				"verify_type_code",
				"source_channel",
				"status",
				"raw_payload",
			],
			as_dict=True,
		)
		if not punch_row:
			return {
				"event_id": uid,
				"status": "NOT_FOUND",
				"outbox_status": None,
				"error_message": f"Biometric Punch Log '{uid}' not found.",
			}
	else:
		punch_row = dict(punch_row_or_uid)

	try:
		canonical, _wire, payload_json, payload_hash = build_wire_event_from_punch_row(
			punch_row,
			branch_id_override=branch_id,
		)
	except Exception as exc:
		fallback_uid = (punch_row.get("punch_uid") or punch_row.get("name") or "").strip()
		return {
			"event_id": fallback_uid,
			"status": "ERROR",
			"outbox_status": None,
			"error_message": redact_sensitive_text(str(exc), max_length=300),
		}

	event_id = compute_punch_uid(
		canonical["device_serial_number"],
		canonical["device_user_id"],
		canonical["punch_time"],
	)
	punch_dt = normalize_punch_time(canonical["punch_time"])

	sp_name = f"ob_enq_{secrets.token_hex(5)}"
	frappe.db.sql(f"SAVEPOINT `{sp_name}`")
	try:
		outbox_doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Outbox",
				"event_id": event_id,
				"branch_id": canonical["branch_id"],
				"device": punch_row.get("device"),
				"device_serial_number": canonical["device_serial_number"],
				"punch_log": event_id,
				"punch_time": punch_dt,
				"delivery_origin": origin,
				"status": OUTBOX_STATUS_PENDING,
				"retry_count": 0,
				"payload_hash": payload_hash,
				"payload_json": payload_json,
			}
		)
		outbox_doc.insert(ignore_permissions=True)
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")

		outcome_code = (
			"SPILLED_TO_OUTBOX" if origin == DELIVERY_ORIGIN_DIRECT_FALLBACK else "ENQUEUED_OUTBOX"
		)
		update_local_punch_log_delivery_state(
			event_id,
			new_status=PUNCH_STATUS_QUEUED,
			last_outcome_code=outcome_code,
			clear_next_direct_retry=True,
			history_entry={
				"event": outcome_code,
				"actor": actor,
				"timestamp": format_punch_time(ref_now),
				"delivery_origin": origin,
				"status": PUNCH_STATUS_QUEUED,
				"reason": redact_sensitive_text(reason or "", max_length=250) if reason else None,
			},
		)
		return {
			"event_id": event_id,
			"status": "ENQUEUED",
			"outbox_status": OUTBOX_STATUS_PENDING,
			"delivery_origin": origin,
			"payload_hash": payload_hash,
		}
	except Exception as exc:
		frappe.db.sql(f"ROLLBACK TO SAVEPOINT `{sp_name}`")
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		if _is_duplicate_entry_error(exc):
			rows = frappe.db.sql(
				"""
				SELECT `name`, `status`, `cloud_punch_status`, `cloud_employee_checkin`, `payload_hash`
				FROM `tabAttendance Sync Outbox`
				WHERE `name` = %s
				LOCK IN SHARE MODE
				""",
				(event_id,),
				as_dict=True,
			)
			existing = rows[0] if rows else None
			ex_status = existing.get("status") if existing else OUTBOX_STATUS_PENDING
			if ex_status == OUTBOX_STATUS_SYNCED:
				update_local_punch_log_delivery_state(
					event_id,
					new_status=PUNCH_STATUS_SYNCED,
					last_outcome_code="RECONCILED_EXISTING_OUTBOX_SYNCED",
					cloud_status=existing.get("cloud_punch_status") or "SYNCED",
					cloud_employee_checkin=existing.get("cloud_employee_checkin") or "",
					clear_next_direct_retry=True,
					error_message="",
					history_entry={
						"event": "RECONCILED_EXISTING_OUTBOX_SYNCED",
						"actor": actor,
						"timestamp": format_punch_time(ref_now),
						"status": PUNCH_STATUS_SYNCED,
					},
				)
			elif ex_status == OUTBOX_STATUS_DEAD_LETTER:
				update_local_punch_log_delivery_state(
					event_id,
					new_status=PUNCH_STATUS_ERROR,
					last_outcome_code="OUTBOX_DEAD_LETTER_EXISTING",
					clear_next_direct_retry=True,
					history_entry={
						"event": "OUTBOX_DEAD_LETTER_EXISTING",
						"actor": actor,
						"timestamp": format_punch_time(ref_now),
						"status": PUNCH_STATUS_ERROR,
					},
				)
			else:
				update_local_punch_log_delivery_state(
					event_id,
					new_status=PUNCH_STATUS_QUEUED,
					last_outcome_code="RECONCILED_EXISTING_OUTBOX",
					clear_next_direct_retry=True,
					history_entry={
						"event": "RECONCILED_EXISTING_OUTBOX",
						"actor": actor,
						"timestamp": format_punch_time(ref_now),
						"outbox_status": ex_status,
						"status": PUNCH_STATUS_QUEUED,
					},
				)
			return {
				"event_id": event_id,
				"status": "ALREADY_EXISTS",
				"outbox_status": ex_status,
				"payload_hash": existing.get("payload_hash") if existing else payload_hash,
			}

		return {
			"event_id": event_id,
			"status": "ERROR",
			"outbox_status": None,
			"error_message": redact_sensitive_text(str(exc), max_length=300),
		}


def enqueue_pending_punches_to_outbox(
	*,
	limit: int = DEFAULT_ENQUEUE_LIMIT,
	include_direct_failed: bool = True,
	branch_id: str | None = None,
	actor: str = "Administrator",
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""Enqueue staged local ``Pending`` (and orphaned ``Direct Push Failed``) punches into Outbox.

	Commits after processing the batch so Outbox rows are durable before any HTTP send.
	"""
	config = assert_local_branch_config(require_enabled=False)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	eff_branch_id = (branch_id or getattr(config, "branch_id", "") or "").strip()
	bounded_limit = max(1, min(2000, cint(limit or DEFAULT_ENQUEUE_LIMIT)))

	statuses = (
		(PUNCH_STATUS_PENDING, PUNCH_STATUS_DIRECT_FAILED)
		if include_direct_failed
		else (PUNCH_STATUS_PENDING,)
	)
	status_ph = ", ".join(["%s"] * len(statuses))

	params: list[Any] = list(statuses)
	branch_clause = ""
	if eff_branch_id:
		branch_clause = "AND `branch_id` = %s"
		params.append(eff_branch_id)
	params.append(bounded_limit)

	rows = frappe.db.sql(
		f"""
		SELECT `name`, `punch_uid`, `device`, `device_serial_number`, `branch_id`,
		       `device_user_id`, `punch_time`, `punch_state_code`, `verify_type_code`,
		       `source_channel`, `status`, `raw_payload`
		FROM `tabBiometric Punch Log`
		WHERE `status` IN ({status_ph})
		  {branch_clause}
		ORDER BY `punch_time` ASC, `creation` ASC
		LIMIT %s
		""",
		tuple(params),
		as_dict=True,
	)

	enqueued = 0
	already_exists = 0
	errors = 0
	results: list[dict[str, Any]] = []

	for row in rows:
		origin = (
			DELIVERY_ORIGIN_DIRECT_FALLBACK
			if row.get("status") == PUNCH_STATUS_DIRECT_FAILED
			else DELIVERY_ORIGIN_ASYNC_OUTBOX
		)
		res = enqueue_punch_to_outbox(
			row,
			delivery_origin=origin,
			branch_id=eff_branch_id or row.get("branch_id"),
			actor=actor,
			reason="Mode B enqueue" if origin == DELIVERY_ORIGIN_ASYNC_OUTBOX else "Mode switch recovery from Direct Push Failed",
			now_dt=ref_now,
		)
		results.append(res)
		if res["status"] == "ENQUEUED":
			enqueued += 1
		elif res["status"] == "ALREADY_EXISTS":
			already_exists += 1
		else:
			errors += 1

	if rows:
		frappe.db.commit()

	return {
		"status": "OK",
		"fetched": len(rows),
		"enqueued": enqueued,
		"already_exists": already_exists,
		"errors": errors,
		"results": results,
	}


# ----------------------------------------------------------------------
# Outbox Claim Transition Helpers (Fenced by claim_token)
# ----------------------------------------------------------------------
def _transition_outbox_row_to_retry_or_dead_letter(
	*,
	row: Mapping[str, Any],
	claim_token: str,
	ref_now: datetime,
	http_status: int,
	failure_class: str,
	error_code: str,
	error_message: str,
	max_retry_attempts: int,
	retry_after_seconds: int | None = None,
	force_dead_letter: bool = False,
	increment_retry: bool = True,
	secrets_to_mask: Iterable[str | None] = (),
	rand_fn: Callable[[], float] | None = None,
) -> tuple[str, bool]:
	"""Fenced transition of one leased ``Sending`` Outbox row to ``Retry`` or ``Dead Letter``.

	Returns ``(outcome_label, fenced_ok)`` where ``outcome_label`` is one of
	``"RETRY"``, ``"DEAD_LETTER"``, or ``"FENCED_OUT"``.
	"""
	eid = row["name"]
	prev_retry = max(0, cint(row.get("retry_count")))
	new_retry = prev_retry + 1 if increment_retry else prev_retry
	safe_err = redact_transport_text(
		f"{error_code}: {error_message}" if error_code else error_message,
		secrets_to_mask=secrets_to_mask,
		max_length=500,
	)

	should_dead_letter = force_dead_letter or (increment_retry and new_retry >= max_retry_attempts)
	if should_dead_letter:
		extra: dict[str, Any] = {
			"retry_count": new_retry,
			"next_retry_at": None,
			"last_http_status": cint(http_status),
			"last_error": safe_err,
		}
		fenced = complete_leased_row(
			"Attendance Sync Outbox",
			name=eid,
			claim_token=claim_token,
			expected_locked_status=OUTBOX_STATUS_SENDING,
			new_status=OUTBOX_STATUS_DEAD_LETTER,
			extra_fields=extra,
			now_dt=ref_now,
		)
		if not fenced:
			return "FENCED_OUT", False

		update_local_punch_log_delivery_state(
			row.get("punch_log") or eid,
			new_status=PUNCH_STATUS_ERROR,
			last_outcome_code=error_code or "OUTBOX_DEAD_LETTER",
			error_message=safe_err,
			secrets_to_mask=secrets_to_mask,
			history_entry={
				"event": "OUTBOX_DEAD_LETTER",
				"timestamp": format_punch_time(ref_now),
				"http_status": cint(http_status),
				"error_code": error_code,
				"error_message": safe_err,
				"retry_count": new_retry,
				"status": PUNCH_STATUS_ERROR,
			},
		)
		return "DEAD_LETTER", True

	next_retry = (
		ref_now
		if not increment_retry
		else compute_next_retry_at(
			new_retry,
			failure_class=failure_class,
			retry_after_seconds=retry_after_seconds,
			now_dt=ref_now,
			rand_fn=rand_fn,
		)
	)
	extra_retry: dict[str, Any] = {
		"next_retry_at": next_retry,
		"last_http_status": cint(http_status),
		"last_error": safe_err,
	}
	if increment_retry:
		extra_retry["retry_count"] = new_retry

	fenced = complete_leased_row(
		"Attendance Sync Outbox",
		name=eid,
		claim_token=claim_token,
		expected_locked_status=OUTBOX_STATUS_SENDING,
		new_status=OUTBOX_STATUS_RETRY,
		extra_fields=extra_retry,
		now_dt=ref_now,
	)
	if not fenced:
		return "FENCED_OUT", False
	return "RETRY", True


def _handle_outbox_http_413(
	*,
	valid_rows: list[dict[str, Any]],
	claim_token: str,
	ref_now: datetime,
	branch_id: str,
	error_code: str,
	error_message: str,
	secrets_to_mask: Iterable[str | None] = (),
) -> dict[str, Any]:
	"""Handle preflight or server HTTP 413 for a claimed Outbox batch with strict claim fencing.

	- ``N > 1``: release all claimed rows to ``Retry`` with ``next_retry_at = ref_now``
	  WITHOUT incrementing ``retry_count``, halve ``effective_batch_size``, and store a
	  15-minute Redis adaptive hint (never modifying ``Attendance Sync Config.batch_size``).
	- ``N == 1``: splitting is impossible; transition the single oversized row to
	  ``Dead Letter`` with ``SINGLE_ITEM_TOO_LARGE`` and mark local ``Biometric Punch Log``
	  as ``Error`` so sibling rows continue draining cleanly.
	"""
	n = len(valid_rows)
	fenced_conflicts = 0
	released_for_split = 0
	dead_lettered = 0
	new_batch_size: int | None = None

	if n > 1:
		new_batch_size = max(1, n // 2)
		safe_err = redact_transport_text(
			f"HTTP_413_SPLIT ({error_code}): batch of {n} exceeded size limit; splitting to {new_batch_size}. {error_message}",
			secrets_to_mask=secrets_to_mask,
			max_length=500,
		)
		for row in valid_rows:
			fenced = complete_leased_row(
				"Attendance Sync Outbox",
				name=row["name"],
				claim_token=claim_token,
				expected_locked_status=OUTBOX_STATUS_SENDING,
				new_status=OUTBOX_STATUS_RETRY,
				extra_fields={
					"next_retry_at": ref_now,
					"last_http_status": 413,
					"last_error": safe_err,
				},
				now_dt=ref_now,
			)
			if fenced:
				released_for_split += 1
			else:
				fenced_conflicts += 1
		frappe.db.commit()
		set_adaptive_batch_size_hint(
			branch_id,
			new_batch_size,
			ttl_seconds=ADAPTIVE_BATCH_SIZE_TTL_SECONDS,
		)
	elif n == 1:
		row = valid_rows[0]
		outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
			row=row,
			claim_token=claim_token,
			ref_now=ref_now,
			http_status=413,
			failure_class=FAILURE_PAYLOAD_TOO_LARGE,
			error_code="SINGLE_ITEM_TOO_LARGE",
			error_message=error_message or "Single event exceeds HTTP 413 payload limit.",
			max_retry_attempts=1,
			force_dead_letter=True,
			increment_retry=False,
			secrets_to_mask=secrets_to_mask,
		)
		if fenced_ok and outcome == "DEAD_LETTER":
			dead_lettered = 1
		else:
			fenced_conflicts = 1
		frappe.db.commit()

	return {
		"released_for_split": released_for_split,
		"dead_lettered": dead_lettered,
		"fenced_conflicts": fenced_conflicts,
		"new_batch_size": new_batch_size,
	}


# ----------------------------------------------------------------------
# Mode B Outbox Drain Worker (Always Active on Local Branch)
# ----------------------------------------------------------------------
def sync_outbox_to_cloud(
	*,
	batch_size: int | None = None,
	max_batches: int = DEFAULT_MAX_BATCHES_PER_RUN,
	lease_seconds: int | None = None,
	time_budget_seconds: float = DEFAULT_WORKER_TIME_BUDGET_SECONDS,
	enqueue_pending: bool | None = None,
	worker_id: str | None = None,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	rand_fn: Callable[[], float] | None = None,
	http_sender: Callable[..., Any] | None = None,
	record_run_log: bool = True,
	refresh_local_watermarks: bool = True,
	max_compressed_bytes: int = MAX_COMPRESSED_BODY_BYTES,
	max_decompressed_bytes: int = MAX_DECOMPRESSED_BODY_BYTES,
	before_send_hook: Callable[[str, list[str]], None] | None = None,
) -> dict[str, Any]:
	"""Reclaim expired Outbox leases, enqueue Mode B pending punches, and drain batches to Cloud HQ.

	Runs regardless of current ``delivery_mode`` so Direct Push Fallback rows and
	pre-mode-switch Outbox backlogs always drain cleanly to Cloud HQ.
	"""
	started_mono = time.monotonic()
	config = assert_local_branch_config(require_enabled=False)
	if not cint(getattr(config, "enabled", 0)):
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"enqueued": 0,
			"reclaimed": 0,
			"claimed": 0,
			"synced": 0,
			"retried": 0,
			"dead_lettered": 0,
			"split_events": 0,
			"fenced_conflicts": 0,
			"batches_sent": 0,
			"watermarks_advanced": 0,
			"run_log": None,
		}

	ref_now = normalize_punch_time(reference_now or now_datetime())
	delivery_mode = (getattr(config, "delivery_mode", "") or DELIVERY_MODE_OUTBOX).strip()

	# Enqueue local Pending + orphaned Direct Push Failed rows when in Mode B (or explicitly asked).
	should_enqueue = (delivery_mode == DELIVERY_MODE_OUTBOX) if enqueue_pending is None else bool(enqueue_pending)
	enq_summary = (
		enqueue_pending_punches_to_outbox(include_direct_failed=True, reference_now=ref_now)
		if should_enqueue
		else {"enqueued": 0, "already_exists": 0, "errors": 0}
	)

	# Reclaim expired Sending leases back to Retry and commit before claiming.
	reclaimed = reclaim_expired_leases(
		"Attendance Sync Outbox",
		locked_status=OUTBOX_STATUS_SENDING,
		reset_status=OUTBOX_STATUS_RETRY,
		now_dt=ref_now,
	)
	frappe.db.commit()

	cfg = transport_config or load_transport_config(require_enabled=True)
	secrets_to_mask = (cfg.api_key, cfg.api_secret)

	configured_batch = max(
		1,
		min(
			MAX_BATCH_EVENTS,
			cint(batch_size or getattr(config, "batch_size", DEFAULT_OUTBOX_BATCH_SIZE) or DEFAULT_OUTBOX_BATCH_SIZE),
		),
	)
	effective_batch_size = get_effective_batch_size(configured_batch, cfg.branch_id)
	eff_lease_seconds = max(
		MIN_OUTBOX_LEASE_SECONDS,
		cint(lease_seconds or (cfg.http_timeout_seconds + 90)),
	)
	max_retries = max(1, cint(cfg.max_retry_attempts or getattr(config, "max_retry_attempts", 10) or 10))
	bounded_max_batches = max(1, cint(max_batches or DEFAULT_MAX_BATCHES_PER_RUN))
	eff_worker = worker_id or f"branch_outbox::{os.getpid()}"

	claimed_total = 0
	synced_total = 0
	retried_total = 0
	dead_letter_total = 0
	fenced_total = 0
	split_events_total = 0
	batches_sent = 0
	last_failure_note = ""

	owned_session = build_http_session() if (http_sender is None and session is None) else None
	active_session = session or owned_session

	try:
		for _batch_idx in range(bounded_max_batches):
			if time_budget_seconds > 0 and (time.monotonic() - started_mono) >= time_budget_seconds:
				break

			claim_token, claimed_names = claim_batch_with_lease(
				"Attendance Sync Outbox",
				eligible_statuses=(OUTBOX_STATUS_PENDING, OUTBOX_STATUS_RETRY),
				locked_status=OUTBOX_STATUS_SENDING,
				worker_id=eff_worker,
				lease_seconds=eff_lease_seconds,
				limit=effective_batch_size,
				now_dt=ref_now,
			)
			# Commit lease claim BEFORE any network I/O so no InnoDB row locks span HTTP calls.
			frappe.db.commit()

			if not claimed_names:
				break

			claimed_total += len(claimed_names)

			placeholders = ", ".join(["%s"] * len(claimed_names))
			fetched_rows = frappe.db.sql(
				f"""
				SELECT `name`, `event_id`, `branch_id`, `device`, `device_serial_number`,
				       `punch_log`, `punch_time`, `delivery_origin`, `retry_count`,
				       `payload_hash`, `payload_json`
				FROM `tabAttendance Sync Outbox`
				WHERE `name` IN ({placeholders})
				""",
				tuple(claimed_names),
				as_dict=True,
			)
			row_by_name = {r["name"]: r for r in fetched_rows}
			ordered_rows = [row_by_name[n] for n in claimed_names if n in row_by_name]

			valid_rows: list[dict[str, Any]] = []
			valid_events: list[dict[str, Any]] = []
			corrupt_happened = False

			for row in ordered_rows:
				wire_ev, err_code, err_msg = build_wire_event_from_outbox_row(row)
				if wire_ev is None:
					corrupt_happened = True
					outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
						row=row,
						claim_token=claim_token,
						ref_now=ref_now,
						http_status=0,
						failure_class=FAILURE_CLIENT_REJECTED,
						error_code=err_code or "CORRUPT_OUTBOX_PAYLOAD",
						error_message=err_msg or "Corrupt Outbox payload.",
						max_retry_attempts=max_retries,
						force_dead_letter=True,
						increment_retry=False,
						secrets_to_mask=secrets_to_mask,
					)
					if fenced_ok and outcome == "DEAD_LETTER":
						dead_letter_total += 1
					else:
						fenced_total += 1
					continue
				valid_rows.append(row)
				valid_events.append(wire_ev)

			if corrupt_happened:
				frappe.db.commit()

			if not valid_rows:
				continue

			# Optional deterministic test hook strictly AFTER claim commit and BEFORE send/completion.
			if before_send_hook is not None:
				before_send_hook(claim_token, [r["name"] for r in valid_rows])

			batch_id = f"OB-{cfg.branch_id}-{secrets.token_hex(6)}"
			payload = {
				"branch_id": cfg.branch_id,
				"batch_id": batch_id,
				"delivery_origin": DELIVERY_ORIGIN_ASYNC_OUTBOX,
				"events": valid_events,
			}

			# Pre-flight size guard: split oversized batches locally before sending a doomed request.
			fits_limit, preflight_code, uncomp_len, wire_len = preflight_check_payload_size(
				payload,
				use_gzip=cfg.use_gzip,
				max_compressed_bytes=max_compressed_bytes,
				max_decompressed_bytes=max_decompressed_bytes,
			)
			if not fits_limit:
				split_res = _handle_outbox_http_413(
					valid_rows=valid_rows,
					claim_token=claim_token,
					ref_now=ref_now,
					branch_id=cfg.branch_id,
					error_code=preflight_code or "LOCAL_PAYLOAD_TOO_LARGE",
					error_message=(
						f"Preflight size check failed (uncompressed={uncomp_len}B, wire={wire_len}B)."
					),
					secrets_to_mask=secrets_to_mask,
				)
				split_events_total += split_res["released_for_split"]
				dead_letter_total += split_res["dead_lettered"]
				fenced_total += split_res["fenced_conflicts"]
				if split_res["new_batch_size"] is not None:
					effective_batch_size = split_res["new_batch_size"]
				continue

			batches_sent += 1
			resp: TransportResponse = post_signed_json(
				cfg,
				ENDPOINT_RECEIVE_BATCH,
				payload,
				session=active_session,
				clock_fn=clock_fn,
				nonce_fn=nonce_fn,
				http_sender=http_sender,
			)

			# Case 1: HTTP 413 (from Cloud HQ, Nginx proxy, or transport preflight)
			if resp.http_status == 413 or resp.should_split_batch:
				split_res = _handle_outbox_http_413(
					valid_rows=valid_rows,
					claim_token=claim_token,
					ref_now=ref_now,
					branch_id=cfg.branch_id,
					error_code=resp.error_code or "PAYLOAD_TOO_LARGE",
					error_message=resp.error_message or "Cloud HQ rejected batch with HTTP 413.",
					secrets_to_mask=secrets_to_mask,
				)
				split_events_total += split_res["released_for_split"]
				dead_letter_total += split_res["dead_lettered"]
				fenced_total += split_res["fenced_conflicts"]
				if split_res["new_batch_size"] is not None:
					effective_batch_size = split_res["new_batch_size"]
				continue

			# Case 2: HTTP 200 with structured per-item results list
			if resp.ok and isinstance(resp.data, dict) and isinstance(resp.data.get("results"), list):
				record_adaptive_batch_success(cfg.branch_id)
				by_id: dict[str, dict[str, Any]] = {}
				for item in resp.data["results"]:
					if isinstance(item, dict):
						item_eid = str(item.get("event_id") or "").strip()
						if item_eid:
							by_id[item_eid] = item

				for row in valid_rows:
					eid = row["name"]
					item = by_id.get(eid)

					# Partial/incomplete HTTP 200: missing event_id is NEVER marked Synced.
					if item is None:
						outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
							row=row,
							claim_token=claim_token,
							ref_now=ref_now,
							http_status=resp.http_status,
							failure_class=FAILURE_MALFORMED_RESPONSE,
							error_code="MISSING_FROM_CLOUD_RESPONSE",
							error_message=f"Cloud HQ HTTP 200 response omitted event_id '{eid}'.",
							max_retry_attempts=max_retries,
							secrets_to_mask=secrets_to_mask,
							rand_fn=rand_fn,
						)
						if not fenced_ok:
							fenced_total += 1
						elif outcome == "DEAD_LETTER":
							dead_letter_total += 1
						else:
							retried_total += 1
						continue

					item_status = str(item.get("status") or "").strip().upper()
					if item_status in CLOUD_BATCH_ACCEPTED_STATUSES:
						cloud_inbox_id = str(item.get("inbox_id") or eid).strip()[:140]
						cloud_punch_status = str(
							item.get("punch_outcome") or item.get("inbox_status") or item_status
						).strip()[:140]
						cloud_checkin = str(item.get("employee_checkin") or "").strip()[:140]

						fenced = complete_leased_row(
							"Attendance Sync Outbox",
							name=eid,
							claim_token=claim_token,
							expected_locked_status=OUTBOX_STATUS_SENDING,
							new_status=OUTBOX_STATUS_SYNCED,
							extra_fields={
								"synced_at": ref_now,
								"cloud_inbox_id": cloud_inbox_id,
								"cloud_punch_status": cloud_punch_status,
								"cloud_employee_checkin": cloud_checkin,
								"last_http_status": resp.http_status,
								"last_error": "",
							},
							now_dt=ref_now,
						)
						if not fenced:
							fenced_total += 1
							continue

						synced_total += 1
						update_local_punch_log_delivery_state(
							row.get("punch_log") or eid,
							new_status=PUNCH_STATUS_SYNCED,
							last_outcome_code=item_status,
							cloud_status=cloud_punch_status,
							cloud_employee_checkin=cloud_checkin,
							clear_next_direct_retry=True,
							error_message="",
							secrets_to_mask=secrets_to_mask,
							history_entry={
								"event": "OUTBOX_SYNCED_TO_CLOUD",
								"timestamp": format_punch_time(ref_now),
								"batch_id": batch_id,
								"cloud_status": item_status,
								"cloud_inbox_id": cloud_inbox_id,
								"cloud_employee_checkin": cloud_checkin or None,
								"status": PUNCH_STATUS_SYNCED,
							},
						)
					elif item_status == "PERMANENT_REJECTED":
						err_code = str(item.get("error_code") or "PERMANENT_REJECTED").strip()[:64]
						err_msg = str(item.get("error_message") or "Permanently rejected by Cloud HQ.")
						outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
							row=row,
							claim_token=claim_token,
							ref_now=ref_now,
							http_status=resp.http_status,
							failure_class=FAILURE_CLIENT_REJECTED,
							error_code=err_code,
							error_message=err_msg,
							max_retry_attempts=max_retries,
							force_dead_letter=True,
							increment_retry=False,
							secrets_to_mask=secrets_to_mask,
						)
						if not fenced_ok:
							fenced_total += 1
						else:
							dead_letter_total += 1
					else:
						# RETRYABLE_ERROR or unrecognized status -> retry safely (bounded).
						err_code = str(item.get("error_code") or item_status or "RETRYABLE_ERROR").strip()[:64]
						err_msg = str(
							item.get("error_message")
							or f"Cloud HQ returned retryable/unrecognized status '{item_status or '<empty>'}'."
						)
						outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
							row=row,
							claim_token=claim_token,
							ref_now=ref_now,
							http_status=resp.http_status,
							failure_class=FAILURE_SERVER_ERROR,
							error_code=err_code,
							error_message=err_msg,
							max_retry_attempts=max_retries,
							secrets_to_mask=secrets_to_mask,
							rand_fn=rand_fn,
						)
						if not fenced_ok:
							fenced_total += 1
						elif outcome == "DEAD_LETTER":
							dead_letter_total += 1
						else:
							retried_total += 1

				frappe.db.commit()
				continue

			# Case 3: Batch-level transport failure, non-200 HTTP error, or malformed 200 body
			batch_retryable = bool(resp.retryable) if not resp.ok else True
			batch_failure_class = resp.failure_class if not resp.ok else FAILURE_MALFORMED_RESPONSE
			batch_err_code = resp.error_code or (
				"MALFORMED_BATCH_RESPONSE" if resp.ok else batch_failure_class
			)
			batch_err_msg = resp.error_message or (
				"Cloud HQ HTTP 200 response missing valid 'results' array."
				if resp.ok
				else f"Cloud HQ batch delivery failed ({batch_failure_class})."
			)
			last_failure_note = redact_transport_text(
				f"{batch_err_code}: {batch_err_msg}",
				secrets_to_mask=secrets_to_mask,
				max_length=300,
			)

			for row in valid_rows:
				outcome, fenced_ok = _transition_outbox_row_to_retry_or_dead_letter(
					row=row,
					claim_token=claim_token,
					ref_now=ref_now,
					http_status=resp.http_status,
					failure_class=batch_failure_class,
					error_code=batch_err_code,
					error_message=batch_err_msg,
					max_retry_attempts=max_retries,
					retry_after_seconds=resp.retry_after_seconds,
					force_dead_letter=not batch_retryable,
					increment_retry=batch_retryable,
					secrets_to_mask=secrets_to_mask,
					rand_fn=rand_fn,
				)
				if not fenced_ok:
					fenced_total += 1
				elif outcome == "DEAD_LETTER":
					dead_letter_total += 1
				else:
					retried_total += 1

			frappe.db.commit()
			# Stop hammering Cloud HQ after a batch-level outage/auth/rate-limit failure in this tick.
			break
	finally:
		if owned_session is not None:
			owned_session.close()

	watermarks_advanced = 0
	if refresh_local_watermarks and synced_total > 0:
		watermarks_advanced = refresh_local_branch_watermarks_safely()
		frappe.db.commit()

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	run_log_name = None
	if record_run_log and (claimed_total > 0 or reclaimed > 0):
		failed_total = retried_total + dead_letter_total
		if failed_total == 0 and split_events_total == 0:
			run_status = "Success"
		elif synced_total > 0:
			run_status = "Partial"
		else:
			run_status = "Failed"

		msg = (
			f"reclaimed={reclaimed}; claimed={claimed_total}; synced={synced_total}; "
			f"retried={retried_total}; dead_letter={dead_letter_total}; "
			f"split_413={split_events_total}; fenced={fenced_total}; "
			f"effective_batch_size={effective_batch_size}; watermarks_advanced={watermarks_advanced}"
		)
		if last_failure_note:
			msg = f"{msg}; last_error={last_failure_note}"

		run_log_name = record_branch_run_log(
			run_type=RUN_TYPE_OUTBOX_BATCH_PUSH,
			branch_id=cfg.branch_id,
			status=run_status,
			started_at=ref_now,
			duration_ms=duration_ms,
			records_fetched=claimed_total,
			records_new=cint(enq_summary.get("enqueued")),
			records_synced=synced_total,
			records_failed=failed_total,
			message=msg,
			secrets_to_mask=secrets_to_mask,
		)
		frappe.db.commit()

	return {
		"status": "OK",
		"branch_id": cfg.branch_id,
		"enqueued": cint(enq_summary.get("enqueued")),
		"reclaimed": reclaimed,
		"claimed": claimed_total,
		"synced": synced_total,
		"retried": retried_total,
		"dead_lettered": dead_letter_total,
		"split_events": split_events_total,
		"fenced_conflicts": fenced_total,
		"batches_sent": batches_sent,
		"effective_batch_size": effective_batch_size,
		"watermarks_advanced": watermarks_advanced,
		"duration_ms": duration_ms,
		"run_log": run_log_name,
	}


# ----------------------------------------------------------------------
# Auditable System Manager Outbox Dead Letter Recovery (Internal Service)
# ----------------------------------------------------------------------
def retry_failed_outbox_entries(
	event_ids: list[str] | None = None,
	*,
	include_dead_letter: bool = False,
	limit: int = 100,
	note: str = "Manual Branch Outbox Dead Letter recovery",
) -> dict[str, Any]:
	"""Safely reset ``Failed`` / ``Dead Letter`` Outbox rows to ``Pending`` for re-delivery.

	Guarantees:
	- Strictly enforces System Manager role and ``Local Branch`` server role.
	- Locks selected rows with ``FOR UPDATE`` and rejects ``Synced``, ``Pending``,
	  ``Retry``, and actively leased ``Sending`` rows.
	- Verifies intact ``payload_json`` and ``payload_hash`` before re-queuing.
	- Preserves exact original ``event_id``, reconciles local ``Biometric Punch Log``
	  to ``Queued for Cloud``, and records an auditable ``Attendance Sync Run Log``.
	"""
	actor = assert_system_manager("Branch Outbox Dead Letter recovery")
	config = assert_local_branch_config(require_enabled=False)

	bounded_limit = max(1, min(MAX_DEAD_LETTER_RECOVERY_LIMIT, cint(limit or 100)))
	ref_now = normalize_punch_time(now_datetime())
	branch_id = (getattr(config, "branch_id", "") or "").strip()

	allowed_statuses = (
		(OUTBOX_STATUS_FAILED, OUTBOX_STATUS_DEAD_LETTER)
		if (include_dead_letter or event_ids)
		else (OUTBOX_STATUS_FAILED,)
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
			SELECT `name`, `status`, `punch_log`, `payload_json`, `payload_hash`
			FROM `tabAttendance Sync Outbox`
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
			SELECT `name`, `status`, `punch_log`, `payload_json`, `payload_hash`
			FROM `tabAttendance Sync Outbox`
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

		wire_ev, err_code, _err_msg = build_wire_event_from_outbox_row(row)
		if wire_ev is None:
			skipped.append({"event_id": eid, "reason": err_code or "PAYLOAD_INTEGRITY_FAILED"})
			continue

		frappe.db.sql(
			"""
			UPDATE `tabAttendance Sync Outbox`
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
			(OUTBOX_STATUS_PENDING, ref_now, eid),
		)
		update_local_punch_log_delivery_state(
			row.get("punch_log") or eid,
			new_status=PUNCH_STATUS_QUEUED,
			last_outcome_code="OUTBOX_MANUAL_RECOVERY",
			error_message="",
			history_entry={
				"event": "OUTBOX_MANUAL_RECOVERY",
				"actor": actor,
				"timestamp": format_punch_time(ref_now),
				"note": redact_sensitive_text(note, max_length=250),
				"status": PUNCH_STATUS_QUEUED,
			},
		)
		recovered.append(eid)

	run_log_name = None
	if recovered:
		run_log_name = record_branch_run_log(
			run_type=RUN_TYPE_OUTBOX_BATCH_PUSH,
			branch_id=branch_id,
			status="Success",
			started_at=ref_now,
			duration_ms=0,
			records_fetched=len(locked_rows),
			records_synced=len(recovered),
			records_failed=len(skipped),
			message=f"OUTBOX_DEAD_LETTER_RECOVERY by {actor}: recovered={len(recovered)}; note={note}",
		)

	return {
		"status": "OK",
		"actor": actor,
		"recovered_count": len(recovered),
		"recovered_event_ids": recovered,
		"skipped": skipped,
		"run_log": run_log_name,
	}
