# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Dual-guarded attendance sync watermark engine (Local Branch & Cloud HQ).

Step 3.2 responsibilities:
- Strictly distinguish three independent watermarks:
  1. Device Pull Watermark: Local Branch ``Biometric Device.last_pulled_punch_time``
     (owned by Phase 2 ``zk_pull.py``; never mutated by USB import or watermark sync).
  2. Local Branch Delivery Confirmation Watermark (``W_branch``): Local Branch
     ``Biometric Device.last_sync_watermark`` — highest timestamp for which zero
     earlier unsynced local ``Biometric Punch Log`` or ``Attendance Sync Outbox``
     records exist.
  3. Cloud Durable Processing Watermark (``W_cloud``): Cloud HQ
     ``Biometric Device.last_sync_watermark`` — highest timestamp for which Cloud
     has durably processed all prior ``Attendance Sync Inbox`` events (never
     advancing merely on ``Received``, ``Processing``, ``Retry``, ``Failed``, or
     ``Dead Letter`` events).
- Guarantee strict monotonicity: watermarks NEVER move backwards.
- Preserve full eligibility of late-arriving historical punches (e.g., USB imports
  older than an established watermark) and append an immutable
  ``LATE_ARRIVAL_AFTER_WATERMARK`` audit entry into Cloud
  ``Biometric Punch Log.processing_history``.
- Never create HTTP endpoints in this module and NEVER modify
  ``Shift Type.last_sync_of_checkin`` (deferred strictly to Phase 4).
"""

from __future__ import annotations

import json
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
	DELIVERY_MODE_DIRECT,
	DELIVERY_MODE_OUTBOX,
	INBOX_STATUS_DEAD_LETTER,
	INBOX_STATUS_FAILED,
	INBOX_STATUS_PROCESSED,
	INBOX_STATUS_PROCESSING,
	INBOX_STATUS_RECEIVED,
	INBOX_STATUS_RETRY,
	OUTBOX_STATUS_DEAD_LETTER,
	OUTBOX_STATUS_FAILED,
	OUTBOX_STATUS_PENDING,
	OUTBOX_STATUS_RETRY,
	OUTBOX_STATUS_SENDING,
	PUNCH_STATUS_SYNCED,
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	UNSYNCED_BRANCH_PUNCH_STATUSES,
	append_processing_history,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.locks import make_site_lock_key
from jahan_kodak.biometric.transport import (
	ENDPOINT_SYNC_WATERMARK,
	TransportConfig,
	load_transport_config,
	post_signed_json,
)

RUN_TYPE_WATERMARK_SYNC = "Watermark Sync"

UNPROCESSED_INBOX_STATUSES: tuple[str, ...] = (
	INBOX_STATUS_RECEIVED,
	INBOX_STATUS_PROCESSING,
	INBOX_STATUS_RETRY,
	INBOX_STATUS_FAILED,
	INBOX_STATUS_DEAD_LETTER,
)

UNSYNCED_OUTBOX_STATUSES: tuple[str, ...] = (
	OUTBOX_STATUS_PENDING,
	OUTBOX_STATUS_SENDING,
	OUTBOX_STATUS_RETRY,
	OUTBOX_STATUS_FAILED,
	OUTBOX_STATUS_DEAD_LETTER,
)

ALLOWED_TELEMETRY_CONNECTION_STATUSES = frozenset(
	{"Never Connected", "Online", "Stale", "Offline"}
)

_DELIVERY_MODE_SHORT_LABEL = {
	DELIVERY_MODE_DIRECT: "Direct to Cloud",
	DELIVERY_MODE_OUTBOX: "Local Queue Sync",
}


@dataclass(frozen=True)
class CloudWatermarkComputation:
	"""Result of computing a device's Cloud Durable Processing Watermark."""

	device_serial_number: str
	device_name: str | None
	previous_watermark: datetime | None
	effective_watermark: datetime | None
	advanced: bool
	unprocessed_inbox_count: int
	oldest_unprocessed_punch_time: datetime | None
	max_processed_punch_time: datetime | None
	reported_branch_watermark: datetime | None
	reason: str

	def to_dict(self) -> dict[str, Any]:
		return {
			"device_serial_number": self.device_serial_number,
			"device_name": self.device_name,
			"previous_watermark": format_punch_time(self.previous_watermark) if self.previous_watermark else None,
			"effective_watermark": format_punch_time(self.effective_watermark) if self.effective_watermark else None,
			"advanced": self.advanced,
			"unprocessed_inbox_count": self.unprocessed_inbox_count,
			"oldest_unprocessed_punch_time": (
				format_punch_time(self.oldest_unprocessed_punch_time) if self.oldest_unprocessed_punch_time else None
			),
			"max_processed_punch_time": (
				format_punch_time(self.max_processed_punch_time) if self.max_processed_punch_time else None
			),
			"reported_branch_watermark": (
				format_punch_time(self.reported_branch_watermark) if self.reported_branch_watermark else None
			),
			"reason": self.reason,
		}


@dataclass(frozen=True)
class BranchWatermarkSnapshot:
	"""Computed Local Branch delivery-confirmation watermark & telemetry for one device."""

	device_name: str
	serial_number: str
	previous_watermark: datetime | None
	confirmed_sync_watermark: datetime | None
	advanced: bool
	unsynced_punch_count: int
	oldest_unsynced_punch_time: datetime | None
	device_pull_watermark: datetime | None
	connection_status: str
	firmware_version: str
	device_user_count: int
	device_log_count: int
	device_log_capacity: int
	last_device_time: datetime | None
	last_heartbeat_at: datetime | None
	last_successful_pull_at: datetime | None
	last_error: str

	def to_wire_dict(self) -> dict[str, Any]:
		return {
			"serial_number": self.serial_number,
			"connection_status": self.connection_status,
			"firmware_version": self.firmware_version,
			"device_user_count": self.device_user_count,
			"device_log_count": self.device_log_count,
			"device_log_capacity": self.device_log_capacity,
			"last_device_time": format_punch_time(self.last_device_time) if self.last_device_time else None,
			"last_heartbeat_at": format_punch_time(self.last_heartbeat_at) if self.last_heartbeat_at else None,
			"last_successful_pull_at": (
				format_punch_time(self.last_successful_pull_at) if self.last_successful_pull_at else None
			),
			"last_pulled_punch_time": (
				format_punch_time(self.device_pull_watermark) if self.device_pull_watermark else None
			),
			"confirmed_sync_watermark": (
				format_punch_time(self.confirmed_sync_watermark) if self.confirmed_sync_watermark else None
			),
			"unsynced_punch_count": self.unsynced_punch_count,
			"oldest_unsynced_punch_time": (
				format_punch_time(self.oldest_unsynced_punch_time) if self.oldest_unsynced_punch_time else None
			),
			"last_error": self.last_error,
		}


def _safe_parse_dt(value: datetime | str | None) -> datetime | None:
	if not value:
		return None
	try:
		return normalize_punch_time(value)
	except Exception:
		return None


def _watermark_throttle_key(branch_id: str) -> str:
	return make_site_lock_key(f"watermark_report_last::{branch_id}")


def _query_cloud_inbox_bounds(device_serial_number: str) -> tuple[int, datetime | None, datetime | None]:
	"""Return ``(unprocessed_count, oldest_unprocessed_ts, max_processed_ts)`` for a Cloud device.

	Uses ``LOCK IN SHARE MODE`` current reads so MariaDB REPEATABLE READ transactions
	always observe Inbox transitions committed by concurrent workers.
	"""
	sn = (device_serial_number or "").strip()
	if not sn:
		return 0, None, None

	placeholders = ", ".join(["%s"] * len(UNPROCESSED_INBOX_STATUSES))
	unproc_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt, MIN(`punch_time`) AS oldest_ts
		FROM `tabAttendance Sync Inbox`
		WHERE `device_serial_number` = %s
		  AND `status` IN ({placeholders})
		LOCK IN SHARE MODE
		""",
		(sn, *UNPROCESSED_INBOX_STATUSES),
		as_dict=True,
	)
	unproc_count = cint(unproc_row[0]["cnt"]) if unproc_row else 0
	oldest_unproc = _safe_parse_dt(unproc_row[0]["oldest_ts"]) if unproc_row else None

	if unproc_count > 0 and oldest_unproc is not None:
		# Contiguous processed frontier strictly preceding the earliest unprocessed punch.
		proc_row = frappe.db.sql(
			"""
			SELECT MAX(`punch_time`) AS max_ts
			FROM `tabAttendance Sync Inbox`
			WHERE `device_serial_number` = %s
			  AND `status` = %s
			  AND `punch_time` < %s
			LOCK IN SHARE MODE
			""",
			(sn, INBOX_STATUS_PROCESSED, oldest_unproc),
			as_dict=True,
		)
	else:
		proc_row = frappe.db.sql(
			"""
			SELECT MAX(`punch_time`) AS max_ts
			FROM `tabAttendance Sync Inbox`
			WHERE `device_serial_number` = %s
			  AND `status` = %s
			LOCK IN SHARE MODE
			""",
			(sn, INBOX_STATUS_PROCESSED),
			as_dict=True,
		)

	max_proc = _safe_parse_dt(proc_row[0]["max_ts"]) if proc_row else None
	return unproc_count, oldest_unproc, max_proc


def compute_cloud_device_watermark(
	device_serial_number: str,
	*,
	device_name: str | None = None,
	existing_cloud_watermark: datetime | str | None = None,
	reported_branch_watermark: datetime | str | None = None,
	branch_unsynced_count: int = 0,
	branch_connection_status: str | None = None,
) -> CloudWatermarkComputation:
	"""Compute the strictly monotonic Cloud Durable Processing Watermark for a device.

	Rules:
	1. NEVER moves backwards below ``existing_cloud_watermark``.
	2. NEVER advances past any unprocessed ``Attendance Sync Inbox`` event
	   (``Received``, ``Processing``, ``Retry``, ``Failed``, ``Dead Letter``).
	3. When unprocessed Inbox events exist, may advance at most to the highest
	   ``Processed`` Inbox punch strictly earlier than ``oldest_unprocessed``.
	4. When zero unprocessed Inbox events exist:
	   - If a confirmed ``reported_branch_watermark`` is supplied with
	     ``branch_unsynced_count == 0`` (e.g., quiet shift with zero punches
	     and an Online branch pull), allows advancing monotonically up to
	     ``max(reported_branch_watermark, max_processed_punch_time)``.
	   - Otherwise advances monotonically up to ``max_processed_punch_time``
	     (reflecting only durably processed events).
	"""
	sn = (device_serial_number or "").strip()
	prev_wm = _safe_parse_dt(existing_cloud_watermark)
	branch_wm = _safe_parse_dt(reported_branch_watermark)
	unsynced_branch = max(0, cint(branch_unsynced_count))

	unproc_count, oldest_unproc, max_proc = _query_cloud_inbox_bounds(sn)

	candidate: datetime | None = None
	reason = "UNCHANGED"

	if unproc_count > 0:
		# Unprocessed Cloud Inbox rows exist: never advance past oldest_unproc,
		# and only advance to genuinely processed events strictly earlier than oldest_unproc.
		if max_proc is not None:
			candidate = min(max_proc, branch_wm) if branch_wm is not None else max_proc
			reason = "CAPPED_BY_UNPROCESSED_INBOX"
		else:
			candidate = None
			reason = "HELD_BY_UNPROCESSED_INBOX"
	else:
		# Zero unprocessed Cloud Inbox rows.
		if branch_wm is not None:
			if unsynced_branch == 0 and (branch_connection_status in (None, "", "Online")):
				candidate = max(branch_wm, max_proc) if max_proc is not None else branch_wm
				reason = "CONFIRMED_BRANCH_AND_CLOUD_CLEAR"
			elif max_proc is not None:
				# Branch still reports local unsynced backlog: bound by both branch confirmation and processed work.
				candidate = min(branch_wm, max_proc)
				reason = "BOUNDED_BY_BRANCH_BACKLOG_AND_PROCESSED"
			else:
				candidate = None
				reason = "HELD_BY_BRANCH_BACKLOG"
		elif max_proc is not None:
			candidate = max_proc
			reason = "ADVANCED_FROM_PROCESSED_INBOX"
		else:
			candidate = None
			reason = "NO_PROCESSED_EVENTS"

	# Strict monotonicity: NEVER move backwards.
	if prev_wm is not None and candidate is not None:
		effective = max(prev_wm, candidate)
	elif prev_wm is not None:
		effective = prev_wm
	else:
		effective = candidate

	advanced = bool(effective is not None and (prev_wm is None or effective > prev_wm))
	if not advanced and prev_wm is not None and candidate is not None and candidate < prev_wm:
		reason = "FROZEN_MONOTONIC_BELOW_EXISTING"

	return CloudWatermarkComputation(
		device_serial_number=sn,
		device_name=device_name,
		previous_watermark=prev_wm,
		effective_watermark=effective,
		advanced=advanced,
		unprocessed_inbox_count=unproc_count,
		oldest_unprocessed_punch_time=oldest_unproc,
		max_processed_punch_time=max_proc,
		reported_branch_watermark=branch_wm,
		reason=reason,
	)


def advance_cloud_watermark_from_processed_inbox(
	device_serial_number: str,
	*,
	device_name: str | None = None,
) -> CloudWatermarkComputation:
	"""Advance Cloud HQ ``Biometric Device.last_sync_watermark`` from durably processed Inbox rows.

	Executes within the caller's database transaction (never commits internally) and
	never touches ``Shift Type.last_sync_of_checkin``.
	"""
	sn = (device_serial_number or "").strip()
	if not sn:
		return CloudWatermarkComputation(
			device_serial_number="",
			device_name=device_name,
			previous_watermark=None,
			effective_watermark=None,
			advanced=False,
			unprocessed_inbox_count=0,
			oldest_unprocessed_punch_time=None,
			max_processed_punch_time=None,
			reported_branch_watermark=None,
			reason="MISSING_SERIAL_NUMBER",
		)

	dev_row = None
	if device_name:
		rows = frappe.db.sql(
			"""
			SELECT `name`, `serial_number`, `last_sync_watermark`
			FROM `tabBiometric Device`
			WHERE `name` = %s
			FOR UPDATE
			""",
			(device_name,),
			as_dict=True,
		)
		dev_row = rows[0] if rows else None

	if dev_row is None:
		rows = frappe.db.sql(
			"""
			SELECT `name`, `serial_number`, `last_sync_watermark`
			FROM `tabBiometric Device`
			WHERE `serial_number` = %s
			FOR UPDATE
			""",
			(sn,),
			as_dict=True,
		)
		dev_row = rows[0] if rows else None

	if not dev_row:
		# D1: unregistered device punches are preserved without requiring a Cloud Device row.
		return compute_cloud_device_watermark(
			sn,
			device_name=None,
			existing_cloud_watermark=None,
		)

	comp = compute_cloud_device_watermark(
		sn,
		device_name=dev_row["name"],
		existing_cloud_watermark=dev_row.get("last_sync_watermark"),
	)
	if comp.advanced and comp.effective_watermark is not None:
		frappe.db.set_value(
			"Biometric Device",
			dev_row["name"],
			"last_sync_watermark",
			comp.effective_watermark,
			update_modified=True,
		)
	return comp


def check_and_record_late_arrival(
	*,
	device_serial_number: str,
	punch_uid: str,
	punch_time: datetime | str,
	device_name: str | None = None,
	source_channel: str = "Branch Sync",
	actor: str = "Administrator",
	ignore_links_for_reconciled: bool = False,
) -> dict[str, Any]:
	"""Detect historical punches arriving older than the device's Cloud watermark and log audit evidence.

	Appends a single idempotent ``LATE_ARRIVAL_AFTER_WATERMARK`` entry to Cloud
	``Biometric Punch Log.processing_history`` inside the caller's transaction
	(never commits internally, never alters immutable evidence fields, and never
	moves ``last_sync_watermark`` backwards).
	"""
	sn = (device_serial_number or "").strip()
	norm_punch_dt = normalize_punch_time(punch_time)

	dev_watermark_raw = None
	resolved_dev_name = device_name
	if resolved_dev_name:
		dev_watermark_raw = frappe.db.get_value(
			"Biometric Device", resolved_dev_name, "last_sync_watermark"
		)
	elif sn:
		dev_meta = frappe.db.get_value(
			"Biometric Device",
			{"serial_number": sn},
			["name", "last_sync_watermark"],
			as_dict=True,
		)
		if dev_meta:
			resolved_dev_name = dev_meta["name"]
			dev_watermark_raw = dev_meta.get("last_sync_watermark")

	dev_wm = _safe_parse_dt(dev_watermark_raw)
	if dev_wm is None or norm_punch_dt >= dev_wm:
		return {
			"is_late_arrival": False,
			"device_name": resolved_dev_name,
			"device_watermark": format_punch_time(dev_wm) if dev_wm else None,
		}

	# Historical punch predates the already-established Cloud durable processing watermark.
	if punch_uid and frappe.db.exists("Biometric Punch Log", punch_uid):
		frappe.db.sql(
			"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` = %s FOR UPDATE",
			(punch_uid,),
		)
		punch_doc = frappe.get_doc("Biometric Punch Log", punch_uid)
		already_flagged = False
		if punch_doc.processing_history:
			try:
				entries = json.loads(punch_doc.processing_history)
				if isinstance(entries, list):
					already_flagged = any(
						isinstance(e, dict) and e.get("event") == "LATE_ARRIVAL_AFTER_WATERMARK"
						for e in entries
					)
			except Exception:
				already_flagged = False

		if not already_flagged:
			punch_doc.processing_history = append_processing_history(
				punch_doc.processing_history,
				{
					"event": "LATE_ARRIVAL_AFTER_WATERMARK",
					"actor": actor or "Administrator",
					"device": resolved_dev_name,
					"device_serial_number": sn,
					"punch_time": format_punch_time(norm_punch_dt),
					"device_watermark": format_punch_time(dev_wm),
					"source_channel": source_channel,
					"note": (
						f"Historical punch ({format_punch_time(norm_punch_dt)}) arrived after "
						f"Cloud durable watermark ({format_punch_time(dev_wm)}); review HR Attendance "
						"if Auto Attendance already closed that date."
					),
				},
			)
			if ignore_links_for_reconciled:
				punch_doc.flags.ignore_links = True
			punch_doc.save(ignore_permissions=True)

	return {
		"is_late_arrival": True,
		"device_name": resolved_dev_name,
		"device_watermark": format_punch_time(dev_wm),
		"punch_time": format_punch_time(norm_punch_dt),
	}


def apply_cloud_device_watermarks(
	authenticated_branch_id: str,
	devices_payload: list[dict[str, Any]],
	*,
	delivery_mode: str | None = None,
	reported_at: datetime | str | None = None,
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""Apply authenticated Branch device telemetry & watermarks on Cloud HQ.

	Guarantees:
	- Strictly enforces ``Cloud (HQ)`` role and ``Attendance Sync Config.enabled == 1``.
	- Enforces per-device branch ownership via Phase 1 ``auth.validate_branch_ownership()``
	  so a branch can NEVER update another branch's devices.
	- Mirrors read-only device telemetry (heartbeat, pull watermark, log count/capacity,
	  device time, firmware) while computing Cloud ``last_sync_watermark`` strictly through
	  ``compute_cloud_device_watermark()`` (monotonic, never past unprocessed Inbox rows).
	- NEVER modifies ``Shift Type.last_sync_of_checkin``.
	"""
	started_mono = time.monotonic()
	config = frappe.get_single("Attendance Sync Config")
	if getattr(config, "server_role", "") != SERVER_ROLE_CLOUD:
		frappe.throw(
			_("Cloud watermark application is permitted only when Server Role is '{0}'.").format(SERVER_ROLE_CLOUD),
			frappe.PermissionError,
		)
	if not cint(getattr(config, "enabled", 0)):
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))

	auth_bid = (authenticated_branch_id or "").strip()
	if not auth_bid:
		frappe.throw(_("Authenticated branch_id is required."))
	if not isinstance(devices_payload, list):
		frappe.throw(_("devices payload must be a list."))

	site_now = normalize_punch_time(reference_now or now_datetime())
	short_mode = _DELIVERY_MODE_SHORT_LABEL.get((delivery_mode or "").strip(), (delivery_mode or "").strip())

	updated_count = 0
	unregistered_count = 0
	rejected_count = 0
	results: list[dict[str, Any]] = []

	for item in devices_payload:
		if not isinstance(item, dict):
			rejected_count += 1
			results.append(
				{
					"serial_number": "",
					"status": "INVALID_DEVICE_ITEM",
					"error_code": "INVALID_DEVICE_ITEM",
					"error_message": "Device watermark entry must be a JSON object.",
				}
			)
			continue

		sn = (item.get("serial_number") or "").strip()
		if not sn:
			rejected_count += 1
			results.append(
				{
					"serial_number": "",
					"status": "MISSING_SERIAL_NUMBER",
					"error_code": "MISSING_SERIAL_NUMBER",
					"error_message": "Device serial_number is required.",
				}
			)
			continue

		try:
			device_meta = validate_branch_ownership(auth_bid, device_serial_number=sn)
		except AttendanceAuthError as exc:
			rejected_count += 1
			results.append(
				{
					"serial_number": sn,
					"status": "DEVICE_BRANCH_MISMATCH",
					"error_code": exc.error_code,
					"error_message": redact_sensitive_text(exc.message, max_length=300),
				}
			)
			continue

		if not device_meta:
			unregistered_count += 1
			results.append(
				{
					"serial_number": sn,
					"status": "DEVICE_NOT_REGISTERED",
					"cloud_device_name": None,
					"effective_cloud_watermark": None,
					"cloud_unprocessed_inbox_count": 0,
					"error_code": "DEVICE_NOT_REGISTERED",
					"error_message": f"Biometric Device '{sn}' is not registered on Cloud HQ.",
				}
			)
			continue

		# Lock the Cloud Biometric Device row for safe monotonic watermark update.
		locked_rows = frappe.db.sql(
			"""
			SELECT `name`, `last_sync_watermark`, `last_pulled_punch_time`
			FROM `tabBiometric Device`
			WHERE `name` = %s
			FOR UPDATE
			""",
			(device_meta["name"],),
			as_dict=True,
		)
		locked_dev = locked_rows[0] if locked_rows else None
		if not locked_dev:
			unregistered_count += 1
			continue

		reported_branch_wm = _safe_parse_dt(item.get("confirmed_sync_watermark"))
		branch_unsynced = max(0, cint(item.get("unsynced_punch_count", 0)))
		conn_status_raw = (item.get("connection_status") or "").strip()
		conn_status = conn_status_raw if conn_status_raw in ALLOWED_TELEMETRY_CONNECTION_STATUSES else None

		comp = compute_cloud_device_watermark(
			sn,
			device_name=locked_dev["name"],
			existing_cloud_watermark=locked_dev.get("last_sync_watermark"),
			reported_branch_watermark=reported_branch_wm,
			branch_unsynced_count=branch_unsynced,
			branch_connection_status=conn_status,
		)

		updates: dict[str, Any] = {
			"last_heartbeat_at": site_now,
		}
		if conn_status:
			updates["connection_status"] = conn_status
		if short_mode:
			updates["last_delivery_mode"] = short_mode[:140]
		if item.get("firmware_version"):
			updates["firmware_version"] = str(item["firmware_version"]).strip()[:140]
		if item.get("device_user_count") is not None:
			updates["device_user_count"] = max(0, cint(item.get("device_user_count")))
		if item.get("device_log_count") is not None:
			updates["device_log_count"] = max(0, cint(item.get("device_log_count")))
		if cint(item.get("device_log_capacity", 0)) > 0:
			updates["device_log_capacity"] = cint(item.get("device_log_capacity"))

		last_dev_time = _safe_parse_dt(item.get("last_device_time"))
		if last_dev_time is not None:
			updates["last_device_time"] = last_dev_time

		last_pull_at = _safe_parse_dt(item.get("last_successful_pull_at"))
		if last_pull_at is not None:
			updates["last_successful_pull_at"] = last_pull_at

		# Mirror Branch pull watermark monotonically for Cloud visibility only.
		reported_pull_wm = _safe_parse_dt(item.get("last_pulled_punch_time"))
		existing_pull_wm = _safe_parse_dt(locked_dev.get("last_pulled_punch_time"))
		if reported_pull_wm is not None and (existing_pull_wm is None or reported_pull_wm > existing_pull_wm):
			updates["last_pulled_punch_time"] = reported_pull_wm

		if comp.advanced and comp.effective_watermark is not None:
			updates["last_sync_watermark"] = comp.effective_watermark

		if item.get("last_error") is not None:
			updates["last_error"] = redact_sensitive_text(str(item.get("last_error") or ""), max_length=500)

		frappe.db.set_value("Biometric Device", locked_dev["name"], updates, update_modified=True)
		updated_count += 1

		results.append(
			{
				"serial_number": sn,
				"status": "UPDATED",
				"cloud_device_name": locked_dev["name"],
				"previous_cloud_watermark": (
					format_punch_time(comp.previous_watermark) if comp.previous_watermark else None
				),
				"effective_cloud_watermark": (
					format_punch_time(comp.effective_watermark) if comp.effective_watermark else None
				),
				"watermark_advanced": comp.advanced,
				"watermark_reason": comp.reason,
				"branch_confirmed_watermark": (
					format_punch_time(reported_branch_wm) if reported_branch_wm else None
				),
				"branch_unsynced_count": branch_unsynced,
				"cloud_unprocessed_inbox_count": comp.unprocessed_inbox_count,
			}
		)

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	run_status = "Success" if rejected_count == 0 else ("Partial" if updated_count > 0 else "Failed")
	run_log_doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": RUN_TYPE_WATERMARK_SYNC,
			"server_role": SERVER_ROLE_CLOUD,
			"branch_id": auth_bid,
			"status": run_status,
			"started_at": site_now,
			"duration_ms": max(0, duration_ms),
			"records_fetched": len(devices_payload),
			"records_synced": updated_count,
			"records_failed": rejected_count,
			"message": redact_sensitive_text(
				f"updated={updated_count}; unregistered={unregistered_count}; rejected={rejected_count}",
				max_length=2000,
			),
		}
	)
	run_log_doc.insert(ignore_permissions=True)

	return {
		"status": "OK",
		"branch_id": auth_bid,
		"updated": updated_count,
		"unregistered": unregistered_count,
		"rejected": rejected_count,
		"run_log": run_log_doc.name,
		"results": results,
	}


def _query_branch_unsynced_bounds(device_serial_number: str) -> tuple[int, datetime | None, datetime | None]:
	"""Return ``(distinct_unsynced_count, oldest_unsynced_ts, max_synced_ts_before_oldest)`` on Local Branch."""
	sn = (device_serial_number or "").strip()
	if not sn:
		return 0, None, None

	punch_ph = ", ".join(["%s"] * len(UNSYNCED_BRANCH_PUNCH_STATUSES))
	outbox_ph = ", ".join(["%s"] * len(UNSYNCED_OUTBOX_STATUSES))

	# Exact distinct unsynced union across Biometric Punch Log and Attendance Sync Outbox
	# so a punch queued in both tables is never double-counted.
	unsynced_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt, MIN(`punch_time`) AS oldest_ts
		FROM (
			SELECT `name` AS uid, `punch_time`
			FROM `tabBiometric Punch Log`
			WHERE `device_serial_number` = %s
			  AND `status` IN ({punch_ph})
			UNION
			SELECT `name` AS uid, `punch_time`
			FROM `tabAttendance Sync Outbox`
			WHERE `device_serial_number` = %s
			  AND `status` IN ({outbox_ph})
		) AS combined_unsynced
		""",
		(sn, *UNSYNCED_BRANCH_PUNCH_STATUSES, sn, *UNSYNCED_OUTBOX_STATUSES),
		as_dict=True,
	)
	unsynced_count = cint(unsynced_row[0]["cnt"]) if unsynced_row else 0
	oldest_unsynced = _safe_parse_dt(unsynced_row[0]["oldest_ts"]) if unsynced_row else None

	if unsynced_count > 0 and oldest_unsynced is not None:
		synced_row = frappe.db.sql(
			"""
			SELECT MAX(`punch_time`) AS max_ts
			FROM `tabBiometric Punch Log`
			WHERE `device_serial_number` = %s
			  AND `status` = %s
			  AND `punch_time` < %s
			""",
			(sn, PUNCH_STATUS_SYNCED, oldest_unsynced),
			as_dict=True,
		)
	else:
		synced_row = frappe.db.sql(
			"""
			SELECT MAX(`punch_time`) AS max_ts
			FROM `tabBiometric Punch Log`
			WHERE `device_serial_number` = %s
			  AND `status` = %s
			""",
			(sn, PUNCH_STATUS_SYNCED),
			as_dict=True,
		)
	max_synced = _safe_parse_dt(synced_row[0]["max_ts"]) if synced_row else None
	return unsynced_count, oldest_unsynced, max_synced


def compute_branch_device_watermark(
	device_row: dict[str, Any],
	*,
	pull_safety_overlap_minutes: int = 10,
	persist_local_watermark: bool = True,
) -> BranchWatermarkSnapshot:
	"""Compute a Local Branch device's monotonic Delivery Confirmation Watermark (``W_branch``).

	Distinguishes ``last_pulled_punch_time`` (hardware pull watermark) from
	``last_sync_watermark`` (delivery confirmation watermark) and guarantees:
	- Never advances past any unsynced local Punch Log or Outbox row.
	- Never moves backwards when late-arriving historical USB punches are staged.
	- Applies ``min(last_successful_pull_at, last_device_time) - overlap`` when
	  all local punches are confirmed synced to guard against device clock lag.
	"""
	dev_name = (device_row.get("name") or "").strip()
	sn = (device_row.get("serial_number") or "").strip()
	prev_wm = _safe_parse_dt(device_row.get("last_sync_watermark"))
	pull_wm = _safe_parse_dt(device_row.get("last_pulled_punch_time"))
	last_pull_at = _safe_parse_dt(device_row.get("last_successful_pull_at"))
	last_dev_time = _safe_parse_dt(device_row.get("last_device_time"))
	last_hb = _safe_parse_dt(device_row.get("last_heartbeat_at"))
	conn_status = (device_row.get("connection_status") or "Never Connected").strip()

	unsynced_count, oldest_unsynced, max_synced = _query_branch_unsynced_bounds(sn)
	overlap = max(0, cint(pull_safety_overlap_minutes))

	candidate: datetime | None = None
	if unsynced_count > 0:
		# Cap strictly below the oldest unsynced punch (only advancing over earlier synced punches).
		candidate = max_synced
	else:
		# Zero unsynced local punches: safe to confirm up to last Online pull minus overlap (and/or max_synced).
		pull_based: datetime | None = None
		if last_pull_at is not None and conn_status == "Online":
			clock_bound = min(last_pull_at, last_dev_time) if last_dev_time is not None else last_pull_at
			pull_based = clock_bound - timedelta(minutes=overlap)

		if pull_based is not None and max_synced is not None:
			candidate = max(pull_based, max_synced)
		else:
			candidate = pull_based or max_synced

	# Monotonic guard: NEVER move backwards.
	if prev_wm is not None and candidate is not None:
		effective = max(prev_wm, candidate)
	elif prev_wm is not None:
		effective = prev_wm
	else:
		effective = candidate

	advanced = bool(effective is not None and (prev_wm is None or effective > prev_wm))
	if persist_local_watermark and advanced and dev_name and effective is not None:
		frappe.db.set_value(
			"Biometric Device",
			dev_name,
			"last_sync_watermark",
			effective,
			update_modified=True,
		)

	return BranchWatermarkSnapshot(
		device_name=dev_name,
		serial_number=sn,
		previous_watermark=prev_wm,
		confirmed_sync_watermark=effective,
		advanced=advanced,
		unsynced_punch_count=unsynced_count,
		oldest_unsynced_punch_time=oldest_unsynced,
		device_pull_watermark=pull_wm,
		connection_status=conn_status,
		firmware_version=(device_row.get("firmware_version") or "").strip(),
		device_user_count=max(0, cint(device_row.get("device_user_count", 0))),
		device_log_count=max(0, cint(device_row.get("device_log_count", 0))),
		device_log_capacity=max(0, cint(device_row.get("device_log_capacity", 0))),
		last_device_time=last_dev_time,
		last_heartbeat_at=last_hb,
		last_successful_pull_at=last_pull_at,
		last_error=redact_sensitive_text(device_row.get("last_error") or "", max_length=500),
	)


def collect_branch_watermark_snapshots(
	*,
	persist_local_watermark: bool = True,
) -> tuple[str, str, list[BranchWatermarkSnapshot]]:
	"""Collect monotonic Local Branch watermark snapshots for all enabled branch devices."""
	config = frappe.get_single("Attendance Sync Config")
	if getattr(config, "server_role", "") != SERVER_ROLE_BRANCH:
		frappe.throw(
			_("Branch watermark collection is permitted only when Server Role is '{0}'.").format(SERVER_ROLE_BRANCH),
			frappe.PermissionError,
		)

	branch_id = (getattr(config, "branch_id", "") or "").strip()
	delivery_mode = (getattr(config, "delivery_mode", "") or DELIVERY_MODE_OUTBOX).strip()
	overlap = max(0, cint(getattr(config, "pull_safety_overlap_minutes", 10)))

	filters: dict[str, Any] = {"enabled": 1}
	if branch_id:
		filters["branch_id"] = branch_id

	devices = frappe.get_all(
		"Biometric Device",
		filters=filters,
		fields=[
			"name",
			"serial_number",
			"connection_status",
			"firmware_version",
			"device_user_count",
			"device_log_count",
			"device_log_capacity",
			"last_device_time",
			"last_heartbeat_at",
			"last_successful_pull_at",
			"last_pulled_punch_time",
			"last_sync_watermark",
			"last_error",
		],
		order_by="name asc",
	)

	snapshots = [
		compute_branch_device_watermark(
			dev,
			pull_safety_overlap_minutes=overlap,
			persist_local_watermark=persist_local_watermark,
		)
		for dev in devices
	]
	return branch_id, delivery_mode, snapshots


def report_branch_watermarks_to_cloud(
	*,
	force: bool = False,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	http_sender: Callable[..., Any] | None = None,
) -> dict[str, Any]:
	"""Send throttled, signed Local Branch device watermark & telemetry reports to Cloud HQ."""
	started_mono = time.monotonic()
	config_doc = frappe.get_single("Attendance Sync Config")
	if not cint(getattr(config_doc, "enabled", 0)):
		return {"status": "Skipped", "reason": "SYNC_DISABLED", "devices_reported": 0}
	if getattr(config_doc, "server_role", "") != SERVER_ROLE_BRANCH:
		return {"status": "Skipped", "reason": "NOT_LOCAL_BRANCH", "devices_reported": 0}

	site_now = normalize_punch_time(reference_now or now_datetime())
	branch_id = (getattr(config_doc, "branch_id", "") or "").strip()
	interval_minutes = max(1, min(60, cint(getattr(config_doc, "watermark_interval_minutes", 5) or 5)))

	throttle_key = _watermark_throttle_key(branch_id or "default")
	if not force:
		last_raw = frappe.cache.get(throttle_key)
		if last_raw:
			last_text = last_raw.decode("utf-8") if isinstance(last_raw, bytes) else str(last_raw)
			last_dt = _safe_parse_dt(last_text)
			if last_dt is not None and (site_now - last_dt) < timedelta(minutes=interval_minutes):
				return {"status": "Skipped", "reason": "WATERMARK_INTERVAL_NOT_DUE", "devices_reported": 0}

	branch_id, delivery_mode, snapshots = collect_branch_watermark_snapshots(persist_local_watermark=True)
	if not snapshots:
		return {"status": "Skipped", "reason": "NO_ENABLED_DEVICES", "devices_reported": 0}

	cfg = transport_config or load_transport_config(require_enabled=True)
	payload = {
		"branch_id": cfg.branch_id,
		"delivery_mode": delivery_mode,
		"reported_at": format_punch_time(site_now),
		"devices": [snap.to_wire_dict() for snap in snapshots],
	}

	resp = post_signed_json(
		cfg,
		ENDPOINT_SYNC_WATERMARK,
		payload,
		session=session,
		clock_fn=clock_fn,
		nonce_fn=nonce_fn,
		http_sender=http_sender,
	)

	duration_ms = int((time.monotonic() - started_mono) * 1000)
	if resp.ok:
		frappe.cache.set(throttle_key, format_punch_time(site_now), ex=max(60, interval_minutes * 60))
		run_status = "Success"
		msg = f"Reported {len(snapshots)} device watermark(s) to Cloud HQ."
	else:
		run_status = "Failed"
		msg = f"{resp.error_code or resp.failure_class}: {resp.error_message or 'Cloud watermark report failed.'}"

	run_log_doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": RUN_TYPE_WATERMARK_SYNC,
			"server_role": SERVER_ROLE_BRANCH,
			"branch_id": cfg.branch_id,
			"status": run_status,
			"started_at": site_now,
			"duration_ms": max(0, duration_ms),
			"records_fetched": len(snapshots),
			"records_synced": len(snapshots) if resp.ok else 0,
			"records_failed": 0 if resp.ok else len(snapshots),
			"message": redact_sensitive_text(msg, max_length=2000),
		}
	)
	run_log_doc.insert(ignore_permissions=True)

	return {
		"status": run_status,
		"ok": resp.ok,
		"http_status": resp.http_status,
		"devices_reported": len(snapshots),
		"cloud_response": resp.data if resp.ok else None,
		"error_code": resp.error_code,
		"error_message": resp.error_message,
		"run_log": run_log_doc.name,
	}
