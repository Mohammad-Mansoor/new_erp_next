# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Hardware-independent LAN biometric pull orchestration and offline staging engine.

Target device: ZKTeco K70 (wire-level protocol compatibility via ``pyzk==0.9``
remains UNVERIFIED until Step 2.3 read-only physical hardware validation).

Step 2.2A invariants:
- Local Branch staging ONLY: writes ``Biometric Punch Log`` rows with
  ``status = "Pending"`` and ``source_channel = "LAN Pull"``. NEVER creates
  ``Employee Checkin`` records or triggers HRMS Auto Attendance.
- Strictly read-only device access: never invokes ``disable_device()``,
  ``clear_attendance()``, ``clear_data()``, or ``set_time()``.
- Automatic device clock synchronization is NOT implemented or enabled.
- Scheduled polling / cron registration is NOT implemented in Step 2.2A.
"""

from __future__ import annotations

import inspect
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, getdate, now_datetime

from jahan_kodak.biometric.constants import (
	PUNCH_STATUS_PENDING,
	SERVER_ROLE_BRANCH,
	append_processing_history,
	canonical_json_bytes,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
)
from jahan_kodak.biometric.device_adapter import (
	DEFAULT_DEVICE_TIMEZONE,
	BiometricDeviceAdapter,
	DeviceAdapterError,
	DeviceAddressSecurityError,
	DeviceConnectionConfig,
	DeviceIdentity,
	DeviceSerialMismatchError,
	PyZKDeviceAdapter,
	RawPunchRecord,
	build_connection_config,
	compute_clock_drift_seconds,
	device_time_to_site_naive,
	get_site_timezone_name,
	localize_device_wall_time,
	redact_device_text,
)
from jahan_kodak.biometric.locks import make_site_lock_key, site_redis_lock

# Uses the existing Phase 1 Select option on Attendance Sync Run Log without
# modifying closed Phase 1 DocType metadata.
RUN_TYPE_LAN_PULL = "K40 LAN Pull"
SOURCE_CHANNEL_LAN_PULL = "LAN Pull"

DEDUP_CHUNK_SIZE = 500
MIN_VALID_PUNCH_DATETIME = datetime(2020, 1, 1, 0, 0, 0)
MAX_FUTURE_RECORD_DRIFT = timedelta(hours=24)
MAX_FUTURE_WATERMARK_TOLERANCE = timedelta(minutes=10)
DEFAULT_PULL_LOCK_TIMEOUT = 120
IDLE_FAST_PATH_MAX_SKIP_MINUTES = 10
FULL_PULL_MARKER_TTL_SECONDS = 900
IMMEDIATE_DELIVERY_JOB_TIMEOUT_SECONDS = 180


@dataclass
class DevicePullResult:
	"""Structured outcome of a single biometric device LAN pull."""

	device: str
	branch_id: str
	status: str
	outcome_code: str
	records_fetched: int = 0
	records_considered: int = 0
	records_skipped_before_cutoff: int = 0
	records_new: int = 0
	records_duplicate: int = 0
	records_failed: int = 0
	watermark_before: str | None = None
	watermark_after: str | None = None
	clock_drift_seconds: int | None = None
	device_log_count: int | None = None
	device_log_capacity: int | None = None
	flash_warning: bool = False
	duration_ms: int = 0
	run_log: str | None = None
	error_message: str | None = None
	warnings: list[str] = field(default_factory=list)

	def to_dict(self) -> dict[str, Any]:
		return {
			"device": self.device,
			"branch_id": self.branch_id,
			"status": self.status,
			"outcome_code": self.outcome_code,
			"records_fetched": self.records_fetched,
			"records_considered": self.records_considered,
			"records_skipped_before_cutoff": self.records_skipped_before_cutoff,
			"records_new": self.records_new,
			"records_duplicate": self.records_duplicate,
			"records_failed": self.records_failed,
			"watermark_before": self.watermark_before,
			"watermark_after": self.watermark_after,
			"clock_drift_seconds": self.clock_drift_seconds,
			"device_log_count": self.device_log_count,
			"device_log_capacity": self.device_log_capacity,
			"flash_warning": self.flash_warning,
			"duration_ms": self.duration_ms,
			"run_log": self.run_log,
			"error_message": self.error_message,
			"warnings": list(self.warnings),
		}


@dataclass(frozen=True)
class _PreparedPunch:
	punch_uid: str
	device_user_id: str
	punch_time_site: datetime
	device_wall_time_iso: str
	punch_state_code: int
	verify_type_code: int
	raw_payload_json: str
	eligible_for_watermark: bool


def _assert_system_manager() -> None:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required for biometric device operations."), frappe.PermissionError)
	if user == "Administrator":
		return
	roles = set(frappe.get_roles(user))
	if "System Manager" not in roles:
		frappe.throw(
			_("Only System Manager may execute biometric LAN device operations."),
			frappe.PermissionError,
		)


def _build_device_adapter(conn_config: DeviceConnectionConfig) -> BiometricDeviceAdapter:
	"""Default adapter factory (overridable via injection or test monkeypatching)."""
	return PyZKDeviceAdapter(conn_config)


def _is_duplicate_entry_error(exc: BaseException) -> bool:
	if isinstance(exc, frappe.DuplicateEntryError):
		return True
	args = getattr(exc, "args", ())
	if args and args[0] == 1062:
		return True
	return "Duplicate entry" in str(exc)


def _load_branch_config(*, require_enabled: bool) -> Any:
	config = frappe.get_single("Attendance Sync Config")
	if getattr(config, "server_role", "") != SERVER_ROLE_BRANCH:
		frappe.throw(
			_("LAN biometric device operations are permitted only when Server Role is '{0}' (current: '{1}').").format(
				SERVER_ROLE_BRANCH,
				getattr(config, "server_role", ""),
			),
			frappe.PermissionError,
		)
	if require_enabled and not cint(getattr(config, "enabled", 0)):
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	return config


def _load_device_doc(device_name: str, *, require_enabled: bool = True) -> Any:
	clean_name = (device_name or "").strip()
	if not clean_name:
		frappe.throw(_("Biometric Device name is required."))
	device = frappe.get_doc("Biometric Device", clean_name)
	if require_enabled and not cint(device.enabled):
		frappe.throw(_("Biometric Device '{0}' is disabled.").format(device.name))
	return device


def _validate_device_branch_alignment(device: Any, config: Any) -> None:
	config_branch_id = (getattr(config, "branch_id", "") or "").strip()
	device_branch_id = (getattr(device, "branch_id", "") or "").strip()
	if config_branch_id and device_branch_id != config_branch_id:
		frappe.throw(
			_("Biometric Device '{0}' belongs to Branch ID '{1}', which does not match this server's Branch ID '{2}'.").format(
				device.name,
				device_branch_id,
				config_branch_id,
			),
			frappe.PermissionError,
		)


def _verify_device_identity(device: Any, identity: DeviceIdentity) -> str:
	expected_sn = (getattr(device, "serial_number", "") or "").strip()
	reported_sn = (getattr(identity, "serial_number", "") or "").strip()

	if not expected_sn:
		raise DeviceSerialMismatchError(
			f"Configured Biometric Device '{device.name}' has no expected Serial Number.",
			outcome_code="EXPECTED_SERIAL_MISSING",
		)
	if not reported_sn:
		raise DeviceSerialMismatchError(
			f"Device '{device.name}' returned an empty or missing serial number; aborting operation.",
			outcome_code="SERIAL_NUMBER_MISSING",
		)
	if reported_sn != expected_sn:
		raise DeviceSerialMismatchError(
			f"Serial number mismatch for '{device.name}': expected '{expected_sn}', device reported '{reported_sn}'; aborting operation.",
			outcome_code="SERIAL_NUMBER_MISMATCH",
		)
	return reported_sn


def _compute_incremental_cutoff(device: Any, config: Any) -> datetime | None:
	overlap_minutes = max(0, cint(getattr(config, "pull_safety_overlap_minutes", 10)))
	last_pulled_raw = getattr(device, "last_pulled_punch_time", None)
	initial_date_raw = getattr(device, "initial_sync_from_date", None)

	overlap_cutoff: datetime | None = None
	if last_pulled_raw:
		overlap_cutoff = normalize_punch_time(last_pulled_raw) - timedelta(minutes=overlap_minutes)

	initial_cutoff: datetime | None = None
	if initial_date_raw:
		initial_cutoff = datetime.combine(getdate(initial_date_raw), dt_time.min)

	if overlap_cutoff and initial_cutoff:
		return max(overlap_cutoff, initial_cutoff)
	return overlap_cutoff or initial_cutoff


def _find_existing_punch_uids(candidate_uids: list[str]) -> set[str]:
	existing: set[str] = set()
	if not candidate_uids:
		return existing

	for start in range(0, len(candidate_uids), DEDUP_CHUNK_SIZE):
		chunk = candidate_uids[start : start + DEDUP_CHUNK_SIZE]
		placeholders = ", ".join(["%s"] * len(chunk))
		rows = frappe.db.sql(
			f"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` IN ({placeholders})",
			tuple(chunk),
		)
		existing.update(row[0] for row in rows)
	return existing


def _stage_single_punch(device: Any, prepared: _PreparedPunch) -> str:
	"""Insert one local pending ``Biometric Punch Log`` guarded by a MariaDB savepoint.

	Returns ``"NEW"`` if inserted, ``"DUPLICATE"`` on concurrent PK collision (1062).
	"""
	sp_name = f"bio_stage_{secrets.token_hex(6)}"
	frappe.db.sql(f"SAVEPOINT `{sp_name}`")
	try:
		history_json = append_processing_history(
			None,
			{
				"event": "STAGED_FROM_LAN_PULL",
				"actor": frappe.session.user or "Administrator",
				"device": device.name,
				"status": PUNCH_STATUS_PENDING,
				"outcome_code": "STAGED_PENDING",
			},
		)
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": prepared.punch_uid,
				"device": device.name,
				"device_serial_number": (device.serial_number or "").strip(),
				"branch": device.branch,
				"branch_id": (device.branch_id or "").strip(),
				"device_user_id": prepared.device_user_id,
				"punch_time": prepared.punch_time_site,
				"punch_state_code": prepared.punch_state_code,
				"verify_type_code": prepared.verify_type_code,
				"source_channel": SOURCE_CHANNEL_LAN_PULL,
				"status": PUNCH_STATUS_PENDING,
				"last_outcome_code": "STAGED_PENDING",
				"raw_payload": prepared.raw_payload_json,
				"processing_history": history_json,
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		return "NEW"
	except Exception as exc:
		frappe.db.sql(f"ROLLBACK TO SAVEPOINT `{sp_name}`")
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		if _is_duplicate_entry_error(exc):
			return "DUPLICATE"
		raise


def _record_run_log(
	*,
	server_role: str,
	branch_id: str,
	device_name: str,
	status: str,
	started_at: datetime,
	duration_ms: int,
	records_fetched: int = 0,
	records_new: int = 0,
	records_failed: int = 0,
	message: str = "",
) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": RUN_TYPE_LAN_PULL,
			"server_role": server_role,
			"branch_id": branch_id,
			"device": device_name,
			"status": status,
			"started_at": started_at,
			"duration_ms": max(0, cint(duration_ms)),
			"records_fetched": max(0, cint(records_fetched)),
			"records_new": max(0, cint(records_new)),
			"records_synced": 0,
			"records_failed": max(0, cint(records_failed)),
			"message": redact_device_text(message, max_length=2000),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def _prepare_candidate_punches(
	*,
	raw_records: list[RawPunchRecord],
	expected_sn: str,
	adapter_name: str,
	device_timezone: str,
	site_timezone: str,
	site_now: datetime,
	cutoff_dt: datetime | None,
) -> tuple[list[_PreparedPunch], int, int, int, list[str]]:
	"""Validate timestamps, apply incremental cutoff, and deduplicate within the batch."""
	prepared: list[_PreparedPunch] = []
	seen_in_batch: set[str] = set()
	skipped_before_cutoff = 0
	in_batch_duplicates = 0
	invalid_count = 0
	warnings: list[str] = []

	max_valid_record_dt = site_now + MAX_FUTURE_RECORD_DRIFT
	max_watermark_dt = site_now + MAX_FUTURE_WATERMARK_TOLERANCE

	for idx, rec in enumerate(raw_records):
		clean_pin = str(rec.device_user_id if rec.device_user_id is not None else "").strip()
		if not clean_pin:
			invalid_count += 1
			if len(warnings) < 10:
				warnings.append(f"Row #{idx}: empty device_user_id; skipped.")
			continue

		if rec.punch_time is None:
			invalid_count += 1
			if len(warnings) < 10:
				warnings.append(f"Row #{idx} (PIN {clean_pin}): missing punch timestamp; skipped.")
			continue

		try:
			device_wall_aware = localize_device_wall_time(rec.punch_time, device_timezone=device_timezone)
			punch_time_site = device_time_to_site_naive(
				device_wall_aware,
				device_timezone=device_timezone,
				site_timezone=site_timezone,
			)
		except Exception:
			invalid_count += 1
			if len(warnings) < 10:
				warnings.append(f"Row #{idx} (PIN {clean_pin}): unparseable timestamp; skipped.")
			continue

		if punch_time_site < MIN_VALID_PUNCH_DATETIME:
			invalid_count += 1
			if len(warnings) < 10:
				warnings.append(
					f"Row #{idx} (PIN {clean_pin}): timestamp {format_punch_time(punch_time_site)} "
					f"predates {MIN_VALID_PUNCH_DATETIME.year}; quarantined."
				)
			continue

		if punch_time_site > max_valid_record_dt:
			invalid_count += 1
			if len(warnings) < 10:
				warnings.append(
					f"Row #{idx} (PIN {clean_pin}): future timestamp {format_punch_time(punch_time_site)} "
					"exceeds +24h tolerance; quarantined."
				)
			continue

		if cutoff_dt is not None and punch_time_site < cutoff_dt:
			skipped_before_cutoff += 1
			continue

		eligible_for_watermark = punch_time_site <= max_watermark_dt
		if not eligible_for_watermark and len(warnings) < 10:
			warnings.append(
				f"Row #{idx} (PIN {clean_pin}): timestamp {format_punch_time(punch_time_site)} is ahead of "
				"server clock (>10m); staged safely without advancing watermark."
			)

		punch_uid = compute_punch_uid(expected_sn, clean_pin, punch_time_site)
		if punch_uid in seen_in_batch:
			in_batch_duplicates += 1
			continue
		seen_in_batch.add(punch_uid)

		raw_payload_dict = {
			"adapter": adapter_name,
			"device_serial_number": expected_sn,
			"device_user_id": clean_pin,
			"device_wall_time": device_wall_aware.isoformat(),
			"device_timezone": device_timezone,
			"site_punch_time": format_punch_time(punch_time_site),
			"site_timezone": site_timezone,
			"punch_state_code": cint(rec.punch_state_code),
			"verify_type_code": cint(rec.verify_type_code),
			"device_record_uid": rec.device_record_uid,
			"raw_metadata": rec.raw_metadata or {},
		}
		raw_payload_json = canonical_json_bytes(raw_payload_dict).decode("utf-8")

		prepared.append(
			_PreparedPunch(
				punch_uid=punch_uid,
				device_user_id=clean_pin,
				punch_time_site=punch_time_site,
				device_wall_time_iso=device_wall_aware.isoformat(),
				punch_state_code=cint(rec.punch_state_code),
				verify_type_code=cint(rec.verify_type_code),
				raw_payload_json=raw_payload_json,
				eligible_for_watermark=eligible_for_watermark,
			)
		)

	return prepared, skipped_before_cutoff, in_batch_duplicates, invalid_count, warnings


def _full_pull_marker_key(device_name: str) -> str:
	return make_site_lock_key(f"last_full_pull_at::{device_name}")


def _read_last_full_pull_at(device_name: str) -> datetime | None:
	raw = frappe.cache.get(_full_pull_marker_key(device_name))
	if not raw:
		return None
	text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
	try:
		return normalize_punch_time(text)
	except Exception:
		return None


def _record_last_full_pull_at(device_name: str, ts: datetime) -> None:
	frappe.cache.set(_full_pull_marker_key(device_name), format_punch_time(ts), ex=FULL_PULL_MARKER_TTL_SECONDS)


def clear_device_full_pull_marker(device_name: str) -> None:
	"""Clear the site-scoped full-buffer verification marker for ``device_name``."""
	frappe.cache.delete(_full_pull_marker_key(device_name))


def _callable_accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
	try:
		sig = inspect.signature(fn)
	except (TypeError, ValueError):
		return False
	for param in sig.parameters.values():
		if param.kind == inspect.Parameter.VAR_KEYWORD:
			return True
		if param.name == kwarg_name and param.kind in (
			inspect.Parameter.POSITIONAL_OR_KEYWORD,
			inspect.Parameter.KEYWORD_ONLY,
		):
			return True
	return False


def _call_get_identity(active_adapter: BiometricDeviceAdapter, *, include_metadata: bool) -> DeviceIdentity:
	if _callable_accepts_kwarg(active_adapter.get_identity, "include_metadata"):
		return active_adapter.get_identity(include_metadata=include_metadata)
	return active_adapter.get_identity()


def _call_get_attendance_records(
	active_adapter: BiometricDeviceAdapter,
	*,
	expected_records: int | None,
) -> list[RawPunchRecord]:
	if expected_records is not None and _callable_accepts_kwarg(
		active_adapter.get_attendance_records, "expected_records"
	):
		return active_adapter.get_attendance_records(expected_records=expected_records)
	return active_adapter.get_attendance_records()


def enqueue_immediate_branch_delivery() -> bool:
	"""Trigger an immediate deduplicated Local-to-Cloud delivery job after commit.

	Non-fatal: a Redis enqueue failure is logged and never fails an already-staged pull,
	because the 1-minute ``scheduled_branch_sync_tick`` cron remains active as a safety net.
	"""
	try:
		frappe.enqueue(
			"jahan_kodak.biometric.sync_scheduler.run_scheduled_branch_delivery",
			queue="short",
			timeout=IMMEDIATE_DELIVERY_JOB_TIMEOUT_SECONDS,
			job_id=make_site_lock_key("branch_delivery_immediate"),
			deduplicate=True,
			enqueue_after_commit=True,
		)
		return True
	except Exception as exc:
		frappe.log_error(
			title="Biometric Immediate Cloud Delivery Enqueue Error",
			message=redact_device_text(str(exc) or exc.__class__.__name__),
		)
		return False


def pull_device_punches(
	device_name: str,
	*,
	adapter: BiometricDeviceAdapter | None = None,
	adapter_factory: Callable[[DeviceConnectionConfig], BiometricDeviceAdapter] | None = None,
	reference_now: datetime | None = None,
	require_sync_enabled: bool = True,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
	site_timezone: str | None = None,
	lock_timeout: int = DEFAULT_PULL_LOCK_TIMEOUT,
	blocking_lock: bool = False,
	allow_idle_fast_path: bool = False,
) -> DevicePullResult:
	"""Pull attendance logs from a single LAN device and stage them locally as ``Pending``.

	Guarantees:
	- Validates RFC1918 IPv4 before any connection attempt.
	- Enforces site-scoped per-device Redis lock to prevent concurrent polls.
	- Aborts immediately on empty or mismatched serial number with zero rows staged.
	- Never creates ``Employee Checkin`` or runs HRMS Auto Attendance.
	- Never mutates device clock, device users, or device flash memory.
	- Never advances ``last_pulled_punch_time`` on connection failures, invalid
	  timestamps, or partial DB insert failures.
	- When ``allow_idle_fast_path=True`` (background scheduler ticks only), skips
	  downloading an unchanged attendance log buffer if ``device_log_count`` is
	  identical to the last clean full pull, flash capacity is not full, and the
	  10-minute periodic safety sweep has not elapsed. Manual pulls always set
	  ``allow_idle_fast_path=False`` and force a full buffer download.
	"""
	config = _load_branch_config(require_enabled=require_sync_enabled)
	device = _load_device_doc(device_name, require_enabled=True)
	_validate_device_branch_alignment(device, config)

	started_mono = time.monotonic()
	site_now = normalize_punch_time(reference_now or now_datetime())
	resolved_site_tz = site_timezone or get_site_timezone_name()
	branch_id = (device.branch_id or "").strip()
	old_watermark = (
		normalize_punch_time(device.last_pulled_punch_time) if getattr(device, "last_pulled_punch_time", None) else None
	)
	old_watermark_str = format_punch_time(old_watermark) if old_watermark else None
	need_full_identity = not bool((getattr(device, "firmware_version", "") or "").strip())
	previous_log_count = cint(getattr(device, "device_log_count", 0))
	has_prior_clean_pull = bool(old_watermark is not None and getattr(device, "last_successful_pull_at", None))

	with site_redis_lock(
		f"device_pull::{device.name}",
		timeout=max(10, cint(lock_timeout)),
		blocking=blocking_lock,
	) as acquired:
		if not acquired:
			return DevicePullResult(
				device=device.name,
				branch_id=branch_id,
				status="Skipped",
				outcome_code="LOCK_CONTENDED",
				watermark_before=old_watermark_str,
				watermark_after=old_watermark_str,
				duration_ms=int((time.monotonic() - started_mono) * 1000),
			)

		# Step 1: Validate RFC1918 IPv4 and connection bounds BEFORE connecting.
		try:
			conn_config = build_connection_config(device, device_timezone=device_timezone)
		except DeviceAddressSecurityError as exc:
			duration_ms = int((time.monotonic() - started_mono) * 1000)
			err_msg = redact_device_text(str(exc))
			frappe.db.set_value(
				"Biometric Device",
				device.name,
				{
					"connection_status": "Offline",
					"last_error": err_msg,
				},
				update_modified=True,
			)
			run_log = _record_run_log(
				server_role=config.server_role,
				branch_id=branch_id,
				device_name=device.name,
				status="Failed",
				started_at=site_now,
				duration_ms=duration_ms,
				message=f"{exc.outcome_code}: {err_msg}",
			)
			return DevicePullResult(
				device=device.name,
				branch_id=branch_id,
				status="Failed",
				outcome_code=exc.outcome_code,
				watermark_before=old_watermark_str,
				watermark_after=old_watermark_str,
				duration_ms=duration_ms,
				run_log=run_log,
				error_message=err_msg,
			)

		active_adapter = adapter
		if active_adapter is None:
			factory = adapter_factory or _build_device_adapter
			active_adapter = factory(conn_config)

		# Step 2: Strictly read-only hardware session (guaranteed disconnect via context manager).
		idle_fast_path = False
		try:
			with active_adapter:
				identity = _call_get_identity(active_adapter, include_metadata=need_full_identity)
				expected_sn = _verify_device_identity(device, identity)
				capacity = active_adapter.get_capacity()
				device_wall_time = active_adapter.get_device_time()

				effective_capacity = (
					capacity.records_cap
					if capacity.records_cap > 0
					else cint(getattr(device, "device_log_capacity", 0) or 0)
				)
				if (
					allow_idle_fast_path
					and has_prior_clean_pull
					and capacity.records == previous_log_count
					and (effective_capacity <= 0 or capacity.records < effective_capacity)
				):
					last_full_pull_at = _read_last_full_pull_at(device.name)
					if last_full_pull_at is not None and timedelta(0) <= (
						site_now - last_full_pull_at
					) < timedelta(minutes=IDLE_FAST_PATH_MAX_SKIP_MINUTES):
						idle_fast_path = True

				if idle_fast_path:
					raw_records = []
				else:
					raw_records = _call_get_attendance_records(
						active_adapter,
						expected_records=capacity.records,
					)
		except DeviceAdapterError as exc:
			duration_ms = int((time.monotonic() - started_mono) * 1000)
			err_msg = redact_device_text(str(exc))
			frappe.db.set_value(
				"Biometric Device",
				device.name,
				{
					"connection_status": "Offline",
					"last_error": err_msg,
				},
				update_modified=True,
			)
			run_log = _record_run_log(
				server_role=config.server_role,
				branch_id=branch_id,
				device_name=device.name,
				status="Failed",
				started_at=site_now,
				duration_ms=duration_ms,
				message=f"{exc.outcome_code}: {err_msg}",
			)
			return DevicePullResult(
				device=device.name,
				branch_id=branch_id,
				status="Failed",
				outcome_code=exc.outcome_code,
				watermark_before=old_watermark_str,
				watermark_after=old_watermark_str,
				duration_ms=duration_ms,
				run_log=run_log,
				error_message=err_msg,
			)

		# Step 3: Read-only clock drift observation (NO set_time mutation).
		warnings: list[str] = []
		device_time_site = device_time_to_site_naive(
			device_wall_time,
			device_timezone=device_timezone,
			site_timezone=resolved_site_tz,
		)
		clock_drift_seconds = compute_clock_drift_seconds(
			device_wall_time,
			reference_now=site_now,
			device_timezone=device_timezone,
			site_timezone=resolved_site_tz,
		)
		max_skew = max(10, cint(getattr(config, "max_clock_skew_seconds", 60)))
		if abs(clock_drift_seconds) > max_skew:
			warnings.append(
				f"CLOCK_DRIFT_DETECTED: device clock differs by {clock_drift_seconds:+d}s "
				f"(threshold +/-{max_skew}s; automatic clock sync disabled pending K70 verification)."
			)

		configured_warn_threshold = max(1, cint(getattr(config, "flash_capacity_warn_threshold", 64000)))
		if effective_capacity > 0:
			pct_80_threshold = max(1, int(effective_capacity * 0.80))
			flash_warn_threshold = min(configured_warn_threshold, pct_80_threshold)
		else:
			flash_warn_threshold = configured_warn_threshold
		flash_warning = capacity.records >= flash_warn_threshold
		if flash_warning:
			warnings.append(
				f"FLASH_CAPACITY_WARNING: device stores {capacity.records} logs "
				f"(warning threshold {flash_warn_threshold}, capacity {effective_capacity or 'unknown'}; "
				"automatic memory clearing is permanently disabled)."
			)

		if idle_fast_path:
			summary_parts = [
				"idle_fast_path=1",
				f"device_log_count={capacity.records}",
				f"drift={clock_drift_seconds:+d}s",
			]
			if warnings:
				summary_parts.append("warnings=" + " | ".join(warnings[:5]))
			summary_msg = redact_device_text("; ".join(summary_parts), max_length=2000)

			telemetry_updates: dict[str, Any] = {
				"connection_status": "Online",
				"device_user_count": capacity.users,
				"device_log_count": capacity.records,
				"device_log_capacity": effective_capacity,
				"last_device_time": device_time_site,
				"last_heartbeat_at": site_now,
				"last_successful_pull_at": site_now,
				"last_error": "" if not warnings else redact_device_text(" | ".join(warnings[:3]), max_length=500),
			}
			if identity.firmware_version:
				telemetry_updates["firmware_version"] = identity.firmware_version
			frappe.db.set_value("Biometric Device", device.name, telemetry_updates, update_modified=True)

			duration_ms = int((time.monotonic() - started_mono) * 1000)
			run_log = _record_run_log(
				server_role=config.server_role,
				branch_id=branch_id,
				device_name=device.name,
				status="Success",
				started_at=site_now,
				duration_ms=duration_ms,
				records_fetched=0,
				records_new=0,
				records_failed=0,
				message=summary_msg,
			)
			return DevicePullResult(
				device=device.name,
				branch_id=branch_id,
				status="Success",
				outcome_code="PULL_IDLE_NO_NEW_RECORDS",
				records_fetched=0,
				records_considered=0,
				records_skipped_before_cutoff=0,
				records_new=0,
				records_duplicate=0,
				records_failed=0,
				watermark_before=old_watermark_str,
				watermark_after=old_watermark_str,
				clock_drift_seconds=clock_drift_seconds,
				device_log_count=capacity.records,
				device_log_capacity=effective_capacity,
				flash_warning=flash_warning,
				duration_ms=duration_ms,
				run_log=run_log,
				warnings=warnings,
			)

		# Step 4: Validate timestamps, apply incremental cutoff, and batch-deduplicate.
		cutoff_dt = _compute_incremental_cutoff(device, config)
		prepared_punches, skipped_before_cutoff, in_batch_dups, invalid_count, prep_warnings = (
			_prepare_candidate_punches(
				raw_records=raw_records,
				expected_sn=expected_sn,
				adapter_name=getattr(active_adapter, "adapter_name", "unknown"),
				device_timezone=device_timezone,
				site_timezone=resolved_site_tz,
				site_now=site_now,
				cutoff_dt=cutoff_dt,
			)
		)
		warnings.extend(prep_warnings)

		existing_uids = _find_existing_punch_uids([p.punch_uid for p in prepared_punches])
		records_new = 0
		records_duplicate = in_batch_dups
		insert_failures = 0
		max_eligible_ts: datetime | None = None

		for item in prepared_punches:
			if item.punch_uid in existing_uids:
				records_duplicate += 1
				if item.eligible_for_watermark and (max_eligible_ts is None or item.punch_time_site > max_eligible_ts):
					max_eligible_ts = item.punch_time_site
				continue

			try:
				stage_outcome = _stage_single_punch(device, item)
				if stage_outcome == "NEW":
					records_new += 1
				else:
					records_duplicate += 1
				existing_uids.add(item.punch_uid)
				if item.eligible_for_watermark and (max_eligible_ts is None or item.punch_time_site > max_eligible_ts):
					max_eligible_ts = item.punch_time_site
			except Exception as exc:
				insert_failures += 1
				if len(warnings) < 15:
					warnings.append(
						f"Failed staging punch {item.punch_uid}: {redact_device_text(str(exc), max_length=200)}"
					)

		records_failed = invalid_count + insert_failures

		# Step 5: Advance watermark ONLY if zero unexpected DB insert failures occurred
		# and only using validated timestamps within the safe future tolerance.
		new_watermark = old_watermark
		if insert_failures == 0 and max_eligible_ts is not None:
			if new_watermark is None or max_eligible_ts > new_watermark:
				new_watermark = max_eligible_ts

		new_watermark_str = format_punch_time(new_watermark) if new_watermark else None

		# Step 6: Update read-only device telemetry and record audit run log.
		run_status = "Success" if (records_failed == 0 and insert_failures == 0) else "Partial"
		outcome_code = "PULL_SUCCESS" if run_status == "Success" else "PULL_PARTIAL"
		summary_parts = [
			f"fetched={len(raw_records)}",
			f"new={records_new}",
			f"dup={records_duplicate}",
			f"before_cutoff={skipped_before_cutoff}",
			f"failed={records_failed}",
			f"drift={clock_drift_seconds:+d}s",
		]
		if warnings:
			summary_parts.append("warnings=" + " | ".join(warnings[:5]))
		summary_msg = redact_device_text("; ".join(summary_parts), max_length=2000)

		telemetry_updates = {
			"connection_status": "Online",
			"device_user_count": capacity.users,
			"device_log_count": capacity.records,
			"device_log_capacity": effective_capacity,
			"last_device_time": device_time_site,
			"last_heartbeat_at": site_now,
			"total_punches_ingested": cint(getattr(device, "total_punches_ingested", 0)) + records_new,
			"last_error": "" if not warnings else redact_device_text(" | ".join(warnings[:3]), max_length=500),
		}
		if identity.firmware_version:
			telemetry_updates["firmware_version"] = identity.firmware_version
		if insert_failures == 0:
			telemetry_updates["last_successful_pull_at"] = site_now
			if new_watermark is not None and new_watermark != old_watermark:
				telemetry_updates["last_pulled_punch_time"] = new_watermark
			_record_last_full_pull_at(device.name, site_now)

		frappe.db.set_value("Biometric Device", device.name, telemetry_updates, update_modified=True)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log = _record_run_log(
			server_role=config.server_role,
			branch_id=branch_id,
			device_name=device.name,
			status=run_status,
			started_at=site_now,
			duration_ms=duration_ms,
			records_fetched=len(raw_records),
			records_new=records_new,
			records_failed=records_failed,
			message=summary_msg,
		)

		return DevicePullResult(
			device=device.name,
			branch_id=branch_id,
			status=run_status,
			outcome_code=outcome_code,
			records_fetched=len(raw_records),
			records_considered=len(prepared_punches),
			records_skipped_before_cutoff=skipped_before_cutoff,
			records_new=records_new,
			records_duplicate=records_duplicate,
			records_failed=records_failed,
			watermark_before=old_watermark_str,
			watermark_after=new_watermark_str,
			clock_drift_seconds=clock_drift_seconds,
			device_log_count=capacity.records,
			device_log_capacity=effective_capacity,
			flash_warning=flash_warning,
			duration_ms=duration_ms,
			run_log=run_log,
			warnings=warnings,
		)


def inspect_device_connection(
	device_name: str,
	*,
	adapter: BiometricDeviceAdapter | None = None,
	adapter_factory: Callable[[DeviceConnectionConfig], BiometricDeviceAdapter] | None = None,
	reference_now: datetime | None = None,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
	site_timezone: str | None = None,
) -> dict[str, Any]:
	"""Perform a strictly read-only connection and identity check against a configured device."""
	config = _load_branch_config(require_enabled=False)
	device = _load_device_doc(device_name, require_enabled=False)
	_validate_device_branch_alignment(device, config)

	site_now = normalize_punch_time(reference_now or now_datetime())
	resolved_site_tz = site_timezone or get_site_timezone_name()

	try:
		conn_config = build_connection_config(device, device_timezone=device_timezone)
	except DeviceAddressSecurityError as exc:
		err_msg = redact_device_text(str(exc))
		frappe.db.set_value(
			"Biometric Device",
			device.name,
			{"connection_status": "Offline", "last_error": err_msg},
			update_modified=True,
		)
		return {
			"ok": False,
			"device": device.name,
			"outcome_code": exc.outcome_code,
			"error_message": err_msg,
		}

	active_adapter = adapter or (adapter_factory or _build_device_adapter)(conn_config)
	try:
		with active_adapter:
			identity = active_adapter.get_identity()
			verified_sn = _verify_device_identity(device, identity)
			capacity = active_adapter.get_capacity()
			device_wall_time = active_adapter.get_device_time()
	except DeviceAdapterError as exc:
		err_msg = redact_device_text(str(exc))
		frappe.db.set_value(
			"Biometric Device",
			device.name,
			{"connection_status": "Offline", "last_error": err_msg},
			update_modified=True,
		)
		return {
			"ok": False,
			"device": device.name,
			"outcome_code": exc.outcome_code,
			"error_message": err_msg,
		}

	device_time_site = device_time_to_site_naive(
		device_wall_time,
		device_timezone=device_timezone,
		site_timezone=resolved_site_tz,
	)
	clock_drift_seconds = compute_clock_drift_seconds(
		device_wall_time,
		reference_now=site_now,
		device_timezone=device_timezone,
		site_timezone=resolved_site_tz,
	)
	effective_capacity = (
		capacity.records_cap
		if capacity.records_cap > 0
		else cint(getattr(device, "device_log_capacity", 0) or 0)
	)
	updates: dict[str, Any] = {
		"connection_status": "Online",
		"device_user_count": capacity.users,
		"device_log_count": capacity.records,
		"device_log_capacity": effective_capacity,
		"last_device_time": device_time_site,
		"last_heartbeat_at": site_now,
		"last_error": "",
	}
	if identity.firmware_version:
		updates["firmware_version"] = identity.firmware_version
	frappe.db.set_value("Biometric Device", device.name, updates, update_modified=True)

	return {
		"ok": True,
		"device": device.name,
		"outcome_code": "CONNECTION_OK",
		"serial_number": verified_sn,
		"firmware_version": identity.firmware_version,
		"platform": identity.platform,
		"device_name": identity.device_name,
		"device_user_count": capacity.users,
		"device_log_count": capacity.records,
		"device_log_capacity": effective_capacity,
		"device_wall_time": device_wall_time.isoformat(),
		"device_time_site": format_punch_time(device_time_site),
		"clock_drift_seconds": clock_drift_seconds,
	}


def inspect_device_users(
	device_name: str,
	*,
	adapter: BiometricDeviceAdapter | None = None,
	adapter_factory: Callable[[DeviceConnectionConfig], BiometricDeviceAdapter] | None = None,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
) -> dict[str, Any]:
	"""Read-only audit comparing enrolled device PINs against active Employee records."""
	config = _load_branch_config(require_enabled=False)
	device = _load_device_doc(device_name, require_enabled=False)
	_validate_device_branch_alignment(device, config)

	try:
		conn_config = build_connection_config(device, device_timezone=device_timezone)
		active_adapter = adapter or (adapter_factory or _build_device_adapter)(conn_config)
		with active_adapter:
			identity = active_adapter.get_identity()
			verified_sn = _verify_device_identity(device, identity)
			enrolled = active_adapter.get_enrolled_users()
	except DeviceAdapterError as exc:
		err_msg = redact_device_text(str(exc))
		frappe.db.set_value(
			"Biometric Device",
			device.name,
			{"connection_status": "Offline", "last_error": err_msg},
			update_modified=True,
		)
		return {
			"ok": False,
			"device": device.name,
			"outcome_code": exc.outcome_code,
			"error_message": err_msg,
		}

	employee_rows = frappe.db.sql(
		"""
		SELECT `name`, `employee_name`, `status`, TRIM(IFNULL(`attendance_device_id`, '')) AS `pin`
		FROM `tabEmployee`
		WHERE TRIM(IFNULL(`attendance_device_id`, '')) != ''
		""",
		as_dict=True,
	)
	emp_by_pin: dict[str, list[dict[str, Any]]] = {}
	for row in employee_rows:
		emp_by_pin.setdefault(row["pin"], []).append(row)

	mapped: list[dict[str, Any]] = []
	unmapped: list[dict[str, Any]] = []
	inactive_or_ambiguous: list[dict[str, Any]] = []

	for user in enrolled:
		pin = (user.user_id or "").strip()
		matches = emp_by_pin.get(pin, []) if pin else []
		if not matches:
			unmapped.append({"device_user_id": pin, "device_name": user.name})
		elif len(matches) == 1 and matches[0].get("status") == "Active":
			mapped.append(
				{
					"device_user_id": pin,
					"employee": matches[0]["name"],
					"employee_name": matches[0]["employee_name"],
				}
			)
		else:
			inactive_or_ambiguous.append(
				{
					"device_user_id": pin,
					"matches": [
						{"employee": m["name"], "status": m["status"]}
						for m in matches
					],
				}
			)

	return {
		"ok": True,
		"device": device.name,
		"serial_number": verified_sn,
		"total_enrolled_users": len(enrolled),
		"mapped_active_count": len(mapped),
		"unmapped_count": len(unmapped),
		"inactive_or_ambiguous_count": len(inactive_or_ambiguous),
		"unmapped_pins": unmapped[:100],
		"inactive_or_ambiguous": inactive_or_ambiguous[:100],
	}


@frappe.whitelist()
def test_device_connection(device_name: str) -> dict[str, Any]:
	"""System Manager read-only LAN connection and identity check."""
	_assert_system_manager()
	return inspect_device_connection(device_name)


@frappe.whitelist()
def pull_device_punches_now(device_name: str) -> dict[str, Any]:
	"""System Manager manual LAN pull into local Pending Biometric Punch Log staging."""
	_assert_system_manager()
	result = pull_device_punches(device_name, allow_idle_fast_path=False)
	payload = result.to_dict()
	payload["delivery_triggered"] = enqueue_immediate_branch_delivery() if cint(result.records_new) > 0 else False
	return payload


@frappe.whitelist()
def audit_device_users(device_name: str) -> dict[str, Any]:
	"""System Manager read-only audit of enrolled device PINs against Employee master."""
	_assert_system_manager()
	return inspect_device_users(device_name)
