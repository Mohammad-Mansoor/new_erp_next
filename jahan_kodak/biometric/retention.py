# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""D4 lifetime-deduplication retention engine for isolated biometric attendance sync.

Step 3.5 responsibilities:
- Implement the approved D4 retention policy without modifying any existing DocType
  schema or running database migrations:
  1. Preserve lifetime ``event_id`` primary keys and ``payload_hash`` SHA-256 digests
     on BOTH ``Attendance Sync Outbox`` and ``Attendance Sync Inbox`` forever so
     historical re-pulls, USB re-imports, and conflict checks always deduplicate safely.
  2. Clear ``payload_json = NULL`` ONLY on terminal rows older than ``log_retention_days``:
     - Local Branch: ``Attendance Sync Outbox`` where ``status = 'Synced'`` and
       ``synced_at < cutoff``.
     - Cloud HQ: ``Attendance Sync Inbox`` where ``status = 'Processed'`` and
       ``processed_at < cutoff``.
  3. Hard-delete ONLY ``Attendance Sync Run Log`` rows older than ``log_retention_days``
     (``started_at < cutoff``) in bounded chunks.
  4. NEVER modify or delete unresolved rows (``Pending``, ``Sending``, ``Received``,
     ``Processing``, ``Retry``, ``Failed``), ``Dead Letter`` rows, ``Biometric Punch Log``,
     ``Biometric Device``, ``Employee Checkin``, ``Attendance``, or ``Shift Type``.
- Bounded chunk execution with per-chunk commits and wall-clock time budgets.
- Fully idempotent on repeated execution and safe against concurrent status transitions.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.constants import (
	INBOX_STATUS_PROCESSED,
	OUTBOX_STATUS_SYNCED,
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	VALID_SERVER_ROLES,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)

RUN_TYPE_LOG_RETENTION = "Log Retention"

DEFAULT_RETENTION_DAYS = 90
MIN_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 3650

DEFAULT_RETENTION_CHUNK_SIZE = 500
MAX_RETENTION_CHUNK_SIZE = 2000
DEFAULT_MAX_CHUNKS_PER_RUN = 20
DEFAULT_RETENTION_TIME_BUDGET_SECONDS = 50.0


def _resolve_retention_days(retention_days: int | None, config: Any | None = None) -> int:
	"""Resolve retention window in days bounded strictly to ``[7, 3650]`` (default 90)."""
	raw = retention_days
	if raw is None and config is not None:
		raw = getattr(config, "log_retention_days", None)
	val = cint(raw) if raw is not None and cint(raw) > 0 else DEFAULT_RETENTION_DAYS
	return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, val))


def _bound_chunk_size(chunk_size: int | None) -> int:
	val = cint(chunk_size) if chunk_size is not None and cint(chunk_size) > 0 else DEFAULT_RETENTION_CHUNK_SIZE
	return max(1, min(MAX_RETENTION_CHUNK_SIZE, val))


def _bound_max_chunks(max_chunks: int | None) -> int:
	val = cint(max_chunks) if max_chunks is not None and cint(max_chunks) > 0 else DEFAULT_MAX_CHUNKS_PER_RUN
	return max(1, min(500, val))


def _remaining_budget_ok(started_mono: float, time_budget_seconds: float) -> bool:
	if time_budget_seconds <= 0:
		return True
	return (time.monotonic() - started_mono) < time_budget_seconds


def prune_synced_outbox_payloads(
	*,
	cutoff_dt: datetime,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""Clear ``payload_json = NULL`` on terminal ``Synced`` Outbox rows older than ``cutoff_dt``.

	Preserves ``event_id``, ``payload_hash``, ``punch_time``, ``synced_at``, and Cloud
	reference fields forever. Never touches ``Pending``, ``Sending``, ``Retry``, ``Failed``,
	or ``Dead Letter`` rows and never deletes any Outbox row.
	"""
	started_mono = time.monotonic()
	cutoff = normalize_punch_time(cutoff_dt)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	limit = _bound_chunk_size(chunk_size)
	chunks_cap = _bound_max_chunks(max_chunks)

	total_pruned = 0
	chunks_executed = 0
	has_more = False

	for _ in range(chunks_cap):
		if not _remaining_budget_ok(started_mono, time_budget_seconds):
			break

		rows = frappe.db.sql(
			"""
			SELECT `name`
			FROM `tabAttendance Sync Outbox`
			WHERE `status` = %s
			  AND `synced_at` IS NOT NULL
			  AND `synced_at` < %s
			  AND `payload_json` IS NOT NULL
			ORDER BY `synced_at` ASC, `name` ASC
			LIMIT %s
			""",
			(OUTBOX_STATUS_SYNCED, cutoff, limit),
		)
		names = [row[0] for row in rows]
		if not names:
			break

		placeholders = ", ".join(["%s"] * len(names))
		frappe.db.sql(
			f"""
			UPDATE `tabAttendance Sync Outbox`
			SET `payload_json` = NULL,
			    `modified` = %s
			WHERE `name` IN ({placeholders})
			  AND `status` = %s
			  AND `synced_at` IS NOT NULL
			  AND `synced_at` < %s
			  AND `payload_json` IS NOT NULL
			""",
			(ref_now, *names, OUTBOX_STATUS_SYNCED, cutoff),
		)
		affected = int(frappe.db._cursor.rowcount or 0)
		frappe.db.commit()

		total_pruned += affected
		chunks_executed += 1

		if len(names) < limit:
			break
	else:
		# Completed max_chunks full chunks; check if additional eligible rows remain.
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Outbox`
			WHERE `status` = %s
			  AND `synced_at` IS NOT NULL
			  AND `synced_at` < %s
			  AND `payload_json` IS NOT NULL
			LIMIT 1
			""",
			(OUTBOX_STATUS_SYNCED, cutoff),
		)
		has_more = bool(remaining)

	if not has_more and not _remaining_budget_ok(started_mono, time_budget_seconds):
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Outbox`
			WHERE `status` = %s
			  AND `synced_at` IS NOT NULL
			  AND `synced_at` < %s
			  AND `payload_json` IS NOT NULL
			LIMIT 1
			""",
			(OUTBOX_STATUS_SYNCED, cutoff),
		)
		has_more = bool(remaining)

	return {
		"pruned": total_pruned,
		"chunks": chunks_executed,
		"has_more": has_more,
	}


def prune_processed_inbox_payloads(
	*,
	cutoff_dt: datetime,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""Clear ``payload_json = NULL`` on terminal ``Processed`` Inbox rows older than ``cutoff_dt``.

	Preserves ``event_id``, ``payload_hash``, ``punch_log``, ``punch_outcome``,
	``employee_checkin``, and ``processed_at`` forever so duplicate/conflict detection
	remains intact indefinitely. Never touches ``Received``, ``Processing``, ``Retry``,
	``Failed``, or ``Dead Letter`` rows and never deletes any Inbox row.
	"""
	started_mono = time.monotonic()
	cutoff = normalize_punch_time(cutoff_dt)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	limit = _bound_chunk_size(chunk_size)
	chunks_cap = _bound_max_chunks(max_chunks)

	total_pruned = 0
	chunks_executed = 0
	has_more = False

	for _ in range(chunks_cap):
		if not _remaining_budget_ok(started_mono, time_budget_seconds):
			break

		rows = frappe.db.sql(
			"""
			SELECT `name`
			FROM `tabAttendance Sync Inbox`
			WHERE `status` = %s
			  AND `processed_at` IS NOT NULL
			  AND `processed_at` < %s
			  AND `payload_json` IS NOT NULL
			ORDER BY `processed_at` ASC, `name` ASC
			LIMIT %s
			""",
			(INBOX_STATUS_PROCESSED, cutoff, limit),
		)
		names = [row[0] for row in rows]
		if not names:
			break

		placeholders = ", ".join(["%s"] * len(names))
		frappe.db.sql(
			f"""
			UPDATE `tabAttendance Sync Inbox`
			SET `payload_json` = NULL,
			    `modified` = %s
			WHERE `name` IN ({placeholders})
			  AND `status` = %s
			  AND `processed_at` IS NOT NULL
			  AND `processed_at` < %s
			  AND `payload_json` IS NOT NULL
			""",
			(ref_now, *names, INBOX_STATUS_PROCESSED, cutoff),
		)
		affected = int(frappe.db._cursor.rowcount or 0)
		frappe.db.commit()

		total_pruned += affected
		chunks_executed += 1

		if len(names) < limit:
			break
	else:
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Inbox`
			WHERE `status` = %s
			  AND `processed_at` IS NOT NULL
			  AND `processed_at` < %s
			  AND `payload_json` IS NOT NULL
			LIMIT 1
			""",
			(INBOX_STATUS_PROCESSED, cutoff),
		)
		has_more = bool(remaining)

	if not has_more and not _remaining_budget_ok(started_mono, time_budget_seconds):
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Inbox`
			WHERE `status` = %s
			  AND `processed_at` IS NOT NULL
			  AND `processed_at` < %s
			  AND `payload_json` IS NOT NULL
			LIMIT 1
			""",
			(INBOX_STATUS_PROCESSED, cutoff),
		)
		has_more = bool(remaining)

	return {
		"pruned": total_pruned,
		"chunks": chunks_executed,
		"has_more": has_more,
	}


def delete_old_run_logs(
	*,
	cutoff_dt: datetime,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
) -> dict[str, Any]:
	"""Delete eligible ``Attendance Sync Run Log`` entries older than ``cutoff_dt`` in bounded chunks."""
	started_mono = time.monotonic()
	cutoff = normalize_punch_time(cutoff_dt)
	limit = _bound_chunk_size(chunk_size)
	chunks_cap = _bound_max_chunks(max_chunks)

	total_deleted = 0
	chunks_executed = 0
	has_more = False

	for _ in range(chunks_cap):
		if not _remaining_budget_ok(started_mono, time_budget_seconds):
			break

		rows = frappe.db.sql(
			"""
			SELECT `name`
			FROM `tabAttendance Sync Run Log`
			WHERE `started_at` < %s
			ORDER BY `started_at` ASC, `name` ASC
			LIMIT %s
			""",
			(cutoff, limit),
		)
		names = [row[0] for row in rows]
		if not names:
			break

		placeholders = ", ".join(["%s"] * len(names))
		frappe.db.sql(
			f"""
			DELETE FROM `tabAttendance Sync Run Log`
			WHERE `name` IN ({placeholders})
			  AND `started_at` < %s
			""",
			(*names, cutoff),
		)
		affected = int(frappe.db._cursor.rowcount or 0)
		frappe.db.commit()

		total_deleted += affected
		chunks_executed += 1

		if len(names) < limit:
			break
	else:
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Run Log`
			WHERE `started_at` < %s
			LIMIT 1
			""",
			(cutoff,),
		)
		has_more = bool(remaining)

	if not has_more and not _remaining_budget_ok(started_mono, time_budget_seconds):
		remaining = frappe.db.sql(
			"""
			SELECT 1
			FROM `tabAttendance Sync Run Log`
			WHERE `started_at` < %s
			LIMIT 1
			""",
			(cutoff,),
		)
		has_more = bool(remaining)

	return {
		"deleted": total_deleted,
		"chunks": chunks_executed,
		"has_more": has_more,
	}


def run_attendance_retention(
	*,
	retention_days: int | None = None,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
	record_run_log: bool = True,
	require_enabled: bool = True,
) -> dict[str, Any]:
	"""Execute one bounded, role-aware D4 retention pass respecting ``Attendance Sync Config``.

	- Revalidates ``enabled`` and ``server_role`` before performing any work.
	- Local Branch prunes terminal ``Synced`` Outbox ``payload_json`` + deletes old Run Logs.
	- Cloud HQ prunes terminal ``Processed`` Inbox ``payload_json`` + deletes old Run Logs.
	- Preserves lifetime ``event_id`` PKs, ``payload_hash``, unresolved/Dead Letter rows,
	  ``Biometric Punch Log``, ``Employee Checkin``, and ``Shift Type``.
	"""
	started_mono = time.monotonic()

	if require_enabled and not cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0):
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"server_role": None,
			"retention_days": None,
			"cutoff": None,
			"outbox_payloads_pruned": 0,
			"inbox_payloads_pruned": 0,
			"run_logs_deleted": 0,
			"has_more": False,
			"duration_ms": 0,
			"run_log": None,
		}

	config = frappe.get_single("Attendance Sync Config")
	server_role = (getattr(config, "server_role", "") or "").strip()
	if server_role not in VALID_SERVER_ROLES:
		return {
			"status": "Skipped",
			"reason": "INVALID_SERVER_ROLE",
			"server_role": server_role or None,
			"retention_days": None,
			"cutoff": None,
			"outbox_payloads_pruned": 0,
			"inbox_payloads_pruned": 0,
			"run_logs_deleted": 0,
			"has_more": False,
			"duration_ms": 0,
			"run_log": None,
		}

	eff_days = _resolve_retention_days(retention_days, config)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	cutoff_dt = ref_now - timedelta(days=eff_days)
	eff_chunk = _bound_chunk_size(chunk_size)
	eff_max_chunks = _bound_max_chunks(max_chunks)

	outbox_res = {"pruned": 0, "chunks": 0, "has_more": False}
	inbox_res = {"pruned": 0, "chunks": 0, "has_more": False}

	def _left_budget() -> float:
		if time_budget_seconds <= 0:
			return 0.0
		return max(0.0, time_budget_seconds - (time.monotonic() - started_mono))

	if server_role == SERVER_ROLE_BRANCH:
		outbox_res = prune_synced_outbox_payloads(
			cutoff_dt=cutoff_dt,
			chunk_size=eff_chunk,
			max_chunks=eff_max_chunks,
			time_budget_seconds=_left_budget() if time_budget_seconds > 0 else 0.0,
			reference_now=ref_now,
		)
	elif server_role == SERVER_ROLE_CLOUD:
		inbox_res = prune_processed_inbox_payloads(
			cutoff_dt=cutoff_dt,
			chunk_size=eff_chunk,
			max_chunks=eff_max_chunks,
			time_budget_seconds=_left_budget() if time_budget_seconds > 0 else 0.0,
			reference_now=ref_now,
		)

	run_logs_res = {"deleted": 0, "chunks": 0, "has_more": False}
	if time_budget_seconds <= 0 or _left_budget() > 0:
		run_logs_res = delete_old_run_logs(
			cutoff_dt=cutoff_dt,
			chunk_size=eff_chunk,
			max_chunks=eff_max_chunks,
			time_budget_seconds=_left_budget() if time_budget_seconds > 0 else 0.0,
		)

	outbox_pruned = cint(outbox_res["pruned"])
	inbox_pruned = cint(inbox_res["pruned"])
	run_logs_deleted = cint(run_logs_res["deleted"])
	has_more = bool(outbox_res["has_more"] or inbox_res["has_more"] or run_logs_res["has_more"])
	total_actions = outbox_pruned + inbox_pruned + run_logs_deleted
	duration_ms = int((time.monotonic() - started_mono) * 1000)

	run_log_name = None
	if record_run_log and total_actions > 0:
		branch_id = (getattr(config, "branch_id", "") or "").strip() if server_role == SERVER_ROLE_BRANCH else ""
		msg = (
			f"retention_days={eff_days}; cutoff={format_punch_time(cutoff_dt)}; "
			f"outbox_payloads_pruned={outbox_pruned}; inbox_payloads_pruned={inbox_pruned}; "
			f"run_logs_deleted={run_logs_deleted}; has_more={has_more}"
		)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Run Log",
				"run_type": RUN_TYPE_LOG_RETENTION,
				"server_role": server_role,
				"branch_id": branch_id,
				"status": "Success",
				"started_at": ref_now,
				"duration_ms": max(0, duration_ms),
				"records_fetched": total_actions,
				"records_synced": total_actions,
				"records_failed": 0,
				"message": redact_sensitive_text(msg, max_length=2000),
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		run_log_name = doc.name

	return {
		"status": "OK",
		"server_role": server_role,
		"retention_days": eff_days,
		"cutoff": format_punch_time(cutoff_dt),
		"outbox_payloads_pruned": outbox_pruned,
		"inbox_payloads_pruned": inbox_pruned,
		"run_logs_deleted": run_logs_deleted,
		"outbox_chunks": cint(outbox_res["chunks"]),
		"inbox_chunks": cint(inbox_res["chunks"]),
		"run_log_chunks": cint(run_logs_res["chunks"]),
		"has_more": has_more,
		"duration_ms": duration_ms,
		"run_log": run_log_name,
	}
