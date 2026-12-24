# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Cloud HQ HRMS Attendance Completion engine (Phase 4 — Steps 4.1 & 4.2).

Responsibilities:
- Step 4.1 — Safe Shift Watermark Advancement & On-Demand HRMS Delegation:
  - Evaluate and safely advance ``Shift Type.last_sync_of_checkin`` strictly on
    ``Cloud (HQ)`` servers from per-device Cloud durable processing watermarks
    (``W_cloud`` = ``Biometric Device.last_sync_watermark``).
  - Enforce all 9 approved safety gates before advancing any ``Shift Type``:
    1. ``Attendance Sync Config`` gate: ``server_role == 'Cloud (HQ)'``,
       ``enabled == 1``, and ``auto_advance_shift_last_sync == 1``.
    2. ``Shift Type`` gate: ``enable_auto_attendance == 1`` and
       ``process_attendance_after`` set.
    3. HRMS wall-clock conflict guard: refuse to advance and surface
       ``HRMS_AUTO_UPDATE_CONFLICT`` whenever ``Shift Type.auto_update_last_sync == 1``.
    4. Linked enabled devices gate: require >= 1 enabled ``Biometric Device`` linked
       via ``Biometric Device Shift`` (non-biometric shifts stay untouched).
    5. Complete watermark initialization gate: hold if ANY linked enabled device has
       ``last_sync_watermark IS NULL``.
    6. Multi-device durable frontier: ``base_candidate = MIN(W_cloud)`` across all
       linked enabled devices, transparently reporting ``Offline`` and ``Stale`` devices.
    7. Conservative unprocessed pipeline backlog cap: never advance at or past ANY
       unresolved ``Attendance Sync Inbox`` row (``Received``, ``Processing``, ``Retry``,
       ``Failed``, ``Dead Letter``) or ``Pending`` ``Biometric Punch Log`` row for any
       linked device OR any D1 unregistered device (``device IS NULL``) on the same
       branch(es). ``Failed`` and ``Dead Letter`` rows are NEVER silently ignored.
    8. Future clock-skew protection: cap ``safe_watermark <= reference_now``.
    9. Strict monotonicity: ``Shift Type.last_sync_of_checkin`` NEVER moves backwards.
  - Provide an independently locked, Cloud-only HRMS Auto Attendance coordinator
    (``run_cloud_auto_attendance``) that delegates strictly to unmodified HRMS v15
    ``ShiftType.process_auto_attendance()`` without reimplementing attendance rules
    or overwriting/cancelling/deleting existing ``Attendance`` records.
  - Record structured ``Attendance Sync Run Log`` entries (``Shift Watermark Advance``).
- Step 4.2 — Read-Only Exception Diagnostics & Audited Non-Destructive Recovery:
  - ``get_attendance_completion_exceptions()``: read-only, bounded, index-backed Cloud HQ
    diagnostics for late biometric punches, skipped check-ins, existing Attendance
    conflicts, missing/invalid/ambiguous/off-shift check-ins, unresolved Inbox/Punch Log
    events, watermark holds, and authoritative non-biometric shared-shift advisories,
    structurally excluding manual/mobile check-ins.
  - ``refresh_unassigned_biometric_checkin_shifts()``: audited, locked POST helper
    delegating strictly to HRMS ``EmployeeCheckin.fetch_shift()`` for unambiguous
    biometric-origin check-ins without guessing or overwriting valid shifts.
  - ``requeue_skipped_biometric_checkins()``: audited, locked POST helper that verifies
    skip cause and absence of active Attendance conflicts before resetting
    ``skip_auto_attendance = 0`` with append-only history attribution.

Architectural invariants:
- Strictly ``Cloud (HQ)`` only; ``Local Branch`` servers fast-exit with zero Redis
  activity and never create ``Employee Checkin`` or ``Attendance`` records.
- Zero modifications to HRMS, ERPNext, Frappe, ``jk_sync``, or Phase 1-3 contracts.
- Never mutates ``Shift Type.auto_update_last_sync`` or existing ``Attendance``.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, get_system_timezone, now_datetime
from hrms.hr.doctype.shift_assignment.shift_assignment import (
	get_actual_start_end_datetime_of_shift,
	get_shift_details,
	get_shifts_for_date,
)

from jahan_kodak.biometric.constants import (
	INBOX_STATUS_DEAD_LETTER,
	INBOX_STATUS_FAILED,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_PROCESSED,
	PUNCH_STATUS_UNMAPPED,
	SERVER_ROLE_CLOUD,
	STRICT_LOG_TYPE_SHIFT_MODE,
	append_processing_history,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.locks import site_redis_lock
from jahan_kodak.biometric.watermark import UNPROCESSED_INBOX_STATUSES

RUN_TYPE_SHIFT_WATERMARK_ADVANCE = "Shift Watermark Advance"
DEFAULT_SITE_TIMEZONE = "Asia/Kabul"

# Independent site-scoped Redis locks (isolated from Phase 2, Phase 3 Inbox, and jk_sync).
LOCK_CLOUD_SHIFT_WATERMARK = "hrms_completion::shift_watermark_advance"
LOCK_CLOUD_HRMS_ATTENDANCE = "hrms_completion::auto_attendance"
LOCK_CLOUD_SHIFT_REFRESH = "hrms_completion::refresh_checkin_shifts"
LOCK_CLOUD_REQUEUE_SKIPPED = "hrms_completion::requeue_skipped_checkins"

DEFAULT_SHIFT_WATERMARK_LOCK_TIMEOUT = 120
DEFAULT_HRMS_ATTENDANCE_LOCK_TIMEOUT = 300
DEFAULT_RECOVERY_LOCK_TIMEOUT = 120

DEFAULT_DIAGNOSTIC_LOOKBACK_DAYS = 30
MAX_DIAGNOSTIC_LOOKBACK_DAYS = 365
DEFAULT_DIAGNOSTIC_LIMIT = 100
MAX_DIAGNOSTIC_LIMIT = 500
DEFAULT_RECOVERY_LIMIT = 100
MAX_RECOVERY_LIMIT = 200

AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES = frozenset({"System Manager", "HR Manager"})


@dataclass(frozen=True)
class ShiftWatermarkEvaluation:
	"""Structured, auditable evaluation of a single ``Shift Type`` watermark."""

	shift_type: str
	eligible: bool
	advanced: bool
	action: str
	reason: str
	previous_last_sync: datetime | None = None
	base_min_device_watermark: datetime | None = None
	safe_watermark: datetime | None = None
	linked_device_count: int = 0
	linked_devices: tuple[dict[str, Any], ...] = ()
	offline_devices: tuple[str, ...] = ()
	stale_devices: tuple[str, ...] = ()
	missing_watermark_devices: tuple[str, ...] = ()
	unprocessed_inbox_count: int = 0
	failed_or_dead_letter_inbox_count: int = 0
	unregistered_branch_inbox_count: int = 0
	pending_punch_log_count: int = 0
	oldest_unprocessed_punch_time: datetime | None = None
	capped_by_backlog: bool = False
	capped_by_reference_now: bool = False
	hrms_auto_update_conflict: bool = False
	warnings: tuple[str, ...] = ()

	def to_dict(self) -> dict[str, Any]:
		return {
			"shift_type": self.shift_type,
			"eligible": self.eligible,
			"advanced": self.advanced,
			"action": self.action,
			"reason": self.reason,
			"previous_last_sync": (
				format_punch_time(self.previous_last_sync) if self.previous_last_sync else None
			),
			"base_min_device_watermark": (
				format_punch_time(self.base_min_device_watermark)
				if self.base_min_device_watermark
				else None
			),
			"safe_watermark": format_punch_time(self.safe_watermark) if self.safe_watermark else None,
			"linked_device_count": self.linked_device_count,
			"linked_devices": list(self.linked_devices),
			"offline_devices": list(self.offline_devices),
			"stale_devices": list(self.stale_devices),
			"missing_watermark_devices": list(self.missing_watermark_devices),
			"unprocessed_inbox_count": self.unprocessed_inbox_count,
			"failed_or_dead_letter_inbox_count": self.failed_or_dead_letter_inbox_count,
			"unregistered_branch_inbox_count": self.unregistered_branch_inbox_count,
			"pending_punch_log_count": self.pending_punch_log_count,
			"oldest_unprocessed_punch_time": (
				format_punch_time(self.oldest_unprocessed_punch_time)
				if self.oldest_unprocessed_punch_time
				else None
			),
			"capped_by_backlog": self.capped_by_backlog,
			"capped_by_reference_now": self.capped_by_reference_now,
			"hrms_auto_update_conflict": self.hrms_auto_update_conflict,
			"warnings": list(self.warnings),
		}


# ----------------------------------------------------------------------
# Internal Role, Config & Parsing Helpers
# ----------------------------------------------------------------------
def _safe_parse_dt(value: datetime | str | None) -> datetime | None:
	if not value:
		return None
	try:
		return normalize_punch_time(value)
	except Exception:
		return None


def _read_cloud_completion_gate() -> tuple[bool, str, bool]:
	"""Lightweight config read with zero Redis calls: ``(enabled, server_role, auto_advance)``."""
	enabled = bool(cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0))
	if not enabled:
		return False, "", False
	server_role = (frappe.db.get_single_value("Attendance Sync Config", "server_role") or "").strip()
	auto_advance = bool(
		cint(frappe.db.get_single_value("Attendance Sync Config", "auto_advance_shift_last_sync") or 0)
	)
	return True, server_role, auto_advance


def _assert_cloud_role_for_api(*, require_enabled: bool = True) -> dict[str, Any]:
	enabled = bool(cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0))
	server_role = (frappe.db.get_single_value("Attendance Sync Config", "server_role") or "").strip()
	auto_advance = bool(
		cint(frappe.db.get_single_value("Attendance Sync Config", "auto_advance_shift_last_sync") or 0)
	)
	if server_role != SERVER_ROLE_CLOUD:
		frappe.throw(
			_(
				"Cloud HRMS attendance completion is permitted only when Server Role is '{0}' (current: '{1}')."
			).format(SERVER_ROLE_CLOUD, server_role or "<unset>"),
			frappe.PermissionError,
		)
	if require_enabled and not enabled:
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	return {
		"enabled": enabled,
		"server_role": server_role,
		"auto_advance_shift_last_sync": auto_advance,
	}


def _assert_roles(allowed_roles: frozenset[str], action_label: str) -> str:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required for {0}.").format(action_label), frappe.PermissionError)
	if user == "Administrator":
		return user
	roles = set(frappe.get_roles(user))
	if not (roles & allowed_roles):
		frappe.throw(
			_("Insufficient permissions for {0}.").format(action_label),
			frappe.PermissionError,
		)
	return user


def _normalize_shift_type_arg(shift_types: list[str] | tuple[str, ...] | str | None) -> list[str] | None:
	if shift_types is None:
		return None
	if isinstance(shift_types, str):
		raw = shift_types.strip()
		if not raw:
			return None
		if raw.startswith("["):
			parsed = json.loads(raw)
			if not isinstance(parsed, list):
				frappe.throw(_("shift_type JSON payload must be a list of Shift Type names."))
			items = parsed
		else:
			items = [raw]
	elif isinstance(shift_types, (list, tuple, set)):
		items = list(shift_types)
	else:
		frappe.throw(_("shift_types must be a Shift Type name or list of names."))

	cleaned = sorted({str(item).strip() for item in items if str(item or "").strip()})
	return cleaned or None


def _discover_biometric_linked_shift_types() -> list[str]:
	"""Return distinct Shift Type names linked to >= 1 enabled Biometric Device in deterministic order."""
	rows = frappe.db.sql(
		"""
		SELECT DISTINCT bds.`shift_type`
		FROM `tabBiometric Device Shift` AS bds
		INNER JOIN `tabBiometric Device` AS bd
		        ON bd.`name` = bds.`parent`
		       AND bds.`parenttype` = 'Biometric Device'
		WHERE bd.`enabled` = 1
		  AND IFNULL(bds.`shift_type`, '') != ''
		ORDER BY bds.`shift_type` ASC
		"""
	)
	return [row[0] for row in rows if row and row[0]]


def _record_completion_run_log(
	*,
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
			"run_type": RUN_TYPE_SHIFT_WATERMARK_ADVANCE,
			"server_role": SERVER_ROLE_CLOUD,
			"branch_id": "",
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
# Current-Read Queries (MariaDB REPEATABLE READ Safe)
# ----------------------------------------------------------------------
def _query_linked_enabled_devices(shift_type_name: str, *, locking_read: bool = True) -> list[dict[str, Any]]:
	lock_clause = "LOCK IN SHARE MODE" if locking_read else ""
	rows = frappe.db.sql(
		f"""
		SELECT DISTINCT
			bd.`name`,
			bd.`serial_number`,
			bd.`branch_id`,
			bd.`connection_status`,
			bd.`last_sync_watermark`
		FROM `tabBiometric Device Shift` AS bds
		INNER JOIN `tabBiometric Device` AS bd
		        ON bd.`name` = bds.`parent`
		       AND bds.`parenttype` = 'Biometric Device'
		WHERE bds.`shift_type` = %s
		  AND bd.`enabled` = 1
		ORDER BY bd.`name` ASC
		{lock_clause}
		""",
		(shift_type_name,),
		as_dict=True,
	)
	return list(rows or [])


def _query_shift_pipeline_backlog(
	linked_serials: list[str],
	linked_branch_ids: list[str],
	*,
	locking_read: bool = True,
) -> dict[str, Any]:
	"""Query conservative unprocessed Inbox and Pending Punch Log bounds for a shift's devices/branches.

	Covers:
	- Every unresolved ``Attendance Sync Inbox`` status (``Received``, ``Processing``,
	  ``Retry``, ``Failed``, ``Dead Letter``) for registered linked devices OR D1
	  unregistered devices (``device IS NULL``) belonging to the same branch(es).
	- Every ``Pending`` ``Biometric Punch Log`` for registered linked devices OR D1
	  unregistered devices on the same branch(es).

	``Failed`` and ``Dead Letter`` rows are NEVER silently skipped; they are counted
	and included in ``oldest_unprocessed_punch_time`` so the shift watermark cannot
	advance across unresolved punches.
	"""
	if not linked_serials and not linked_branch_ids:
		return {
			"unprocessed_inbox_count": 0,
			"failed_or_dead_letter_inbox_count": 0,
			"unregistered_branch_inbox_count": 0,
			"pending_punch_log_count": 0,
			"oldest_unprocessed_punch_time": None,
			"has_unresolved_missing_timestamp": False,
		}

	lock_clause = "LOCK IN SHARE MODE" if locking_read else ""
	scope_clauses: list[str] = []
	scope_params: list[Any] = []

	if linked_serials:
		sn_ph = ", ".join(["%s"] * len(linked_serials))
		scope_clauses.append(f"`device_serial_number` IN ({sn_ph})")
		scope_params.extend(linked_serials)
	if linked_branch_ids:
		br_ph = ", ".join(["%s"] * len(linked_branch_ids))
		scope_clauses.append(f"((`device` IS NULL OR `device` = '') AND `branch_id` IN ({br_ph}))")
		scope_params.extend(linked_branch_ids)

	scope_sql = " OR ".join(scope_clauses)
	inbox_status_ph = ", ".join(["%s"] * len(UNPROCESSED_INBOX_STATUSES))

	inbox_rows = frappe.db.sql(
		f"""
		SELECT
			COUNT(*) AS total_cnt,
			MIN(`punch_time`) AS oldest_ts,
			SUM(CASE WHEN `status` IN (%s, %s) THEN 1 ELSE 0 END) AS failed_dl_cnt,
			SUM(CASE WHEN (`device` IS NULL OR `device` = '') THEN 1 ELSE 0 END) AS unreg_cnt,
			SUM(CASE WHEN `punch_time` IS NULL THEN 1 ELSE 0 END) AS null_ts_cnt
		FROM `tabAttendance Sync Inbox`
		WHERE `status` IN ({inbox_status_ph})
		  AND ({scope_sql})
		{lock_clause}
		""",
		(
			INBOX_STATUS_FAILED,
			INBOX_STATUS_DEAD_LETTER,
			*UNPROCESSED_INBOX_STATUSES,
			*scope_params,
		),
		as_dict=True,
	)
	ib = inbox_rows[0] if inbox_rows else {}
	inbox_cnt = cint(ib.get("total_cnt"))
	failed_dl_cnt = cint(ib.get("failed_dl_cnt"))
	unreg_cnt = cint(ib.get("unreg_cnt"))
	inbox_null_ts = cint(ib.get("null_ts_cnt"))
	oldest_inbox = _safe_parse_dt(ib.get("oldest_ts"))

	punch_rows = frappe.db.sql(
		f"""
		SELECT
			COUNT(*) AS pending_cnt,
			MIN(`punch_time`) AS oldest_ts,
			SUM(CASE WHEN `punch_time` IS NULL THEN 1 ELSE 0 END) AS null_ts_cnt
		FROM `tabBiometric Punch Log`
		WHERE `status` = %s
		  AND ({scope_sql})
		{lock_clause}
		""",
		(PUNCH_STATUS_PENDING, *scope_params),
		as_dict=True,
	)
	pl = punch_rows[0] if punch_rows else {}
	pending_cnt = cint(pl.get("pending_cnt"))
	punch_null_ts = cint(pl.get("null_ts_cnt"))
	oldest_pending = _safe_parse_dt(pl.get("oldest_ts"))

	ts_candidates = [dt for dt in (oldest_inbox, oldest_pending) if dt is not None]
	oldest_unprocessed = min(ts_candidates) if ts_candidates else None
	has_unresolved_missing_ts = (inbox_null_ts + punch_null_ts) > 0

	return {
		"unprocessed_inbox_count": inbox_cnt,
		"failed_or_dead_letter_inbox_count": failed_dl_cnt,
		"unregistered_branch_inbox_count": unreg_cnt,
		"pending_punch_log_count": pending_cnt,
		"oldest_unprocessed_punch_time": oldest_unprocessed,
		"has_unresolved_missing_timestamp": has_unresolved_missing_ts,
	}


# ----------------------------------------------------------------------
# Core Evaluation & Safe Monotonic Shift Watermark Advancement
# ----------------------------------------------------------------------
def _evaluate_shift_row(
	shift_row: dict[str, Any],
	*,
	reference_now: datetime,
	locking_read: bool = True,
) -> ShiftWatermarkEvaluation:
	"""Evaluate all safety gates for a loaded ``Shift Type`` row."""
	shift_name = shift_row["name"]
	prev_last_sync = _safe_parse_dt(shift_row.get("last_sync_of_checkin"))

	# Gate 2: Shift Auto Attendance configuration
	if not cint(shift_row.get("enable_auto_attendance")):
		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="AUTO_ATTENDANCE_DISABLED",
			previous_last_sync=prev_last_sync,
			safe_watermark=prev_last_sync,
		)

	if not shift_row.get("process_attendance_after"):
		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="MISSING_PROCESS_ATTENDANCE_AFTER",
			previous_last_sync=prev_last_sync,
			safe_watermark=prev_last_sync,
		)

	# Gate 3: HRMS built-in wall-clock updater conflict guard
	if cint(shift_row.get("auto_update_last_sync")):
		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action="CONFLICT",
			reason="HRMS_AUTO_UPDATE_CONFLICT",
			previous_last_sync=prev_last_sync,
			safe_watermark=prev_last_sync,
			hrms_auto_update_conflict=True,
			warnings=(
				f"Shift Type '{shift_name}' has HRMS auto_update_last_sync enabled; "
				"disable HRMS wall-clock auto-update on multi-branch biometric shifts to prevent premature Absent marking.",
			),
		)

	# Gate 4: Linked enabled devices
	devices = _query_linked_enabled_devices(shift_name, locking_read=locking_read)
	if not devices:
		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="NO_LINKED_ENABLED_DEVICES",
			previous_last_sync=prev_last_sync,
			safe_watermark=prev_last_sync,
		)

	device_summaries: list[dict[str, Any]] = []
	offline_devices: list[str] = []
	stale_devices: list[str] = []
	missing_wm_devices: list[str] = []
	device_watermarks: list[datetime] = []
	linked_serials: list[str] = []
	linked_branch_ids: list[str] = []

	for dev in devices:
		d_name = dev["name"]
		d_sn = (dev.get("serial_number") or "").strip()
		d_bid = (dev.get("branch_id") or "").strip()
		d_conn = (dev.get("connection_status") or "").strip()
		d_wm = _safe_parse_dt(dev.get("last_sync_watermark"))

		if d_sn:
			linked_serials.append(d_sn)
		if d_bid:
			linked_branch_ids.append(d_bid)
		if d_conn == "Offline":
			offline_devices.append(d_name)
		elif d_conn == "Stale":
			stale_devices.append(d_name)

		if d_wm is None:
			missing_wm_devices.append(d_name)
		else:
			device_watermarks.append(d_wm)

		device_summaries.append(
			{
				"name": d_name,
				"serial_number": d_sn,
				"branch_id": d_bid,
				"connection_status": d_conn or "Unknown",
				"last_sync_watermark": format_punch_time(d_wm) if d_wm else None,
			}
		)

	linked_serials = sorted(set(linked_serials))
	linked_branch_ids = sorted(set(linked_branch_ids))

	warnings: list[str] = []
	if offline_devices:
		warnings.append(f"LINKED_OFFLINE_DEVICES: {', '.join(offline_devices)}")
	if stale_devices:
		warnings.append(f"LINKED_STALE_DEVICES: {', '.join(stale_devices)}")

	# Query backlog even when watermarks are missing so diagnostics remain complete and transparent.
	backlog = _query_shift_pipeline_backlog(
		linked_serials,
		linked_branch_ids,
		locking_read=locking_read,
	)
	unproc_inbox_cnt = backlog["unprocessed_inbox_count"]
	failed_dl_cnt = backlog["failed_or_dead_letter_inbox_count"]
	unreg_cnt = backlog["unregistered_branch_inbox_count"]
	pending_pl_cnt = backlog["pending_punch_log_count"]
	oldest_unproc = backlog["oldest_unprocessed_punch_time"]
	has_missing_ts = backlog["has_unresolved_missing_timestamp"]

	if failed_dl_cnt > 0:
		ts_label = format_punch_time(oldest_unproc) if oldest_unproc else "<missing_timestamp>"
		warnings.append(
			f"HELD_BY_FAILED_OR_DEAD_LETTER_INBOX: {failed_dl_cnt} Failed/Dead Letter Inbox event(s) "
			f"conservatively cap watermark below {ts_label}."
		)
	if unreg_cnt > 0:
		warnings.append(
			f"UNREGISTERED_BRANCH_DEVICE_BACKLOG: {unreg_cnt} unprocessed Inbox event(s) from "
			"unregistered device(s) on linked branch(es)."
		)

	# Gate 5: Require initialized W_cloud on EVERY linked enabled device
	if missing_wm_devices:
		warnings.append(f"MISSING_DEVICE_WATERMARK: {', '.join(missing_wm_devices)}")
		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action="HELD",
			reason="LINKED_DEVICE_MISSING_WATERMARK",
			previous_last_sync=prev_last_sync,
			base_min_device_watermark=min(device_watermarks) if device_watermarks else None,
			safe_watermark=prev_last_sync,
			linked_device_count=len(devices),
			linked_devices=tuple(device_summaries),
			offline_devices=tuple(offline_devices),
			stale_devices=tuple(stale_devices),
			missing_watermark_devices=tuple(missing_wm_devices),
			unprocessed_inbox_count=unproc_inbox_cnt,
			failed_or_dead_letter_inbox_count=failed_dl_cnt,
			unregistered_branch_inbox_count=unreg_cnt,
			pending_punch_log_count=pending_pl_cnt,
			oldest_unprocessed_punch_time=oldest_unproc,
			warnings=tuple(warnings),
		)

	# Gate 6: Multi-device durable frontier MIN(W_cloud)
	base_min_wm = min(device_watermarks)
	candidate: datetime | None = base_min_wm
	capped_by_backlog = False
	capped_by_now = False

	# Gate 7: Conservative unprocessed pipeline backlog protection (incl. Failed, Dead Letter, Pending, D1)
	total_unresolved = unproc_inbox_cnt + pending_pl_cnt
	if total_unresolved > 0:
		if has_missing_ts or oldest_unproc is None:
			# Fail closed: an unresolved row without a parseable timestamp holds advancement completely.
			warnings.append(
				"UNRESOLVED_EVENT_MISSING_PUNCH_TIME: holding shift watermark advancement conservatively."
			)
			return ShiftWatermarkEvaluation(
				shift_type=shift_name,
				eligible=False,
				advanced=False,
				action="HELD",
				reason="HELD_BY_UNPROCESSED_BACKLOG",
				previous_last_sync=prev_last_sync,
				base_min_device_watermark=base_min_wm,
				safe_watermark=prev_last_sync,
				linked_device_count=len(devices),
				linked_devices=tuple(device_summaries),
				offline_devices=tuple(offline_devices),
				stale_devices=tuple(stale_devices),
				unprocessed_inbox_count=unproc_inbox_cnt,
				failed_or_dead_letter_inbox_count=failed_dl_cnt,
				unregistered_branch_inbox_count=unreg_cnt,
				pending_punch_log_count=pending_pl_cnt,
				oldest_unprocessed_punch_time=oldest_unproc,
				capped_by_backlog=True,
				warnings=tuple(warnings),
			)

		backlog_cap = oldest_unproc - timedelta(seconds=1)
		if backlog_cap < candidate:
			candidate = backlog_cap
			capped_by_backlog = True

	# Gate 8: Future clock-skew cap (never advance past reference_now)
	if candidate > reference_now:
		candidate = reference_now
		capped_by_now = True
		warnings.append(
			f"FUTURE_CLOCK_SKEW_CAPPED: device watermark exceeded Cloud reference_now ({format_punch_time(reference_now)})."
		)

	# Gate 9: Strict monotonicity — NEVER move Shift Type.last_sync_of_checkin backwards
	if prev_last_sync is not None and candidate <= prev_last_sync:
		if capped_by_backlog:
			action = "HELD"
			reason = "HELD_BY_UNPROCESSED_BACKLOG"
		elif candidate < prev_last_sync:
			action = "HELD"
			reason = "FROZEN_MONOTONIC_BELOW_EXISTING"
		else:
			action = "UNCHANGED"
			reason = "UNCHANGED"

		return ShiftWatermarkEvaluation(
			shift_type=shift_name,
			eligible=False,
			advanced=False,
			action=action,
			reason=reason,
			previous_last_sync=prev_last_sync,
			base_min_device_watermark=base_min_wm,
			safe_watermark=prev_last_sync,
			linked_device_count=len(devices),
			linked_devices=tuple(device_summaries),
			offline_devices=tuple(offline_devices),
			stale_devices=tuple(stale_devices),
			unprocessed_inbox_count=unproc_inbox_cnt,
			failed_or_dead_letter_inbox_count=failed_dl_cnt,
			unregistered_branch_inbox_count=unreg_cnt,
			pending_punch_log_count=pending_pl_cnt,
			oldest_unprocessed_punch_time=oldest_unproc,
			capped_by_backlog=capped_by_backlog,
			capped_by_reference_now=capped_by_now,
			warnings=tuple(warnings),
		)

	adv_reason = (
		"ADVANCED_CAPPED_BY_BACKLOG"
		if capped_by_backlog
		else ("ADVANCED_CAPPED_BY_NOW" if capped_by_now else "ADVANCED")
	)
	return ShiftWatermarkEvaluation(
		shift_type=shift_name,
		eligible=True,
		advanced=False,
		action="ELIGIBLE",
		reason=adv_reason,
		previous_last_sync=prev_last_sync,
		base_min_device_watermark=base_min_wm,
		safe_watermark=candidate,
		linked_device_count=len(devices),
		linked_devices=tuple(device_summaries),
		offline_devices=tuple(offline_devices),
		stale_devices=tuple(stale_devices),
		unprocessed_inbox_count=unproc_inbox_cnt,
		failed_or_dead_letter_inbox_count=failed_dl_cnt,
		unregistered_branch_inbox_count=unreg_cnt,
		pending_punch_log_count=pending_pl_cnt,
		oldest_unprocessed_punch_time=oldest_unproc,
		capped_by_backlog=capped_by_backlog,
		capped_by_reference_now=capped_by_now,
		warnings=tuple(warnings),
	)


def evaluate_shift_watermark(
	shift_type_name: str,
	*,
	reference_now: datetime | None = None,
	locking_read: bool = False,
) -> ShiftWatermarkEvaluation:
	"""Pure read-only evaluation of a single ``Shift Type`` against all Phase 4 safety gates."""
	clean_shift = (shift_type_name or "").strip()
	ref_now = normalize_punch_time(reference_now or now_datetime())

	enabled, role, auto_advance = _read_cloud_completion_gate()
	if not enabled:
		return ShiftWatermarkEvaluation(
			shift_type=clean_shift,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="SYNC_DISABLED",
		)
	if role != SERVER_ROLE_CLOUD:
		return ShiftWatermarkEvaluation(
			shift_type=clean_shift,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="NOT_CLOUD_SERVER",
		)
	if not auto_advance:
		return ShiftWatermarkEvaluation(
			shift_type=clean_shift,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="AUTO_ADVANCE_DISABLED",
		)

	shift_row = frappe.db.get_value(
		"Shift Type",
		clean_shift,
		[
			"name",
			"enable_auto_attendance",
			"auto_update_last_sync",
			"process_attendance_after",
			"last_sync_of_checkin",
		],
		as_dict=True,
	)
	if not shift_row:
		return ShiftWatermarkEvaluation(
			shift_type=clean_shift,
			eligible=False,
			advanced=False,
			action="SKIPPED",
			reason="SHIFT_NOT_FOUND",
		)

	return _evaluate_shift_row(shift_row, reference_now=ref_now, locking_read=locking_read)


def advance_shift_watermarks_on_cloud(
	*,
	shift_types: list[str] | tuple[str, ...] | str | None = None,
	reference_now: datetime | None = None,
	record_run_log: bool = True,
	lock_timeout: int = DEFAULT_SHIFT_WATERMARK_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Safely evaluate and monotonically advance ``Shift Type.last_sync_of_checkin`` on Cloud HQ.

	Guarantees:
	- Fast-exits with zero Redis lock calls and zero HRMS queries when disabled,
	  running on ``Local Branch``, or ``auto_advance_shift_last_sync == 0``.
	- Serializes execution under site-scoped ``LOCK_CLOUD_SHIFT_WATERMARK`` and
	  revalidates configuration after acquiring the lock.
	- Locks each target ``Shift Type`` row in deterministic ``name ASC`` order using
	  ``SELECT ... FOR UPDATE`` and reads linked devices + Inbox/Punch Log backlog via
	  ``LOCK IN SHARE MODE`` current reads.
	- Commits per shift so an isolated failure on one shift never rolls back or blocks
	  unrelated shifts.
	- Never modifies HRMS source, ``Shift Type.auto_update_last_sync``, or existing
	  ``Attendance`` records.
	"""
	started_mono = time.monotonic()

	# Fast-exit BEFORE touching Redis or querying HRMS tables.
	enabled, role, auto_advance = _read_cloud_completion_gate()
	if not enabled:
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"evaluated": 0,
			"advanced": 0,
			"held": 0,
			"conflicts": 0,
			"unchanged": 0,
			"skipped": 0,
			"errors": 0,
			"run_log": None,
			"results": [],
		}
	if role != SERVER_ROLE_CLOUD:
		return {
			"status": "Skipped",
			"reason": "NOT_CLOUD_SERVER",
			"evaluated": 0,
			"advanced": 0,
			"held": 0,
			"conflicts": 0,
			"unchanged": 0,
			"skipped": 0,
			"errors": 0,
			"run_log": None,
			"results": [],
		}
	if not auto_advance:
		return {
			"status": "Skipped",
			"reason": "AUTO_ADVANCE_DISABLED",
			"evaluated": 0,
			"advanced": 0,
			"held": 0,
			"conflicts": 0,
			"unchanged": 0,
			"skipped": 0,
			"errors": 0,
			"run_log": None,
			"results": [],
		}

	explicit_shifts = _normalize_shift_type_arg(shift_types)
	ref_now = normalize_punch_time(reference_now or now_datetime())

	with site_redis_lock(
		LOCK_CLOUD_SHIFT_WATERMARK,
		timeout=max(30, cint(lock_timeout)),
		blocking=False,
	) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "LOCK_CONTENDED",
				"evaluated": 0,
				"advanced": 0,
				"held": 0,
				"conflicts": 0,
				"unchanged": 0,
				"skipped": 0,
				"errors": 0,
				"run_log": None,
				"results": [],
			}

		# Revalidate configuration after lock acquisition.
		enabled_now, role_now, auto_adv_now = _read_cloud_completion_gate()
		if not enabled_now:
			return {
				"status": "Skipped",
				"reason": "SYNC_DISABLED",
				"evaluated": 0,
				"advanced": 0,
				"held": 0,
				"conflicts": 0,
				"unchanged": 0,
				"skipped": 0,
				"errors": 0,
				"run_log": None,
				"results": [],
			}
		if role_now != SERVER_ROLE_CLOUD:
			return {
				"status": "Skipped",
				"reason": "NOT_CLOUD_SERVER",
				"evaluated": 0,
				"advanced": 0,
				"held": 0,
				"conflicts": 0,
				"unchanged": 0,
				"skipped": 0,
				"errors": 0,
				"run_log": None,
				"results": [],
			}
		if not auto_adv_now:
			return {
				"status": "Skipped",
				"reason": "AUTO_ADVANCE_DISABLED",
				"evaluated": 0,
				"advanced": 0,
				"held": 0,
				"conflicts": 0,
				"unchanged": 0,
				"skipped": 0,
				"errors": 0,
				"run_log": None,
				"results": [],
			}

		target_shifts = (
			explicit_shifts if explicit_shifts is not None else _discover_biometric_linked_shift_types()
		)
		if not target_shifts:
			return {
				"status": "Skipped",
				"reason": "NO_LINKED_SHIFTS",
				"evaluated": 0,
				"advanced": 0,
				"held": 0,
				"conflicts": 0,
				"unchanged": 0,
				"skipped": 0,
				"errors": 0,
				"run_log": None,
				"results": [],
			}

		advanced_count = 0
		held_count = 0
		conflict_count = 0
		unchanged_count = 0
		skipped_count = 0
		error_count = 0
		results: list[dict[str, Any]] = []

		for shift_name in target_shifts:
			try:
				locked_rows = frappe.db.sql(
					"""
					SELECT
						`name`,
						`enable_auto_attendance`,
						`auto_update_last_sync`,
						`process_attendance_after`,
						`last_sync_of_checkin`
					FROM `tabShift Type`
					WHERE `name` = %s
					FOR UPDATE
					""",
					(shift_name,),
					as_dict=True,
				)
				if not locked_rows:
					frappe.db.commit()
					skipped_count += 1
					results.append(
						ShiftWatermarkEvaluation(
							shift_type=shift_name,
							eligible=False,
							advanced=False,
							action="SKIPPED",
							reason="SHIFT_NOT_FOUND",
						).to_dict()
					)
					continue

				ev = _evaluate_shift_row(locked_rows[0], reference_now=ref_now, locking_read=True)
				if ev.eligible and ev.safe_watermark is not None:
					frappe.db.set_value(
						"Shift Type",
						shift_name,
						"last_sync_of_checkin",
						ev.safe_watermark,
						update_modified=True,
					)
					frappe.db.commit()
					advanced_count += 1
					ev_dict = ev.to_dict()
					ev_dict["advanced"] = True
					ev_dict["action"] = "ADVANCED"
					results.append(ev_dict)
				else:
					frappe.db.commit()
					if ev.action == "HELD":
						held_count += 1
					elif ev.action == "CONFLICT":
						conflict_count += 1
					elif ev.action == "UNCHANGED":
						unchanged_count += 1
					else:
						skipped_count += 1
					results.append(ev.to_dict())
			except Exception as exc:
				try:
					frappe.db.rollback()
				except Exception:
					pass
				error_count += 1
				safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=500)
				try:
					frappe.log_error(
						title=f"Biometric Shift Watermark Advance Error ({shift_name})",
						message=safe_err,
					)
				except Exception:
					pass
				results.append(
					{
						"shift_type": shift_name,
						"eligible": False,
						"advanced": False,
						"action": "ERROR",
						"reason": "SHIFT_WATERMARK_ERROR",
						"error_message": safe_err,
					}
				)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log_name = None
		if record_run_log and (advanced_count > 0 or conflict_count > 0 or error_count > 0):
			failed_total = conflict_count + error_count
			run_status = (
				"Success"
				if failed_total == 0
				else ("Partial" if advanced_count > 0 else ("Failed" if error_count > 0 else "Partial"))
			)
			summary_parts = [
				f"evaluated={len(target_shifts)}",
				f"advanced={advanced_count}",
				f"held={held_count}",
				f"conflicts={conflict_count}",
				f"unchanged={unchanged_count}",
				f"skipped={skipped_count}",
				f"errors={error_count}",
			]
			run_log_name = _record_completion_run_log(
				status=run_status,
				started_at=ref_now,
				duration_ms=duration_ms,
				records_fetched=len(target_shifts),
				records_new=advanced_count,
				records_synced=advanced_count,
				records_failed=failed_total,
				message="; ".join(summary_parts),
			)
			frappe.db.commit()

		overall_status = (
			"OK"
			if error_count == 0 and conflict_count == 0
			else ("Partial" if (advanced_count > 0 or unchanged_count > 0 or held_count > 0) else "Failed")
		)
		return {
			"status": overall_status,
			"reason": "COMPLETED",
			"evaluated": len(target_shifts),
			"advanced": advanced_count,
			"held": held_count,
			"conflicts": conflict_count,
			"unchanged": unchanged_count,
			"skipped": skipped_count,
			"errors": error_count,
			"duration_ms": duration_ms,
			"run_log": run_log_name,
			"results": results,
		}


# ----------------------------------------------------------------------
# Cloud-Only HRMS Auto Attendance Safe Delegation Coordinator
# ----------------------------------------------------------------------
def _count_eligible_unlinked_checkins(
	shift_name: str,
	process_attendance_after: Any,
	last_sync_of_checkin: datetime,
) -> int:
	rows = frappe.db.sql(
		"""
		SELECT COUNT(*)
		FROM `tabEmployee Checkin`
		WHERE `shift` = %s
		  AND `skip_auto_attendance` = 0
		  AND (`attendance` IS NULL OR `attendance` = '')
		  AND `offshift` = 0
		  AND `time` >= %s
		  AND `shift_actual_end` < %s
		""",
		(shift_name, process_attendance_after, last_sync_of_checkin),
	)
	return cint(rows[0][0]) if rows else 0


def run_cloud_auto_attendance(
	*,
	shift_types: list[str] | tuple[str, ...] | str | None = None,
	reference_now: datetime | None = None,
	advance_watermarks_first: bool = True,
	record_run_log: bool = True,
	lock_timeout: int = DEFAULT_HRMS_ATTENDANCE_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Coordinate safe shift watermark advancement and unmodified HRMS Auto Attendance on Cloud HQ.

	Guarantees:
	- Strictly ``Cloud (HQ)`` + ``enabled == 1`` only (``Local Branch`` fast-exits with zero
	  Redis calls and never triggers HRMS Auto Attendance).
	- Optionally executes ``advance_shift_watermarks_on_cloud()`` BEFORE taking
	  ``LOCK_CLOUD_HRMS_ATTENDANCE`` to eliminate nested lock ordering hazards.
	- Enforces the linked-enabled-device gate (``_query_linked_enabled_devices``) for EVERY
	  target ``Shift Type`` whether ``shift_types`` is omitted or explicitly supplied;
	  unlinked shifts are skipped with ``NO_LINKED_ENABLED_DEVICES`` and never invoke
	  ``ShiftType.process_auto_attendance()``.
	- Delegates attendance computation and submission exclusively to unmodified HRMS
	  ``ShiftType.process_auto_attendance(is_manually_triggered=False)``.
	- Never implements custom attendance calculations and never overwrites, cancels, or
	  deletes existing ``Attendance`` records.
	- Intended for explicit on-demand Cloud HQ execution only (not scheduled alongside HRMS's
	  own ``hourly_long`` Auto Attendance job).

	Operational deployment restriction:
	- Installed HRMS v15 executes ``process_auto_attendance()`` across ALL active eligible
	  employees assigned to (or having ``default_shift`` set to) the linked ``Shift Type``,
	  including any non-biometric employees sharing that shift. Do not share a biometric-linked
	  Auto Attendance ``Shift Type`` with uncovered/unlinked branches unless HRMS Auto Attendance
	  is intended for all employees on that shift.
	"""
	started_mono = time.monotonic()

	enabled, role, _auto_adv = _read_cloud_completion_gate()
	if not enabled:
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"watermark_result": None,
			"executed_shifts": 0,
			"skipped_shifts": 0,
			"conflict_shifts": 0,
			"failed_shifts": 0,
			"run_log": None,
			"results": [],
		}
	if role != SERVER_ROLE_CLOUD:
		return {
			"status": "Skipped",
			"reason": "NOT_CLOUD_SERVER",
			"watermark_result": None,
			"executed_shifts": 0,
			"skipped_shifts": 0,
			"conflict_shifts": 0,
			"failed_shifts": 0,
			"run_log": None,
			"results": [],
		}

	explicit_shifts = _normalize_shift_type_arg(shift_types)
	ref_now = normalize_punch_time(reference_now or now_datetime())

	watermark_result: dict[str, Any] | None = None
	if advance_watermarks_first:
		watermark_result = advance_shift_watermarks_on_cloud(
			shift_types=explicit_shifts,
			reference_now=ref_now,
			record_run_log=record_run_log,
		)

	with site_redis_lock(
		LOCK_CLOUD_HRMS_ATTENDANCE,
		timeout=max(60, cint(lock_timeout)),
		blocking=False,
	) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "LOCK_CONTENDED",
				"watermark_result": watermark_result,
				"executed_shifts": 0,
				"skipped_shifts": 0,
				"conflict_shifts": 0,
				"failed_shifts": 0,
				"run_log": None,
				"results": [],
			}

		enabled_now, role_now, _auto_adv_now = _read_cloud_completion_gate()
		if not enabled_now:
			return {
				"status": "Skipped",
				"reason": "SYNC_DISABLED",
				"watermark_result": watermark_result,
				"executed_shifts": 0,
				"skipped_shifts": 0,
				"conflict_shifts": 0,
				"failed_shifts": 0,
				"run_log": None,
				"results": [],
			}
		if role_now != SERVER_ROLE_CLOUD:
			return {
				"status": "Skipped",
				"reason": "NOT_CLOUD_SERVER",
				"watermark_result": watermark_result,
				"executed_shifts": 0,
				"skipped_shifts": 0,
				"conflict_shifts": 0,
				"failed_shifts": 0,
				"run_log": None,
				"results": [],
			}

		target_shifts = (
			explicit_shifts if explicit_shifts is not None else _discover_biometric_linked_shift_types()
		)
		if not target_shifts:
			return {
				"status": "Skipped",
				"reason": "NO_LINKED_SHIFTS",
				"watermark_result": watermark_result,
				"executed_shifts": 0,
				"skipped_shifts": 0,
				"conflict_shifts": 0,
				"failed_shifts": 0,
				"run_log": None,
				"results": [],
			}

		executed_shifts = 0
		skipped_shifts = 0
		conflict_shifts = 0
		failed_shifts = 0
		total_checkins_processed = 0
		results: list[dict[str, Any]] = []

		for shift_name in target_shifts:
			try:
				if not frappe.db.exists("Shift Type", shift_name):
					skipped_shifts += 1
					results.append(
						{
							"shift_type": shift_name,
							"status": "Skipped",
							"reason": "SHIFT_NOT_FOUND",
						}
					)
					continue

				if not _query_linked_enabled_devices(shift_name, locking_read=False):
					skipped_shifts += 1
					results.append(
						{
							"shift_type": shift_name,
							"status": "Skipped",
							"reason": "NO_LINKED_ENABLED_DEVICES",
						}
					)
					continue

				shift_doc = frappe.get_doc("Shift Type", shift_name)
				if cint(getattr(shift_doc, "auto_update_last_sync", 0)):
					conflict_shifts += 1
					results.append(
						{
							"shift_type": shift_name,
							"status": "Conflict",
							"reason": "HRMS_AUTO_UPDATE_CONFLICT",
						}
					)
					continue

				if shift_doc.has_incorrect_shift_config():
					skipped_shifts += 1
					results.append(
						{
							"shift_type": shift_name,
							"status": "Skipped",
							"reason": "INCOMPLETE_SHIFT_CONFIG",
						}
					)
					continue

				last_sync_dt = _safe_parse_dt(shift_doc.last_sync_of_checkin)
				if last_sync_dt is None:
					skipped_shifts += 1
					results.append(
						{
							"shift_type": shift_name,
							"status": "Skipped",
							"reason": "MISSING_LAST_SYNC_OF_CHECKIN",
						}
					)
					continue

				eligible_before = _count_eligible_unlinked_checkins(
					shift_name, shift_doc.process_attendance_after, last_sync_dt
				)

				# Strictly delegate to unmodified installed HRMS ShiftType.process_auto_attendance().
				shift_doc.process_auto_attendance(is_manually_triggered=False)

				eligible_after = _count_eligible_unlinked_checkins(
					shift_name, shift_doc.process_attendance_after, last_sync_dt
				)
				handled_checkins = max(0, eligible_before - eligible_after)
				total_checkins_processed += handled_checkins
				executed_shifts += 1

				results.append(
					{
						"shift_type": shift_name,
						"status": "OK",
						"reason": "HRMS_AUTO_ATTENDANCE_EXECUTED",
						"last_sync_of_checkin": format_punch_time(last_sync_dt),
						"eligible_checkins_before": eligible_before,
						"eligible_checkins_after": eligible_after,
						"checkins_handled": handled_checkins,
					}
				)
			except Exception as exc:
				try:
					frappe.db.rollback()
				except Exception:
					pass
				failed_shifts += 1
				safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=500)
				try:
					frappe.log_error(
						title=f"Biometric Cloud Auto Attendance Error ({shift_name})",
						message=safe_err,
					)
				except Exception:
					pass
				results.append(
					{
						"shift_type": shift_name,
						"status": "Failed",
						"reason": "HRMS_AUTO_ATTENDANCE_ERROR",
						"error_message": safe_err,
					}
				)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log_name = None
		if record_run_log and (executed_shifts > 0 or conflict_shifts > 0 or failed_shifts > 0):
			problem_total = conflict_shifts + failed_shifts
			run_status = (
				"Success"
				if problem_total == 0
				else ("Partial" if executed_shifts > 0 else ("Failed" if failed_shifts > 0 else "Partial"))
			)
			run_log_name = _record_completion_run_log(
				status=run_status,
				started_at=ref_now,
				duration_ms=duration_ms,
				records_fetched=len(target_shifts),
				records_new=total_checkins_processed,
				records_synced=executed_shifts,
				records_failed=problem_total,
				message=(
					f"hrms_auto_attendance; executed={executed_shifts}; skipped={skipped_shifts}; "
					f"conflicts={conflict_shifts}; failed={failed_shifts}; checkins_handled={total_checkins_processed}"
				),
			)
			frappe.db.commit()

		overall_status = (
			"OK"
			if failed_shifts == 0 and conflict_shifts == 0
			else ("Partial" if executed_shifts > 0 else "Failed")
		)
		return {
			"status": overall_status,
			"reason": "COMPLETED",
			"watermark_result": watermark_result,
			"executed_shifts": executed_shifts,
			"skipped_shifts": skipped_shifts,
			"conflict_shifts": conflict_shifts,
			"failed_shifts": failed_shifts,
			"checkins_handled": total_checkins_processed,
			"duration_ms": duration_ms,
			"run_log": run_log_name,
			"results": results,
		}


# ----------------------------------------------------------------------
# Whitelisted Cloud HQ Diagnostics & On-Demand Triggers (RBAC-Enforced)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_shift_watermark_diagnostics(shift_type: str | list[str] | None = None) -> dict[str, Any]:
	"""Read-only Cloud HQ shift watermark diagnostics for System Manager and HR Manager."""
	_assert_roles(AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES, "viewing shift watermark diagnostics")
	cfg = _assert_cloud_role_for_api(require_enabled=False)
	ref_now = normalize_punch_time(now_datetime())

	explicit_shifts = _normalize_shift_type_arg(shift_type)
	target_shifts = (
		explicit_shifts if explicit_shifts is not None else _discover_biometric_linked_shift_types()
	)

	evaluations = [
		evaluate_shift_watermark(sn, reference_now=ref_now, locking_read=False).to_dict()
		for sn in target_shifts
	]
	return {
		"status": "OK",
		"server_role": cfg["server_role"],
		"sync_enabled": cfg["enabled"],
		"auto_advance_shift_last_sync": cfg["auto_advance_shift_last_sync"],
		"reference_now": format_punch_time(ref_now),
		"shift_count": len(evaluations),
		"shifts": evaluations,
	}


@frappe.whitelist(methods=["POST"])
def trigger_shift_watermark_advance(shift_type: str | list[str] | None = None) -> dict[str, Any]:
	"""On-demand System Manager trigger to safely advance linked Shift Type watermarks on Cloud HQ."""
	_assert_roles(frozenset({"System Manager"}), "advancing Shift Type watermarks")
	_assert_cloud_role_for_api(require_enabled=True)
	return advance_shift_watermarks_on_cloud(shift_types=shift_type, record_run_log=True)


@frappe.whitelist(methods=["POST"])
def trigger_cloud_auto_attendance(
	shift_type: str | list[str] | None = None,
	advance_watermarks_first: int = 1,
) -> dict[str, Any]:
	"""On-demand System Manager / HR Manager trigger to run Cloud HQ HRMS Auto Attendance."""
	_assert_roles(AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES, "triggering Cloud HQ HRMS Auto Attendance")
	_assert_cloud_role_for_api(require_enabled=True)
	return run_cloud_auto_attendance(
		shift_types=shift_type,
		advance_watermarks_first=bool(cint(advance_watermarks_first)),
		record_run_log=True,
	)


# ======================================================================
# STEP 4.2 — ATTENDANCE COMPLETION DIAGNOSTICS & AUDITED SAFE RECOVERY
# ======================================================================
def _get_site_timezone_name() -> str:
	try:
		tz = (get_system_timezone() or DEFAULT_SITE_TIMEZONE).strip()
		return tz or DEFAULT_SITE_TIMEZONE
	except Exception:
		return DEFAULT_SITE_TIMEZONE


def _normalize_site_datetime(value: datetime | str | None = None) -> datetime:
	"""Convert aware/naive timestamps into Asia/Kabul site-local naive datetime matching MariaDB storage."""
	if value is None:
		return normalize_punch_time(now_datetime())
	dt = normalize_punch_time(value)
	if dt.tzinfo is not None:
		tz_name = _get_site_timezone_name()
		try:
			dt = dt.astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)
		except Exception:
			dt = dt.astimezone(ZoneInfo(DEFAULT_SITE_TIMEZONE)).replace(tzinfo=None)
	return dt.replace(microsecond=0)


def _normalize_name_list_arg(
	raw_names: list[str] | tuple[str, ...] | str | None,
	*,
	max_items: int,
	field_label: str,
	required: bool = False,
) -> list[str] | None:
	if raw_names is None:
		if required:
			frappe.throw(_("{0} is required.").format(field_label))
		return None
	if isinstance(raw_names, str):
		stripped = raw_names.strip()
		if not stripped:
			if required:
				frappe.throw(_("{0} must not be empty.").format(field_label))
			return None
		if stripped.startswith("["):
			parsed = json.loads(stripped)
			if not isinstance(parsed, list):
				frappe.throw(_("{0} JSON payload must be a list.").format(field_label))
			items = parsed
		else:
			items = [stripped]
	elif isinstance(raw_names, (list, tuple)):
		items = list(raw_names)
	else:
		frappe.throw(_("{0} must be a name or list of names.").format(field_label))

	seen: set[str] = set()
	cleaned: list[str] = []
	for item in items:
		val = str(item or "").strip()
		if val and val not in seen:
			seen.add(val)
			cleaned.append(val)

	if required and not cleaned:
		frappe.throw(_("{0} must contain at least one valid identifier.").format(field_label))
	if len(cleaned) > max_items:
		frappe.throw(
			_("{0} cannot contain more than {1} items per request.").format(field_label, max_items)
		)
	return cleaned or None


def _has_late_arrival_history(processing_history: str | None) -> bool:
	if not processing_history:
		return False
	try:
		entries = json.loads(processing_history)
		if isinstance(entries, list):
			return any(
				isinstance(e, dict) and e.get("event") == "LATE_ARRIVAL_AFTER_WATERMARK"
				for e in entries
			)
	except Exception:
		return "LATE_ARRIVAL_AFTER_WATERMARK" in processing_history
	return False


def _resolve_unambiguous_hrms_shift(
	employee: str,
	checkin_dt: datetime,
) -> tuple[str | None, str, list[str]]:
	"""Resolve an employee's Shift Type strictly via unmodified HRMS rules without guessing.

	Returns ``(resolved_shift_name, resolution_code, candidate_shift_names)``:
	- ``(None, "AMBIGUOUS_SHIFT_ASSIGNMENT", [shift_a, shift_b, ...])`` when > 1 distinct
	  active submitted ``Shift Assignment`` shift windows cover ``checkin_dt``.
	- ``(None, "NO_MATCHING_SHIFT", [])`` when HRMS finds no matching assignment or default shift.
	- ``(shift_name, "UNAMBIGUOUS_MATCH", [shift_name])`` when HRMS resolves one unambiguous shift.
	"""
	if not employee or checkin_dt is None:
		return None, "NO_MATCHING_SHIFT", []

	active_assignments = get_shifts_for_date(employee, checkin_dt) or []
	matching_assigned_shifts: set[str] = set()

	for asgn in active_assignments:
		st_name = (asgn.get("shift_type") or "").strip()
		if not st_name:
			continue
		asgn_start = asgn.get("start_date")
		asgn_end = asgn.get("end_date")
		for day_offset in (-1, 0, 1):
			cand_date = (checkin_dt + timedelta(days=day_offset)).date()
			if asgn_start and cand_date < asgn_start:
				continue
			if asgn_end and cand_date > asgn_end:
				continue
			details = get_shift_details(st_name, datetime.combine(cand_date, checkin_dt.time()))
			if (
				details
				and details.get("actual_start") is not None
				and details.get("actual_end") is not None
				and details["actual_start"] <= checkin_dt <= details["actual_end"]
			):
				matching_assigned_shifts.add(st_name)
				break

	if len(matching_assigned_shifts) > 1:
		return None, "AMBIGUOUS_SHIFT_ASSIGNMENT", sorted(matching_assigned_shifts)

	shift_timings = get_actual_start_end_datetime_of_shift(employee, checkin_dt, True)
	if not shift_timings or not shift_timings.get("shift_type"):
		return None, "NO_MATCHING_SHIFT", []

	resolved_name = (shift_timings["shift_type"].get("name") or "").strip()
	if not resolved_name or not frappe.db.exists("Shift Type", resolved_name):
		return None, "NO_MATCHING_SHIFT", []

	return resolved_name, "UNAMBIGUOUS_MATCH", [resolved_name]


def _classify_skip_cause(comments: list[str]) -> tuple[str, bool, str]:
	"""Investigate Employee Checkin comments to establish why ``skip_auto_attendance`` was set.

	Returns ``(cause_code, safely_requeueable_if_no_conflict, safe_excerpt)``.
	Never guesses when an HR operator manually set ``skip_auto_attendance = 1`` without an
	HRMS duplicate-attendance skip comment, or when HRMS skipped due to a non-duplicate
	validation error (e.g., joining date / inactive employee).
	"""
	for raw_comment in comments:
		text = str(raw_comment or "")
		lower = text.lower()
		if "reason for skipping auto attendance" in lower:
			excerpt = redact_sensitive_text(text.replace("<br>", " ").replace("<Br>", " "), max_length=240)
			if "already marked" in lower:
				return "HRMS_DUPLICATE_ATTENDANCE_SKIP", True, excerpt
			return "NON_DUPLICATE_HRMS_SKIP_REASON", False, excerpt
	return "UNESTABLISHED_OR_MANUAL_SKIP", False, ""


def _find_active_attendance_conflict(
	employee: str,
	attendance_date: Any,
	*,
	locking_read: bool = False,
) -> dict[str, Any] | None:
	"""Return any active (``docstatus < 2``) blocking Attendance for ``(employee, attendance_date)``.

	Pending Half-Day leave rows with ``modify_half_day_status == 1`` are intentionally
	updatable by HRMS Auto Attendance and are not treated as blocking conflicts.
	"""
	if not employee or not attendance_date:
		return None
	lock_clause = "LOCK IN SHARE MODE" if locking_read else ""
	rows = frappe.db.sql(
		f"""
		SELECT `name`, `status`, `docstatus`, `shift`, `half_day_status`, `modify_half_day_status`
		FROM `tabAttendance`
		WHERE `employee` = %s
		  AND `attendance_date` = %s
		  AND `docstatus` < 2
		  AND NOT (`status` = 'Half Day' AND IFNULL(`modify_half_day_status`, 0) = 1)
		ORDER BY `docstatus` DESC, `creation` ASC
		LIMIT 1
		{lock_clause}
		""",
		(employee, attendance_date),
		as_dict=True,
	)
	return rows[0] if rows else None


def _count_non_biometric_employees_on_shift(shift_type_name: str, reference_date: Any) -> int:
	"""Count active employees assigned to ``shift_type_name`` who have no ``attendance_device_id``.

	Uses exclusively authoritative HRMS fields (``Employee.default_shift``, active submitted
	``Shift Assignment``, and ``Employee.attendance_device_id``) without inferring branch
	ownership or mutating any records.
	"""
	rows = frappe.db.sql(
		"""
		SELECT COUNT(DISTINCT e.`name`) AS cnt
		FROM `tabEmployee` AS e
		WHERE e.`status` = 'Active'
		  AND TRIM(IFNULL(e.`attendance_device_id`, '')) = ''
		  AND (
			e.`default_shift` = %s
			OR EXISTS (
				SELECT 1
				FROM `tabShift Assignment` AS sa
				WHERE sa.`employee` = e.`name`
				  AND sa.`shift_type` = %s
				  AND sa.`docstatus` = 1
				  AND sa.`status` = 'Active'
				  AND (sa.`end_date` IS NULL OR sa.`end_date` >= %s)
			)
		  )
		""",
		(shift_type_name, shift_type_name, reference_date),
		as_dict=True,
	)
	return cint(rows[0]["cnt"]) if rows else 0


@frappe.whitelist()
def get_attendance_completion_exceptions(
	branch_id: str | None = None,
	shift_type: str | None = None,
	employee: str | None = None,
	device_serial_number: str | None = None,
	lookback_days: int = DEFAULT_DIAGNOSTIC_LOOKBACK_DAYS,
	limit: int = DEFAULT_DIAGNOSTIC_LIMIT,
	offset: int = 0,
	reference_now: datetime | str | None = None,
) -> dict[str, Any]:
	"""Read-only Cloud HQ diagnostics for biometric attendance completion discrepancies.

	Identifies (strictly without modifying any records or exposing secrets):
	- Late biometric punches received after ``Shift Type.last_sync_of_checkin`` or
	  per-device ``W_cloud`` watermark.
	- Biometric ``Employee Checkin`` records with ``skip_auto_attendance = 1`` (distinguishing
	  existing ``Attendance`` conflicts, safely requeueable resolved conflicts, and manual/
	  unestablished skips requiring investigation).
	- Biometric ``Employee Checkin`` records with missing, invalid, ambiguous, or off-shift
	  ``Shift Type`` assignment.
	- Unresolved ``Attendance Sync Inbox`` and ``Biometric Punch Log`` rows blocking
	  completion, including events with insufficient metadata/timestamps.
	- Biometric-linked ``Shift Type`` watermark holds, HRMS ``auto_update_last_sync``
	  conflicts, and shared-shift advisories for active employees without an
	  ``attendance_device_id``.

	Manual and mobile-app ``Employee Checkin`` records (not linked from ``Biometric Punch Log``)
	are structurally excluded so zero false positives are raised.
	"""
	_assert_roles(
		AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES,
		"viewing biometric attendance completion diagnostics",
	)
	cfg = _assert_cloud_role_for_api(require_enabled=False)

	ref_now = _normalize_site_datetime(reference_now)
	eff_lookback = max(1, min(MAX_DIAGNOSTIC_LOOKBACK_DAYS, cint(lookback_days or DEFAULT_DIAGNOSTIC_LOOKBACK_DAYS)))
	eff_limit = max(1, min(MAX_DIAGNOSTIC_LIMIT, cint(limit or DEFAULT_DIAGNOSTIC_LIMIT)))
	eff_offset = max(0, cint(offset or 0))
	cutoff_dt = ref_now - timedelta(days=eff_lookback)
	# Bounded per-source fetch cap to avoid full-table scans on operational tables.
	source_cap = min(MAX_DIAGNOSTIC_LIMIT, eff_offset + eff_limit + 50)

	clean_branch = (branch_id or "").strip() or None
	clean_shift = (shift_type or "").strip() or None
	clean_emp = (employee or "").strip() or None
	clean_sn = (device_serial_number or "").strip() or None

	items_by_key: dict[tuple[str, str], dict[str, Any]] = {}

	def _add_item(item: dict[str, Any]) -> None:
		key = (item["entity_doctype"], item["entity_name"])
		if key not in items_by_key:
			items_by_key[key] = item

	# ------------------------------------------------------------------
	# Source 1: Biometric-Origin Employee Checkin Discrepancies (Index-Backed via Biometric Punch Log)
	# ------------------------------------------------------------------
	ck_where = [
		"bpl.`status` = %s",
		"bpl.`punch_time` >= %s",
		"IFNULL(bpl.`employee_checkin`, '') != ''",
		"IFNULL(ec.`attendance`, '') = ''",
		"""(
			ec.`skip_auto_attendance` = 1
			OR ec.`offshift` = 1
			OR IFNULL(ec.`shift`, '') = ''
			OR (IFNULL(ec.`shift`, '') != '' AND st.`name` IS NULL)
			OR (IFNULL(ec.`shift`, '') != '' AND (ec.`shift_start` IS NULL OR ec.`shift_actual_end` IS NULL))
			OR IFNULL(bpl.`processing_history`, '') LIKE '%%LATE_ARRIVAL_AFTER_WATERMARK%%'
			OR (st.`last_sync_of_checkin` IS NOT NULL AND ec.`shift_actual_end` IS NOT NULL AND ec.`shift_actual_end` < st.`last_sync_of_checkin`)
			OR EXISTS (
				SELECT 1
				FROM `tabAttendance` AS att
				WHERE att.`employee` = ec.`employee`
				  AND att.`attendance_date` = DATE(IFNULL(ec.`shift_start`, ec.`time`))
				  AND att.`docstatus` < 2
				  AND NOT (att.`status` = 'Half Day' AND IFNULL(att.`modify_half_day_status`, 0) = 1)
			)
		)""",
	]
	ck_params: list[Any] = [PUNCH_STATUS_PROCESSED, cutoff_dt]
	if clean_branch:
		ck_where.append("bpl.`branch_id` = %s")
		ck_params.append(clean_branch)
	if clean_emp:
		ck_where.append("bpl.`employee` = %s")
		ck_params.append(clean_emp)
	if clean_sn:
		ck_where.append("bpl.`device_serial_number` = %s")
		ck_params.append(clean_sn)
	if clean_shift:
		ck_where.append("(ec.`shift` = %s OR (IFNULL(ec.`shift`, '') = '' AND emp.`default_shift` = %s))")
		ck_params.extend([clean_shift, clean_shift])

	ck_rows = frappe.db.sql(
		f"""
		SELECT
			bpl.`name` AS punch_uid,
			bpl.`branch_id`,
			bpl.`device`,
			bpl.`device_serial_number`,
			bpl.`punch_time`,
			bpl.`processing_history`,
			ec.`name` AS checkin_name,
			ec.`employee`,
			ec.`time` AS checkin_time,
			ec.`log_type`,
			ec.`shift`,
			ec.`shift_start`,
			ec.`shift_actual_end`,
			ec.`offshift`,
			ec.`skip_auto_attendance`,
			st.`name` AS shift_exists,
			st.`last_sync_of_checkin`
		FROM `tabBiometric Punch Log` AS bpl
		INNER JOIN `tabEmployee Checkin` AS ec
		        ON ec.`name` = bpl.`employee_checkin`
		LEFT JOIN `tabShift Type` AS st
		       ON st.`name` = ec.`shift`
		LEFT JOIN `tabEmployee` AS emp
		       ON emp.`name` = ec.`employee`
		WHERE {" AND ".join(ck_where)}
		ORDER BY bpl.`punch_time` DESC, bpl.`name` ASC
		LIMIT %s
		""",
		(*ck_params, source_cap),
		as_dict=True,
	)

	# Batch-load Comments and active Attendance records for matched biometric check-ins.
	comments_by_checkin: dict[str, list[str]] = {}
	skipped_checkin_names = [r["checkin_name"] for r in ck_rows if cint(r.get("skip_auto_attendance"))]
	if skipped_checkin_names:
		c_ph = ", ".join(["%s"] * len(skipped_checkin_names))
		c_rows = frappe.db.sql(
			f"""
			SELECT `reference_name`, `content`
			FROM `tabComment`
			WHERE `reference_doctype` = 'Employee Checkin'
			  AND `comment_type` = 'Comment'
			  AND `reference_name` IN ({c_ph})
			ORDER BY `creation` DESC
			""",
			tuple(skipped_checkin_names),
			as_dict=True,
		)
		for cr in c_rows:
			comments_by_checkin.setdefault(cr["reference_name"], []).append(cr.get("content") or "")

	attendance_by_emp_date: dict[tuple[str, str], dict[str, Any]] = {}
	emp_set = sorted({r["employee"] for r in ck_rows if r.get("employee")})
	att_dates = []
	for r in ck_rows:
		dt_ref = _safe_parse_dt(r.get("shift_start")) or _safe_parse_dt(r.get("checkin_time"))
		if dt_ref is not None:
			att_dates.append(dt_ref.date())
	if emp_set and att_dates:
		e_ph = ", ".join(["%s"] * len(emp_set))
		att_rows = frappe.db.sql(
			f"""
			SELECT `name`, `employee`, `attendance_date`, `status`, `docstatus`, `shift`, `modify_half_day_status`
			FROM `tabAttendance`
			WHERE `employee` IN ({e_ph})
			  AND `attendance_date` BETWEEN %s AND %s
			  AND `docstatus` < 2
			  AND NOT (`status` = 'Half Day' AND IFNULL(`modify_half_day_status`, 0) = 1)
			ORDER BY `docstatus` DESC, `creation` ASC
			""",
			(*emp_set, min(att_dates), max(att_dates)),
			as_dict=True,
		)
		for ar in att_rows:
			key = (ar["employee"], str(ar["attendance_date"]))
			attendance_by_emp_date.setdefault(key, ar)

	for row in ck_rows:
		ck_name = row["checkin_name"]
		emp_name = row.get("employee")
		ck_dt = _safe_parse_dt(row.get("checkin_time")) or _safe_parse_dt(row.get("punch_time"))
		shift_start_dt = _safe_parse_dt(row.get("shift_start"))
		shift_end_dt = _safe_parse_dt(row.get("shift_actual_end"))
		shift_wm_dt = _safe_parse_dt(row.get("last_sync_of_checkin"))
		shift_val = (row.get("shift") or "").strip() or None
		offshift_flag = bool(cint(row.get("offshift")))
		skip_flag = bool(cint(row.get("skip_auto_attendance")))
		is_late_wm = _has_late_arrival_history(row.get("processing_history"))
		past_shift_wm = bool(shift_wm_dt and shift_end_dt and shift_end_dt < shift_wm_dt)

		att_date_str = str((shift_start_dt or ck_dt).date()) if (shift_start_dt or ck_dt) else None
		existing_att = attendance_by_emp_date.get((emp_name, att_date_str)) if (emp_name and att_date_str) else None

		secondary_flags: list[str] = []
		if is_late_wm:
			secondary_flags.append("LATE_ARRIVAL_AFTER_WATERMARK")
		if past_shift_wm:
			secondary_flags.append("PAST_SHIFT_LAST_SYNC_WATERMARK")
		if skip_flag:
			secondary_flags.append("SKIP_AUTO_ATTENDANCE_SET")
		if offshift_flag:
			secondary_flags.append("OFFSHIFT_FLAG_SET")

		category = ""
		severity = "warning"
		reason = ""
		recommended_action = ""
		auto_recoverable = False
		resolved_shift_candidate: str | None = None

		if shift_val and not row.get("shift_exists"):
			category = "INVALID_SHIFT_TYPE"
			severity = "error"
			reason = f"Employee Checkin references missing or deleted Shift Type '{shift_val}'."
			recommended_action = (
				"Verify Employee Shift Assignment / default_shift and run refresh_unassigned_biometric_checkin_shifts()."
			)
		elif not shift_val or offshift_flag:
			res_shift, res_code, candidates = (
				_resolve_unambiguous_hrms_shift(emp_name, ck_dt) if (emp_name and ck_dt) else (None, "NO_MATCHING_SHIFT", [])
			)
			if res_code == "AMBIGUOUS_SHIFT_ASSIGNMENT":
				category = "AMBIGUOUS_SHIFT_ASSIGNMENT"
				severity = "investigation"
				reason = (
					f"Multiple active Shift Assignments ({', '.join(candidates)}) cover checkin time "
					f"{format_punch_time(ck_dt)}; automatic assignment refused."
				)
				recommended_action = "Resolve overlapping Shift Assignments manually before refreshing shift."
			elif res_code == "UNAMBIGUOUS_MATCH" and res_shift:
				category = "MISSING_SHIFT_TYPE"
				severity = "error"
				resolved_shift_candidate = res_shift
				auto_recoverable = True
				reason = (
					f"Biometric checkin has no assigned Shift Type (offshift={int(offshift_flag)}), "
					f"but unambiguously matches HRMS Shift Type '{res_shift}'."
				)
				recommended_action = "Run refresh_unassigned_biometric_checkin_shifts() to apply HRMS shift timing."
			else:
				category = "OFFSHIFT_UNASSIGNED_CHECKIN"
				severity = "investigation"
				reason = "Biometric checkin is unassigned / off-shift and matches no active HRMS Shift Assignment or default_shift."
				recommended_action = (
					"Configure Employee Shift Assignment or default_shift (or confirm genuine off-shift punch), "
					"then run refresh_unassigned_biometric_checkin_shifts()."
				)
		elif shift_start_dt is None or shift_end_dt is None:
			category = "INCORRECT_SHIFT_TIMING_METADATA"
			severity = "error"
			reason = f"Biometric checkin links to Shift Type '{shift_val}' but is missing shift_start or shift_actual_end bounds."
			recommended_action = "Run refresh_unassigned_biometric_checkin_shifts() to recompute HRMS shift bounds."
		elif existing_att:
			category = "EXISTING_ATTENDANCE_CONFLICT"
			severity = "error"
			reason = (
				f"Active Attendance '{existing_att['name']}' (status='{existing_att['status']}') already exists for "
				f"{att_date_str}, preventing automatic attendance creation for this biometric checkin."
			)
			recommended_action = (
				"Review existing Attendance; never overwrite automatically. If HR cancels an auto-marked Absent "
				"record manually, run requeue_skipped_biometric_checkins()."
			)
		elif skip_flag:
			cause_code, safely_requeueable, excerpt = _classify_skip_cause(comments_by_checkin.get(ck_name, []))
			if safely_requeueable:
				category = "SKIPPED_CHECKIN_ELIGIBLE_FOR_REQUEUE"
				severity = "warning"
				auto_recoverable = True
				reason = (
					f"Biometric checkin has skip_auto_attendance=1 ({cause_code}), and no blocking active "
					f"Attendance remains for {att_date_str}."
				)
				recommended_action = (
					"Run requeue_skipped_biometric_checkins() so HRMS Auto Attendance can process this checkin."
				)
			else:
				category = "SKIPPED_CHECKIN_MANUAL_INVESTIGATION"
				severity = "investigation"
				detail = f" Detail: {excerpt}" if excerpt else ""
				reason = (
					f"Biometric checkin has skip_auto_attendance=1 with unestablished or non-duplicate cause "
					f"({cause_code}); automatic requeue blocked.{detail}"
				)
				recommended_action = "Inspect Employee Checkin comments and HR history manually before modifying skip flag."
		elif is_late_wm or past_shift_wm:
			category = "LATE_BIOMETRIC_PUNCH_AWAITING_ATTENDANCE"
			severity = "warning"
			reason = (
				"Biometric checkin arrived after watermark or Shift Type.last_sync_of_checkin and is currently "
				"unlinked with no blocking Attendance conflict."
			)
			recommended_action = "Will be picked up by the next HRMS Auto Attendance run (or explicit trigger_cloud_auto_attendance())."
		else:
			continue

		_add_item(
			{
				"entity_doctype": "Employee Checkin",
				"entity_name": ck_name,
				"severity": severity,
				"category": category,
				"employee": emp_name,
				"employee_checkin": ck_name,
				"punch_uid": row.get("punch_uid"),
				"event_id": row.get("punch_uid"),
				"branch_id": row.get("branch_id"),
				"device": row.get("device"),
				"device_serial_number": row.get("device_serial_number"),
				"shift_type": shift_val or resolved_shift_candidate,
				"event_time": format_punch_time(ck_dt) if ck_dt else None,
				"attendance_date": att_date_str,
				"existing_attendance": (
					{
						"name": existing_att["name"],
						"status": existing_att["status"],
						"docstatus": cint(existing_att["docstatus"]),
					}
					if existing_att
					else None
				),
				"auto_recoverable": auto_recoverable,
				"secondary_flags": secondary_flags,
				"reason": redact_sensitive_text(reason, max_length=500),
				"recommended_action": recommended_action,
			}
		)

	# ------------------------------------------------------------------
	# Source 2: Unresolved Attendance Sync Inbox Rows (Index-Backed)
	# ------------------------------------------------------------------
	if not clean_emp:
		ib_status_ph = ", ".join(["%s"] * len(UNPROCESSED_INBOX_STATUSES))
		ib_where = [
			f"`status` IN ({ib_status_ph})",
			"(`punch_time` IS NULL OR `punch_time` >= %s)",
		]
		ib_params: list[Any] = [*UNPROCESSED_INBOX_STATUSES, cutoff_dt]
		if clean_branch:
			ib_where.append("`branch_id` = %s")
			ib_params.append(clean_branch)
		if clean_sn:
			ib_where.append("`device_serial_number` = %s")
			ib_params.append(clean_sn)
		if clean_shift:
			linked_devs = _query_linked_enabled_devices(clean_shift, locking_read=False)
			sh_serials = sorted({(d.get("serial_number") or "").strip() for d in linked_devs if d.get("serial_number")})
			sh_branches = sorted({(d.get("branch_id") or "").strip() for d in linked_devs if d.get("branch_id")})
			sh_clauses: list[str] = []
			if sh_serials:
				sh_clauses.append(f"`device_serial_number` IN ({', '.join(['%s'] * len(sh_serials))})")
				ib_params.extend(sh_serials)
			if sh_branches:
				sh_clauses.append(f"((`device` IS NULL OR `device` = '') AND `branch_id` IN ({', '.join(['%s'] * len(sh_branches))}))")
				ib_params.extend(sh_branches)
			if sh_clauses:
				ib_where.append(f"({' OR '.join(sh_clauses)})")
			else:
				ib_where.append("1 = 0")

		ib_rows = frappe.db.sql(
			f"""
			SELECT
				`name`, `branch_id`, `device`, `device_serial_number`,
				`punch_time`, `status`, `retry_count`, `last_error`,
				CASE WHEN IFNULL(`payload_json`, '') = '' THEN 1 ELSE 0 END AS missing_payload
			FROM `tabAttendance Sync Inbox`
			WHERE {" AND ".join(ib_where)}
			ORDER BY `punch_time` ASC, `creation` ASC
			LIMIT %s
			""",
			(*ib_params, source_cap),
			as_dict=True,
		)

		for row in ib_rows:
			ib_dt = _safe_parse_dt(row.get("punch_time"))
			ib_sn = (row.get("device_serial_number") or "").strip()
			ib_status = (row.get("status") or "").strip()
			missing_meta = (ib_dt is None) or (not ib_sn) or bool(cint(row.get("missing_payload")))

			flags = [f"INBOX_STATUS_{ib_status.upper().replace(' ', '_')}"]
			if not row.get("device"):
				flags.append("UNREGISTERED_DEVICE_EVENT")

			if missing_meta:
				category = "INSUFFICIENT_INBOX_METADATA"
				severity = "error"
				reason = (
					f"Unresolved Attendance Sync Inbox row '{row['name']}' is missing required punch_time, "
					"device_serial_number, or payload_json; shift watermark advancement is conservatively held."
				)
				rec_action = "Investigate corrupted Inbox record manually; do not force-advance shift watermark."
			elif ib_status in (INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER):
				category = "UNRESOLVED_INBOX_FAILED_OR_DEAD_LETTER"
				severity = "error"
				err_detail = redact_sensitive_text(row.get("last_error") or "", max_length=200)
				reason = (
					f"Attendance Sync Inbox row '{row['name']}' is in '{ib_status}' (retries={cint(row.get('retry_count'))}), "
					f"conservatively holding linked Shift Type watermark advancement."
					+ (f" Last error: {err_detail}" if err_detail else "")
				)
				rec_action = "Inspect failure reason and recover via inbox.retry_failed_inbox_entries()."
			else:
				category = "UNRESOLVED_INBOX_PENDING_PIPELINE"
				severity = "warning"
				reason = (
					f"Attendance Sync Inbox row '{row['name']}' is still in '{ib_status}', "
					"holding linked Shift Type watermark until processed."
				)
				rec_action = "Allow Cloud Inbox worker to process or trigger Cloud Inbox processing."

			_add_item(
				{
					"entity_doctype": "Attendance Sync Inbox",
					"entity_name": row["name"],
					"severity": severity,
					"category": category,
					"employee": None,
					"employee_checkin": None,
					"punch_uid": row["name"],
					"event_id": row["name"],
					"branch_id": row.get("branch_id"),
					"device": row.get("device"),
					"device_serial_number": ib_sn or None,
					"shift_type": clean_shift,
					"event_time": format_punch_time(ib_dt) if ib_dt else None,
					"attendance_date": str(ib_dt.date()) if ib_dt else None,
					"existing_attendance": None,
					"auto_recoverable": False,
					"secondary_flags": flags,
					"reason": redact_sensitive_text(reason, max_length=500),
					"recommended_action": rec_action,
				}
			)

	# ------------------------------------------------------------------
	# Source 3: Unresolved / Exception Biometric Punch Log Rows (Index-Backed)
	# ------------------------------------------------------------------
	pl_statuses = (PUNCH_STATUS_PENDING, PUNCH_STATUS_UNMAPPED, PUNCH_STATUS_ERROR)
	pl_ph = ", ".join(["%s"] * len(pl_statuses))
	pl_where = [
		f"`status` IN ({pl_ph})",
		"(`punch_time` IS NULL OR `punch_time` >= %s)",
	]
	pl_params: list[Any] = [*pl_statuses, cutoff_dt]
	if clean_branch:
		pl_where.append("`branch_id` = %s")
		pl_params.append(clean_branch)
	if clean_emp:
		pl_where.append("`employee` = %s")
		pl_params.append(clean_emp)
	if clean_sn:
		pl_where.append("`device_serial_number` = %s")
		pl_params.append(clean_sn)
	if clean_shift:
		linked_devs = _query_linked_enabled_devices(clean_shift, locking_read=False)
		sh_serials = sorted({(d.get("serial_number") or "").strip() for d in linked_devs if d.get("serial_number")})
		if sh_serials:
			pl_where.append(f"`device_serial_number` IN ({', '.join(['%s'] * len(sh_serials))})")
			pl_params.extend(sh_serials)
		else:
			pl_where.append("1 = 0")

	pl_rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `branch_id`, `device`, `device_serial_number`,
			`device_user_id`, `employee`, `punch_time`, `status`,
			`last_outcome_code`, `error_message`
		FROM `tabBiometric Punch Log`
		WHERE {" AND ".join(pl_where)}
		ORDER BY `punch_time` DESC, `name` ASC
		LIMIT %s
		""",
		(*pl_params, source_cap),
		as_dict=True,
	)

	for row in pl_rows:
		pl_dt = _safe_parse_dt(row.get("punch_time"))
		pl_sn = (row.get("device_serial_number") or "").strip()
		pl_pin = (row.get("device_user_id") or "").strip()
		pl_st = (row.get("status") or "").strip()

		if pl_dt is None or not pl_sn or not pl_pin:
			category = "INSUFFICIENT_PUNCH_METADATA"
			severity = "error"
			reason = f"Biometric Punch Log '{row['name']}' is missing required punch_time, device_serial_number, or device_user_id."
			rec_action = "Inspect raw_payload manually; punch cannot be safely processed automatically."
		elif pl_st == PUNCH_STATUS_PENDING:
			category = "PENDING_BIOMETRIC_PUNCH_LOG"
			severity = "warning"
			reason = f"Biometric Punch Log '{row['name']}' remains Pending on Cloud HQ and holds linked Shift Type watermark."
			rec_action = "Reprocess via processor.reprocess_biometric_punches() or inspect pending pipeline state."
		elif pl_st == PUNCH_STATUS_UNMAPPED:
			category = "UNMAPPED_BIOMETRIC_EMPLOYEE"
			severity = "error"
			reason = f"Biometric PIN '{pl_pin}' is not mapped to any Employee.attendance_device_id."
			rec_action = "Set Employee.attendance_device_id in HRMS, then run processor.reprocess_biometric_punches()."
		else:
			category = "BIOMETRIC_PUNCH_PROCESSING_ERROR"
			severity = "error"
			err_txt = redact_sensitive_text(row.get("error_message") or row.get("last_outcome_code") or "", max_length=200)
			reason = f"Biometric Punch Log '{row['name']}' failed Cloud processing." + (f" Error: {err_txt}" if err_txt else "")
			rec_action = "Resolve underlying HR/device validation issue, then run processor.reprocess_biometric_punches()."

		_add_item(
			{
				"entity_doctype": "Biometric Punch Log",
				"entity_name": row["name"],
				"severity": severity,
				"category": category,
				"employee": row.get("employee"),
				"employee_checkin": None,
				"punch_uid": row["name"],
				"event_id": row["name"],
				"branch_id": row.get("branch_id"),
				"device": row.get("device"),
				"device_serial_number": pl_sn or None,
				"shift_type": clean_shift,
				"event_time": format_punch_time(pl_dt) if pl_dt else None,
				"attendance_date": str(pl_dt.date()) if pl_dt else None,
				"existing_attendance": None,
				"auto_recoverable": False,
				"secondary_flags": [f"PUNCH_STATUS_{pl_st.upper().replace(' ', '_')}"],
				"reason": redact_sensitive_text(reason, max_length=500),
				"recommended_action": rec_action,
			}
		)

	# ------------------------------------------------------------------
	# Source 4: Biometric-Linked Shift Type Watermark Advisories & Non-Biometric Employee Warning
	# ------------------------------------------------------------------
	if not clean_emp and not clean_sn:
		target_shifts = [clean_shift] if clean_shift else _discover_biometric_linked_shift_types()
		for sn in target_shifts[:50]:
			shift_row = frappe.db.get_value(
				"Shift Type",
				sn,
				[
					"name",
					"enable_auto_attendance",
					"auto_update_last_sync",
					"process_attendance_after",
					"last_sync_of_checkin",
				],
				as_dict=True,
			)
			if not shift_row:
				continue
			ev = _evaluate_shift_row(shift_row, reference_now=ref_now, locking_read=False)
			if clean_branch and ev.linked_devices:
				if not any(d.get("branch_id") == clean_branch for d in ev.linked_devices):
					continue

			if ev.hrms_auto_update_conflict:
				_add_item(
					{
						"entity_doctype": "Shift Type",
						"entity_name": sn,
						"severity": "error",
						"category": "HRMS_AUTO_UPDATE_CONFLICT",
						"employee": None,
						"employee_checkin": None,
						"punch_uid": None,
						"event_id": None,
						"branch_id": clean_branch,
						"device": None,
						"device_serial_number": None,
						"shift_type": sn,
						"event_time": format_punch_time(ev.previous_last_sync) if ev.previous_last_sync else None,
						"attendance_date": None,
						"existing_attendance": None,
						"auto_recoverable": False,
						"secondary_flags": list(ev.warnings),
						"reason": (
							f"Shift Type '{sn}' has HRMS auto_update_last_sync=1, conflicting with safe "
							"multi-branch biometric watermark advancement."
						),
						"recommended_action": "Disable auto_update_last_sync on this Shift Type in HRMS.",
					}
				)
			elif ev.action == "HELD" and ev.reason in (
				"LINKED_DEVICE_MISSING_WATERMARK",
				"HELD_BY_UNPROCESSED_BACKLOG",
			):
				_add_item(
					{
						"entity_doctype": "Shift Type",
						"entity_name": sn,
						"severity": "warning",
						"category": "SHIFT_WATERMARK_HELD",
						"employee": None,
						"employee_checkin": None,
						"punch_uid": None,
						"event_id": None,
						"branch_id": clean_branch,
						"device": None,
						"device_serial_number": None,
						"shift_type": sn,
						"event_time": format_punch_time(ev.previous_last_sync) if ev.previous_last_sync else None,
						"attendance_date": None,
						"existing_attendance": None,
						"auto_recoverable": False,
						"secondary_flags": [ev.reason, *ev.warnings],
						"reason": f"Shift Type '{sn}' watermark advancement is conservatively held ({ev.reason}).",
						"recommended_action": "Resolve missing device watermarks or unprocessed pipeline backlog.",
					}
				)

			# Authoritative non-speculative warning: active employees on this linked shift with blank attendance_device_id
			if ev.linked_device_count > 0:
				non_bio_cnt = _count_non_biometric_employees_on_shift(sn, ref_now.date())
				if non_bio_cnt > 0:
					_add_item(
						{
							"entity_doctype": "Shift Type Advisory",
							"entity_name": sn,
							"severity": "warning",
							"category": "SHIFT_CONTAINS_NON_BIOMETRIC_EMPLOYEES",
							"employee": None,
							"employee_checkin": None,
							"punch_uid": None,
							"event_id": None,
							"branch_id": clean_branch,
							"device": None,
							"device_serial_number": None,
							"shift_type": sn,
							"event_time": format_punch_time(ref_now),
							"attendance_date": None,
							"existing_attendance": None,
							"auto_recoverable": False,
							"secondary_flags": [f"NON_BIOMETRIC_EMPLOYEE_COUNT:{non_bio_cnt}"],
							"reason": (
								f"Biometric-linked Shift Type '{sn}' has {non_bio_cnt} active assigned employee(s) "
								"without an Attendance Device ID. HRMS Auto Attendance processes all eligible "
								"employees assigned to this Shift Type."
							),
							"recommended_action": (
								"Assign Attendance Device IDs to biometric staff or separate non-biometric "
								"employees onto a dedicated Shift Type."
							),
						}
					)

	# Deterministic severity + recency ordering and bounded pagination
	severity_rank = {"error": 0, "investigation": 1, "warning": 2}
	all_items = sorted(
		items_by_key.values(),
		key=lambda it: (
			severity_rank.get(it["severity"], 9),
			it.get("event_time") or "",
			it["entity_doctype"],
			it["entity_name"],
		),
	)

	counts_by_severity: dict[str, int] = {"error": 0, "investigation": 0, "warning": 0}
	counts_by_category: dict[str, int] = {}
	for it in all_items:
		sev = it["severity"]
		counts_by_severity[sev] = counts_by_severity.get(sev, 0) + 1
		cat = it["category"]
		counts_by_category[cat] = counts_by_category.get(cat, 0) + 1

	page_items = all_items[eff_offset : eff_offset + eff_limit]
	return {
		"status": "OK",
		"server_role": cfg["server_role"],
		"sync_enabled": cfg["enabled"],
		"timezone": _get_site_timezone_name(),
		"reference_now": format_punch_time(ref_now),
		"lookback_days": eff_lookback,
		"cutoff": format_punch_time(cutoff_dt),
		"limit": eff_limit,
		"offset": eff_offset,
		"total_exceptions": len(all_items),
		"returned_count": len(page_items),
		"has_more": (eff_offset + eff_limit) < len(all_items),
		"counts_by_severity": counts_by_severity,
		"counts_by_category": counts_by_category,
		"exceptions": page_items,
	}


@frappe.whitelist(methods=["POST"])
def refresh_unassigned_biometric_checkin_shifts(
	checkin_names: list[str] | tuple[str, ...] | str | None = None,
	branch_id: str | None = None,
	employee: str | None = None,
	lookback_days: int = DEFAULT_DIAGNOSTIC_LOOKBACK_DAYS,
	limit: int = DEFAULT_RECOVERY_LIMIT,
	note: str = "Biometric shift refresh recovery",
	lock_timeout: int = DEFAULT_RECOVERY_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Audited Cloud HQ helper to attach unambiguous HRMS shifts to unassigned biometric check-ins.

	Guarantees:
	- Strictly ``Cloud (HQ)`` + ``enabled == 1`` + ``System Manager`` / ``HR Manager`` POST only.
	- Restricts execution exclusively to confirmed biometric-origin ``Employee Checkin`` rows
	  (linked from ``Biometric Punch Log.employee_checkin``); manual/mobile check-ins are refused.
	- Never guesses an ambiguous or missing shift, never overwrites an existing valid
	  ``Shift Type``, and never modifies any ``Attendance`` record.
	- Delegates actual shift calculation to unmodified HRMS ``EmployeeCheckin.fetch_shift()``.
	- Appends an immutable ``SHIFT_REFRESHED_FROM_HRMS`` audit entry into
	  ``Biometric Punch Log.processing_history`` and writes a Run Log only when changes/errors occur.
	"""
	started_mono = time.monotonic()
	actor = _assert_roles(
		AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES,
		"refreshing unassigned biometric checkin shifts",
	)
	_assert_cloud_role_for_api(require_enabled=True)

	explicit_names = _normalize_name_list_arg(
		checkin_names,
		max_items=MAX_RECOVERY_LIMIT,
		field_label="checkin_names",
		required=False,
	)
	eff_limit = max(1, min(MAX_RECOVERY_LIMIT, cint(limit or DEFAULT_RECOVERY_LIMIT)))
	eff_lookback = max(1, min(MAX_DIAGNOSTIC_LOOKBACK_DAYS, cint(lookback_days or DEFAULT_DIAGNOSTIC_LOOKBACK_DAYS)))
	ref_now = _normalize_site_datetime()
	cutoff_dt = ref_now - timedelta(days=eff_lookback)
	clean_branch = (branch_id or "").strip() or None
	clean_emp = (employee or "").strip() or None
	clean_note = redact_sensitive_text(note or "Biometric shift refresh recovery", max_length=300)

	with site_redis_lock(
		LOCK_CLOUD_SHIFT_REFRESH,
		timeout=max(30, cint(lock_timeout)),
		blocking=False,
	) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "LOCK_CONTENDED",
				"actor": actor,
				"evaluated": 0,
				"refreshed": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}

		# Revalidate Cloud role & enabled configuration after acquiring Redis lock.
		enabled_now, role_now, _auto_adv = _read_cloud_completion_gate()
		if not enabled_now:
			return {
				"status": "Skipped",
				"reason": "SYNC_DISABLED",
				"actor": actor,
				"evaluated": 0,
				"refreshed": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}
		if role_now != SERVER_ROLE_CLOUD:
			return {
				"status": "Skipped",
				"reason": "NOT_CLOUD_SERVER",
				"actor": actor,
				"evaluated": 0,
				"refreshed": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}

		candidates: list[tuple[str, str | None]] = []
		if explicit_names is not None:
			ph = ", ".join(["%s"] * len(explicit_names))
			bpl_map = {
				r["employee_checkin"]: r["name"]
				for r in frappe.db.sql(
					f"""
					SELECT `name`, `employee_checkin`
					FROM `tabBiometric Punch Log`
					WHERE `employee_checkin` IN ({ph})
					""",
					tuple(explicit_names),
					as_dict=True,
				)
			}
			for ck_name in explicit_names:
				candidates.append((ck_name, bpl_map.get(ck_name)))
		else:
			where_parts = [
				"bpl.`status` = %s",
				"bpl.`punch_time` >= %s",
				"IFNULL(bpl.`employee_checkin`, '') != ''",
				"IFNULL(ec.`attendance`, '') = ''",
				"""(
					IFNULL(ec.`shift`, '') = ''
					OR ec.`offshift` = 1
					OR (IFNULL(ec.`shift`, '') != '' AND st.`name` IS NULL)
					OR ec.`shift_start` IS NULL
					OR ec.`shift_actual_end` IS NULL
				)""",
			]
			params: list[Any] = [PUNCH_STATUS_PROCESSED, cutoff_dt]
			if clean_branch:
				where_parts.append("bpl.`branch_id` = %s")
				params.append(clean_branch)
			if clean_emp:
				where_parts.append("bpl.`employee` = %s")
				params.append(clean_emp)
			rows = frappe.db.sql(
				f"""
				SELECT ec.`name` AS checkin_name, bpl.`name` AS punch_uid
				FROM `tabBiometric Punch Log` AS bpl
				INNER JOIN `tabEmployee Checkin` AS ec
				        ON ec.`name` = bpl.`employee_checkin`
				LEFT JOIN `tabShift Type` AS st
				       ON st.`name` = ec.`shift`
				WHERE {" AND ".join(where_parts)}
				ORDER BY bpl.`punch_time` ASC, bpl.`name` ASC
				LIMIT %s
				""",
				(*params, eff_limit),
				as_dict=True,
			)
			candidates = [(r["checkin_name"], r["punch_uid"]) for r in rows]

		refreshed_count = 0
		skipped_count = 0
		failed_count = 0
		results: list[dict[str, Any]] = []

		for ck_name, punch_uid in candidates:
			if not punch_uid:
				skipped_count += 1
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": None,
						"status": "Skipped",
						"reason": "NOT_BIOMETRIC_ORIGIN",
					}
				)
				continue

			sp = f"p4_shref_{secrets.token_hex(4)}"
			frappe.db.savepoint(sp)
			try:
				ck_lock = frappe.db.sql(
					"""
					SELECT `name`, `employee`, `time`, `log_type`, `shift`, `shift_start`,
					       `shift_actual_end`, `offshift`, `attendance`, `skip_auto_attendance`
					FROM `tabEmployee Checkin`
					WHERE `name` = %s
					FOR UPDATE
					""",
					(ck_name,),
					as_dict=True,
				)
				if not ck_lock:
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"status": "Skipped",
							"reason": "CHECKIN_NOT_FOUND",
						}
					)
					continue

				ck_row = ck_lock[0]
				if ck_row.get("attendance"):
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Skipped",
							"reason": "ALREADY_LINKED_TO_ATTENDANCE",
							"attendance": ck_row.get("attendance"),
						}
					)
					continue

				existing_shift = (ck_row.get("shift") or "").strip() or None
				existing_offshift = cint(ck_row.get("offshift"))
				if (
					existing_shift
					and existing_offshift == 0
					and frappe.db.exists("Shift Type", existing_shift)
					and ck_row.get("shift_start") is not None
					and ck_row.get("shift_actual_end") is not None
				):
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"shift_type": existing_shift,
							"status": "Skipped",
							"reason": "ALREADY_HAS_VALID_SHIFT",
						}
					)
					continue

				ck_dt = _safe_parse_dt(ck_row.get("time"))
				if ck_dt is None or not ck_row.get("employee"):
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"status": "Skipped",
							"reason": "INSUFFICIENT_CHECKIN_METADATA",
						}
					)
					continue

				res_shift, res_code, shift_candidates = _resolve_unambiguous_hrms_shift(
					ck_row["employee"], ck_dt
				)
				if res_code != "UNAMBIGUOUS_MATCH" or not res_shift:
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Skipped",
							"reason": res_code,
							"candidate_shifts": shift_candidates,
						}
					)
					continue

				# Guard HRMS strict Log Type shift rule before delegating to fetch_shift().
				determine_mode = frappe.db.get_value(
					"Shift Type", res_shift, "determine_check_in_and_check_out"
				)
				if (
					determine_mode == STRICT_LOG_TYPE_SHIFT_MODE
					and not (ck_row.get("log_type") or "").strip()
					and not cint(ck_row.get("skip_auto_attendance"))
				):
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"shift_type": res_shift,
							"status": "Skipped",
							"reason": "SHIFT_REQUIRES_LOG_TYPE",
						}
					)
					continue

				# Lock linked Biometric Punch Log for append-only audit entry.
				frappe.db.sql(
					"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` = %s FOR UPDATE",
					(punch_uid,),
				)

				before_state = {
					"shift": existing_shift,
					"offshift": existing_offshift,
					"shift_start": format_punch_time(ck_row["shift_start"]) if ck_row.get("shift_start") else None,
					"shift_actual_end": (
						format_punch_time(ck_row["shift_actual_end"]) if ck_row.get("shift_actual_end") else None
					),
				}

				# Delegate strictly to unmodified HRMS EmployeeCheckin.fetch_shift().
				checkin_doc = frappe.get_doc("Employee Checkin", ck_name)
				checkin_doc.fetch_shift()
				if not checkin_doc.shift or cint(checkin_doc.offshift) != 0:
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Skipped",
							"reason": "HRMS_FETCH_SHIFT_UNRESOLVED",
						}
					)
					continue

				checkin_doc.flags.ignore_validate = True
				checkin_doc.save(ignore_permissions=True)

				after_state = {
					"shift": checkin_doc.shift,
					"offshift": cint(checkin_doc.offshift),
					"shift_start": (
						format_punch_time(checkin_doc.shift_start) if checkin_doc.shift_start else None
					),
					"shift_actual_end": (
						format_punch_time(checkin_doc.shift_actual_end) if checkin_doc.shift_actual_end else None
					),
				}

				punch_doc = frappe.get_doc("Biometric Punch Log", punch_uid)
				punch_doc.processing_history = append_processing_history(
					punch_doc.processing_history,
					{
						"event": "SHIFT_REFRESHED_FROM_HRMS",
						"actor": actor,
						"employee": checkin_doc.employee,
						"employee_checkin": ck_name,
						"before_state": before_state,
						"after_state": after_state,
						"note": clean_note,
					},
				)
				punch_doc.save(ignore_permissions=True)
				frappe.db.commit()

				refreshed_count += 1
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": punch_uid,
						"employee": checkin_doc.employee,
						"status": "Refreshed",
						"reason": "SHIFT_REFRESHED_FROM_HRMS",
						"before_state": before_state,
						"after_state": after_state,
						"actor": actor,
						"timestamp": format_punch_time(now_datetime()),
					}
				)
			except Exception as exc:
				try:
					frappe.db.rollback(save_point=sp)
				except Exception:
					frappe.db.rollback()
				failed_count += 1
				safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=400)
				try:
					frappe.log_error(
						title=f"Biometric Shift Refresh Error ({ck_name})",
						message=safe_err,
					)
				except Exception:
					pass
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": punch_uid,
						"status": "Failed",
						"reason": "SHIFT_REFRESH_ERROR",
						"error_message": safe_err,
					}
				)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log_name = None
		if refreshed_count > 0 or failed_count > 0:
			run_status = "Success" if failed_count == 0 else ("Partial" if refreshed_count > 0 else "Failed")
			run_log_name = _record_completion_run_log(
				status=run_status,
				started_at=ref_now,
				duration_ms=duration_ms,
				records_fetched=len(candidates),
				records_new=refreshed_count,
				records_synced=refreshed_count,
				records_failed=failed_count,
				message=(
					f"refresh_biometric_shifts by {actor}; evaluated={len(candidates)}; "
					f"refreshed={refreshed_count}; skipped={skipped_count}; failed={failed_count}"
				),
			)
			frappe.db.commit()

		overall_status = (
			"OK" if failed_count == 0 else ("Partial" if (refreshed_count > 0 or skipped_count > 0) else "Failed")
		)
		return {
			"status": overall_status,
			"reason": "COMPLETED",
			"actor": actor,
			"evaluated": len(candidates),
			"refreshed": refreshed_count,
			"skipped": skipped_count,
			"failed": failed_count,
			"duration_ms": duration_ms,
			"run_log": run_log_name,
			"results": results,
		}


@frappe.whitelist(methods=["POST"])
def requeue_skipped_biometric_checkins(
	checkin_names: list[str] | tuple[str, ...] | str,
	note: str = "Manual HR review: requeue skipped biometric checkin",
	lock_timeout: int = DEFAULT_RECOVERY_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Audited Cloud HQ helper to safely clear ``skip_auto_attendance`` on eligible biometric check-ins.

	Guarantees:
	- Strictly ``Cloud (HQ)`` + ``enabled == 1`` + ``System Manager`` / ``HR Manager`` POST only.
	- Requires explicit bounded ``checkin_names`` (never performs blind bulk unskipping).
	- Restricts recovery strictly to biometric-origin check-ins linked from ``Biometric Punch Log``.
	- Investigates the original skip cause via HRMS Comments; refuses when the cause is
	  unestablished (e.g., manual HR skip) or a non-duplicate validation failure
	  (``MANUAL_INTERVENTION_REQUIRED``).
	- Refuses when any active blocking ``Attendance`` (``docstatus < 2``) still exists for that
	  ``(employee, attendance_date)`` (``EXISTING_ATTENDANCE_CONFLICT``) and never overwrites,
	  cancels, or deletes existing ``Attendance``.
	- Idempotent on repeated execution (``ALREADY_NOT_SKIPPED``).
	- Appends an immutable ``REQUEUED_FOR_AUTO_ATTENDANCE`` audit entry with before/after state,
	  cause, operator, timestamp, and note to ``Biometric Punch Log.processing_history``.
	"""
	started_mono = time.monotonic()
	actor = _assert_roles(
		AUTHORIZED_DIAGNOSTIC_AND_ATTENDANCE_ROLES,
		"requeueing skipped biometric checkins",
	)
	_assert_cloud_role_for_api(require_enabled=True)

	target_names = _normalize_name_list_arg(
		checkin_names,
		max_items=MAX_RECOVERY_LIMIT,
		field_label="checkin_names",
		required=True,
	) or []
	ref_now = _normalize_site_datetime()
	clean_note = redact_sensitive_text(
		note or "Manual HR review: requeue skipped biometric checkin",
		max_length=300,
	)

	with site_redis_lock(
		LOCK_CLOUD_REQUEUE_SKIPPED,
		timeout=max(30, cint(lock_timeout)),
		blocking=False,
	) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "LOCK_CONTENDED",
				"actor": actor,
				"evaluated": 0,
				"requeued": 0,
				"unchanged": 0,
				"blocked": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}

		# Revalidate Cloud role & enabled configuration after acquiring Redis lock.
		enabled_now, role_now, _auto_adv = _read_cloud_completion_gate()
		if not enabled_now:
			return {
				"status": "Skipped",
				"reason": "SYNC_DISABLED",
				"actor": actor,
				"evaluated": 0,
				"requeued": 0,
				"unchanged": 0,
				"blocked": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}
		if role_now != SERVER_ROLE_CLOUD:
			return {
				"status": "Skipped",
				"reason": "NOT_CLOUD_SERVER",
				"actor": actor,
				"evaluated": 0,
				"requeued": 0,
				"unchanged": 0,
				"blocked": 0,
				"skipped": 0,
				"failed": 0,
				"run_log": None,
				"results": [],
			}

		ph = ", ".join(["%s"] * len(target_names))
		bpl_map = {
			r["employee_checkin"]: r["name"]
			for r in frappe.db.sql(
				f"""
				SELECT `name`, `employee_checkin`
				FROM `tabBiometric Punch Log`
				WHERE `employee_checkin` IN ({ph})
				""",
				tuple(target_names),
				as_dict=True,
			)
		}

		requeued_count = 0
		unchanged_count = 0
		blocked_count = 0
		skipped_count = 0
		failed_count = 0
		results: list[dict[str, Any]] = []

		for ck_name in target_names:
			punch_uid = bpl_map.get(ck_name)
			if not punch_uid:
				skipped_count += 1
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": None,
						"status": "Skipped",
						"reason": "NOT_BIOMETRIC_ORIGIN",
					}
				)
				continue

			sp = f"p4_req_{secrets.token_hex(4)}"
			frappe.db.savepoint(sp)
			try:
				ck_rows = frappe.db.sql(
					"""
					SELECT `name`, `employee`, `time`, `shift`, `shift_start`,
					       `shift_actual_end`, `offshift`, `attendance`, `skip_auto_attendance`
					FROM `tabEmployee Checkin`
					WHERE `name` = %s
					FOR UPDATE
					""",
					(ck_name,),
					as_dict=True,
				)
				if not ck_rows:
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"status": "Skipped",
							"reason": "CHECKIN_NOT_FOUND",
						}
					)
					continue

				ck_row = ck_rows[0]
				if ck_row.get("attendance"):
					frappe.db.rollback(save_point=sp)
					skipped_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Skipped",
							"reason": "ALREADY_LINKED_TO_ATTENDANCE",
							"attendance": ck_row.get("attendance"),
						}
					)
					continue

				if cint(ck_row.get("skip_auto_attendance")) == 0:
					frappe.db.rollback(save_point=sp)
					unchanged_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Unchanged",
							"reason": "ALREADY_NOT_SKIPPED",
						}
					)
					continue

				shift_val = (ck_row.get("shift") or "").strip() or None
				if cint(ck_row.get("offshift")) == 1 or not shift_val or not frappe.db.exists("Shift Type", shift_val):
					frappe.db.rollback(save_point=sp)
					blocked_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"status": "Blocked",
							"reason": "UNASSIGNED_OR_OFFSHIFT_CHECKIN",
						}
					)
					continue

				att_dt = _safe_parse_dt(ck_row.get("shift_start")) or _safe_parse_dt(ck_row.get("time"))
				if att_dt is None or not ck_row.get("employee"):
					frappe.db.rollback(save_point=sp)
					blocked_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"status": "Blocked",
							"reason": "INSUFFICIENT_CHECKIN_METADATA",
						}
					)
					continue

				att_date = att_dt.date()
				conflict = _find_active_attendance_conflict(
					ck_row["employee"], att_date, locking_read=True
				)
				if conflict:
					frappe.db.rollback(save_point=sp)
					blocked_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"attendance_date": str(att_date),
							"status": "Blocked",
							"reason": "EXISTING_ATTENDANCE_CONFLICT",
							"existing_attendance": {
								"name": conflict["name"],
								"status": conflict["status"],
								"docstatus": cint(conflict["docstatus"]),
							},
						}
					)
					continue

				# Investigate skip_auto_attendance cause via HRMS Comments — NEVER reset blindly!
				comment_rows = frappe.db.sql(
					"""
					SELECT `content`
					FROM `tabComment`
					WHERE `reference_doctype` = 'Employee Checkin'
					  AND `comment_type` = 'Comment'
					  AND `reference_name` = %s
					ORDER BY `creation` DESC
					""",
					(ck_name,),
					as_dict=True,
				)
				cause_code, safely_requeueable, cause_excerpt = _classify_skip_cause(
					[r.get("content") or "" for r in comment_rows]
				)
				if not safely_requeueable:
					frappe.db.rollback(save_point=sp)
					blocked_count += 1
					results.append(
						{
							"employee_checkin": ck_name,
							"punch_uid": punch_uid,
							"employee": ck_row.get("employee"),
							"attendance_date": str(att_date),
							"status": "Blocked",
							"reason": "MANUAL_INTERVENTION_REQUIRED",
							"skip_cause": cause_code,
							"skip_comment_excerpt": cause_excerpt,
						}
					)
					continue

				# Lock linked Biometric Punch Log before mutating skip flag & recording audit history.
				frappe.db.sql(
					"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` = %s FOR UPDATE",
					(punch_uid,),
				)

				before_state = {
					"skip_auto_attendance": 1,
					"attendance": None,
					"shift": shift_val,
				}
				after_state = {
					"skip_auto_attendance": 0,
					"attendance": None,
					"shift": shift_val,
				}
				action_ts = format_punch_time(now_datetime())

				frappe.db.set_value(
					"Employee Checkin",
					ck_name,
					"skip_auto_attendance",
					0,
					update_modified=True,
				)

				punch_doc = frappe.get_doc("Biometric Punch Log", punch_uid)
				punch_doc.processing_history = append_processing_history(
					punch_doc.processing_history,
					{
						"event": "REQUEUED_FOR_AUTO_ATTENDANCE",
						"actor": actor,
						"timestamp": action_ts,
						"employee": ck_row["employee"],
						"employee_checkin": ck_name,
						"shift": shift_val,
						"attendance_date": str(att_date),
						"skip_cause": cause_code,
						"before_state": before_state,
						"after_state": after_state,
						"note": clean_note,
					},
				)
				punch_doc.save(ignore_permissions=True)
				frappe.db.commit()

				requeued_count += 1
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": punch_uid,
						"employee": ck_row["employee"],
						"shift_type": shift_val,
						"attendance_date": str(att_date),
						"status": "Requeued",
						"reason": "REQUEUED_FOR_AUTO_ATTENDANCE",
						"skip_cause": cause_code,
						"before_state": before_state,
						"after_state": after_state,
						"actor": actor,
						"timestamp": action_ts,
					}
				)
			except Exception as exc:
				try:
					frappe.db.rollback(save_point=sp)
				except Exception:
					frappe.db.rollback()
				failed_count += 1
				safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=400)
				try:
					frappe.log_error(
						title=f"Biometric Checkin Requeue Error ({ck_name})",
						message=safe_err,
					)
				except Exception:
					pass
				results.append(
					{
						"employee_checkin": ck_name,
						"punch_uid": punch_uid,
						"status": "Failed",
						"reason": "REQUEUE_ERROR",
						"error_message": safe_err,
					}
				)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log_name = None
		if requeued_count > 0 or failed_count > 0:
			run_status = "Success" if failed_count == 0 else ("Partial" if requeued_count > 0 else "Failed")
			run_log_name = _record_completion_run_log(
				status=run_status,
				started_at=ref_now,
				duration_ms=duration_ms,
				records_fetched=len(target_names),
				records_new=requeued_count,
				records_synced=requeued_count,
				records_failed=failed_count,
				message=(
					f"requeue_skipped_checkins by {actor}; evaluated={len(target_names)}; "
					f"requeued={requeued_count}; unchanged={unchanged_count}; "
					f"blocked={blocked_count}; skipped={skipped_count}; failed={failed_count}"
				),
			)
			frappe.db.commit()

		overall_status = (
			"OK"
			if failed_count == 0
			else ("Partial" if (requeued_count > 0 or unchanged_count > 0) else "Failed")
		)
		return {
			"status": overall_status,
			"reason": "COMPLETED",
			"actor": actor,
			"evaluated": len(target_names),
			"requeued": requeued_count,
			"unchanged": unchanged_count,
			"blocked": blocked_count,
			"skipped": skipped_count,
			"failed": failed_count,
			"duration_ms": duration_ms,
			"run_log": run_log_name,
			"results": results,
		}

