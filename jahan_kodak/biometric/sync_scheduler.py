# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Role-aware synchronization and retention scheduler orchestration (Local Branch & Cloud HQ).

Step 3.5 + Phase 4 Step 4.3 responsibilities:
- Coordinate all approved Phase 3 & Phase 4 background workers without duplicating
  business, transport, inbox, watermark, completion, or retention logic:
  1. Local Branch tick (``scheduled_branch_sync_tick``):
     - Independent locked job A: ``direct_push.run_branch_delivery_cycle()``
       (Mode A Direct Push + Mode B Outbox drain + zero-loss mode switching).
     - Independent locked job B: ``watermark.report_branch_watermarks_to_cloud()``
       (throttled device telemetry & ``W_branch`` reporting).
  2. Cloud HQ tick (``scheduled_cloud_inbox_tick``):
     - Independent locked job A: ``inbox.process_inbox_batch()``
       (fenced Cloud Inbox worker creating HRMS ``Employee Checkin``).
     - Independent locked job B: ``inbox.check_stale_devices()``
       (stale-device health monitoring).
     - Independent locked job C (Phase 4 Step 4.3):
       ``run_scheduled_cloud_shift_watermark_advance()`` ->
       ``attendance_completion.advance_shift_watermarks_on_cloud()``
       (monotonic, backlog-safe advancement of linked ``Shift Type.last_sync_of_checkin``).
  3. Daily retention tick (``scheduled_log_retention``):
     - Independent locked job: ``retention.run_attendance_retention()``
       (D4 lifetime-deduplication payload pruning + old Run Log cleanup).
- Provide System-Manager-only on-demand operational triggers (``trigger_branch_sync_now``
  and ``trigger_cloud_inbox_now``).

Architectural invariants:
- Fast-exit with ZERO Redis lock acquisition and ZERO queue queries when disabled or
  running under a mismatched ``server_role``.
- Revalidates ``enabled`` and ``server_role`` inside every locked sub-job before work.
- Separate site-scoped Redis locks for logically independent jobs; failure in one job
  never blocks unrelated scheduled work from executing.
- Local Branch NEVER runs Cloud inbox processing, shift watermark advancement, or local
  ``Employee Checkin`` / ``Attendance`` creation.
- Cloud HQ NEVER runs Local Branch device pulling, outbox/direct delivery, or branch
  watermark reporting.
- CRITICAL HRMS SCHEDULER RESTRICTION: ``scheduled_cloud_inbox_tick()`` and
  ``run_scheduled_cloud_shift_watermark_advance()`` NEVER schedule or invoke
  ``run_cloud_auto_attendance()`` or ``ShiftType.process_auto_attendance()``.
  HRMS remains solely responsible for its existing ``hourly_long`` Auto Attendance job.
- Shared Shift Type operational restriction: HRMS Auto Attendance processes all eligible
  employees assigned to a biometric-linked ``Shift Type``, not only biometric employees.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.attendance_completion import (
	DEFAULT_SHIFT_WATERMARK_LOCK_TIMEOUT,
	LOCK_CLOUD_SHIFT_WATERMARK,
	advance_shift_watermarks_on_cloud,
)
from jahan_kodak.biometric.constants import (
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	VALID_SERVER_ROLES,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.direct_push import run_branch_delivery_cycle
from jahan_kodak.biometric.inbox import (
	DEFAULT_INBOX_BATCH_SIZE,
	DEFAULT_MAX_BATCHES_PER_RUN as DEFAULT_INBOX_MAX_BATCHES,
	check_stale_devices,
	process_inbox_batch,
)
from jahan_kodak.biometric.locks import site_redis_lock
from jahan_kodak.biometric.outbox import (
	DEFAULT_MAX_BATCHES_PER_RUN as DEFAULT_BRANCH_MAX_BATCHES,
	assert_system_manager,
)
from jahan_kodak.biometric.retention import (
	DEFAULT_MAX_CHUNKS_PER_RUN,
	DEFAULT_RETENTION_CHUNK_SIZE,
	DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	run_attendance_retention,
)
from jahan_kodak.biometric.transport import TransportConfig
from jahan_kodak.biometric.watermark import report_branch_watermarks_to_cloud

# Independent site-scoped Redis lock names (completely isolated from Phase 2 & jk_sync).
# LOCK_CLOUD_SHIFT_WATERMARK is re-exported directly from attendance_completion so all
# scheduled and manual shift watermark advances share the exact same independent lock.
LOCK_BRANCH_DELIVERY = "sync_scheduler::branch_delivery"
LOCK_BRANCH_WATERMARK = "sync_scheduler::branch_watermark_report"
LOCK_CLOUD_INBOX = "sync_scheduler::cloud_inbox_process"
LOCK_CLOUD_STALE_DEVICES = "sync_scheduler::cloud_stale_devices"
LOCK_LOG_RETENTION = "sync_scheduler::log_retention"

DEFAULT_BRANCH_DELIVERY_LOCK_TIMEOUT = 180
DEFAULT_BRANCH_WATERMARK_LOCK_TIMEOUT = 90
DEFAULT_CLOUD_INBOX_LOCK_TIMEOUT = 240
DEFAULT_CLOUD_STALE_LOCK_TIMEOUT = 60
DEFAULT_RETENTION_LOCK_TIMEOUT = 300

DEFAULT_BRANCH_TIME_BUDGET_SECONDS = 45.0
DEFAULT_CLOUD_INBOX_TIME_BUDGET_SECONDS = 50.0


def _read_sync_gate() -> tuple[bool, str]:
	"""Lightweight check of ``enabled`` and ``server_role`` with zero Redis or queue queries."""
	enabled = bool(cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0))
	if not enabled:
		return False, ""
	server_role = (frappe.db.get_single_value("Attendance Sync Config", "server_role") or "").strip()
	return True, server_role


def _log_isolated_job_error(job_title: str, exc: Exception) -> str:
	"""Roll back any uncommitted work, record redacted Error Log, and return safe error string."""
	try:
		frappe.db.rollback()
	except Exception:
		pass

	safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=1000)
	try:
		frappe.log_error(title=f"Biometric Sync Scheduler Error ({job_title})", message=safe_err)
	except Exception:
		pass
	return safe_err


def _aggregate_tick_status(sub_results: list[dict[str, Any]]) -> str:
	statuses = [str(r.get("status") or "") for r in sub_results]
	failed = sum(1 for st in statuses if st == "Failed")
	succeeded = sum(1 for st in statuses if st in ("OK", "Success", "Partial"))
	if failed == 0:
		return "OK" if succeeded > 0 else "Skipped"
	return "Partial" if succeeded > 0 else "Failed"


# ----------------------------------------------------------------------
# Independent Locked Sub-Job Executors (Each Revalidates Config & Role)
# ----------------------------------------------------------------------
def run_scheduled_branch_delivery(
	*,
	batch_size: int | None = None,
	max_batches: int = DEFAULT_BRANCH_MAX_BATCHES,
	time_budget_seconds: float = DEFAULT_BRANCH_TIME_BUDGET_SECONDS,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	rand_fn: Callable[[], float] | None = None,
	http_sender: Callable[..., Any] | None = None,
	lock_timeout: int = DEFAULT_BRANCH_DELIVERY_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute bounded Local Branch delivery cycle under its dedicated Redis lock."""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role != SERVER_ROLE_BRANCH:
		return {"status": "Skipped", "reason": "NOT_LOCAL_BRANCH"}

	with site_redis_lock(LOCK_BRANCH_DELIVERY, timeout=max(30, cint(lock_timeout)), blocking=False) as acquired:
		if not acquired:
			return {"status": "Skipped", "reason": "LOCK_CONTENDED"}

		# Revalidate configuration & role after acquiring lock.
		enabled_now, role_now = _read_sync_gate()
		if not enabled_now:
			return {"status": "Skipped", "reason": "SYNC_DISABLED"}
		if role_now != SERVER_ROLE_BRANCH:
			return {"status": "Skipped", "reason": "NOT_LOCAL_BRANCH"}

		try:
			return run_branch_delivery_cycle(
				batch_size=batch_size,
				max_batches=max(1, cint(max_batches or DEFAULT_BRANCH_MAX_BATCHES)),
				time_budget_seconds=time_budget_seconds,
				transport_config=transport_config,
				reference_now=reference_now,
				session=session,
				clock_fn=clock_fn,
				nonce_fn=nonce_fn,
				rand_fn=rand_fn,
				http_sender=http_sender,
			)
		except Exception as exc:
			safe_err = _log_isolated_job_error("branch_delivery", exc)
			return {"status": "Failed", "reason": "DELIVERY_JOB_ERROR", "error": safe_err}


def run_scheduled_branch_watermark_report(
	*,
	force: bool = False,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	http_sender: Callable[..., Any] | None = None,
	lock_timeout: int = DEFAULT_BRANCH_WATERMARK_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute throttled Local Branch watermark reporting under its dedicated Redis lock."""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role != SERVER_ROLE_BRANCH:
		return {"status": "Skipped", "reason": "NOT_LOCAL_BRANCH"}

	with site_redis_lock(LOCK_BRANCH_WATERMARK, timeout=max(30, cint(lock_timeout)), blocking=False) as acquired:
		if not acquired:
			return {"status": "Skipped", "reason": "LOCK_CONTENDED"}

		enabled_now, role_now = _read_sync_gate()
		if not enabled_now:
			return {"status": "Skipped", "reason": "SYNC_DISABLED"}
		if role_now != SERVER_ROLE_BRANCH:
			return {"status": "Skipped", "reason": "NOT_LOCAL_BRANCH"}

		try:
			res = report_branch_watermarks_to_cloud(
				force=force,
				transport_config=transport_config,
				reference_now=reference_now,
				session=session,
				clock_fn=clock_fn,
				nonce_fn=nonce_fn,
				http_sender=http_sender,
			)
			frappe.db.commit()
			return res
		except Exception as exc:
			safe_err = _log_isolated_job_error("branch_watermark_report", exc)
			return {"status": "Failed", "reason": "WATERMARK_JOB_ERROR", "error": safe_err}


def run_scheduled_cloud_inbox_process(
	*,
	batch_size: int = DEFAULT_INBOX_BATCH_SIZE,
	max_batches: int = DEFAULT_INBOX_MAX_BATCHES,
	time_budget_seconds: float = DEFAULT_CLOUD_INBOX_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
	rand_fn: Callable[[], float] | None = None,
	lock_timeout: int = DEFAULT_CLOUD_INBOX_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute bounded Cloud HQ Inbox processing under its dedicated Redis lock."""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role != SERVER_ROLE_CLOUD:
		return {"status": "Skipped", "reason": "NOT_CLOUD_SERVER"}

	with site_redis_lock(LOCK_CLOUD_INBOX, timeout=max(30, cint(lock_timeout)), blocking=False) as acquired:
		if not acquired:
			return {"status": "Skipped", "reason": "LOCK_CONTENDED"}

		enabled_now, role_now = _read_sync_gate()
		if not enabled_now:
			return {"status": "Skipped", "reason": "SYNC_DISABLED"}
		if role_now != SERVER_ROLE_CLOUD:
			return {"status": "Skipped", "reason": "NOT_CLOUD_SERVER"}

		try:
			return process_inbox_batch(
				batch_size=max(1, cint(batch_size or DEFAULT_INBOX_BATCH_SIZE)),
				max_batches=max(1, cint(max_batches or DEFAULT_INBOX_MAX_BATCHES)),
				time_budget_seconds=time_budget_seconds,
				reference_now=reference_now,
				rand_fn=rand_fn,
			)
		except Exception as exc:
			safe_err = _log_isolated_job_error("cloud_inbox_process", exc)
			return {"status": "Failed", "reason": "CLOUD_INBOX_JOB_ERROR", "error": safe_err}


def run_scheduled_cloud_stale_device_check(
	*,
	reference_now: datetime | None = None,
	lock_timeout: int = DEFAULT_CLOUD_STALE_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute Cloud HQ stale-device monitoring under its dedicated Redis lock."""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role != SERVER_ROLE_CLOUD:
		return {"status": "Skipped", "reason": "NOT_CLOUD_SERVER"}

	with site_redis_lock(LOCK_CLOUD_STALE_DEVICES, timeout=max(30, cint(lock_timeout)), blocking=False) as acquired:
		if not acquired:
			return {"status": "Skipped", "reason": "LOCK_CONTENDED"}

		enabled_now, role_now = _read_sync_gate()
		if not enabled_now:
			return {"status": "Skipped", "reason": "SYNC_DISABLED"}
		if role_now != SERVER_ROLE_CLOUD:
			return {"status": "Skipped", "reason": "NOT_CLOUD_SERVER"}

		try:
			res = check_stale_devices(reference_now=reference_now)
			frappe.db.commit()
			return res
		except Exception as exc:
			safe_err = _log_isolated_job_error("cloud_stale_devices", exc)
			return {"status": "Failed", "reason": "STALE_DEVICE_JOB_ERROR", "error": safe_err}


def run_scheduled_cloud_shift_watermark_advance(
	*,
	reference_now: datetime | None = None,
	lock_timeout: int = DEFAULT_SHIFT_WATERMARK_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute bounded Cloud HQ Shift Type watermark advancement under its dedicated Redis lock.

	Option A (Step 4.3) guarantees:
	- Fast-exits with ZERO Redis lock calls and ZERO Shift Type writes when disabled,
	  running on ``Local Branch``, or ``auto_advance_shift_last_sync == 0``.
	- Delegates exclusively to Step 4.1 ``advance_shift_watermarks_on_cloud()``, which owns
	  the independent ``LOCK_CLOUD_SHIFT_WATERMARK`` Redis lock, revalidates configuration
	  inside the lock, enforces all 9 Step 4.1 safety gates (including backlog & conflict
	  holds and strict monotonicity), and commits per-shift row locks cleanly.
	- Isolated exception boundary so any unexpected failure rolls back cleanly, records a
	  redacted Error Log, and never interrupts Cloud Inbox or stale-device sub-jobs.
	- NEVER invokes ``run_cloud_auto_attendance()`` or ``ShiftType.process_auto_attendance()``.
	"""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role != SERVER_ROLE_CLOUD:
		return {"status": "Skipped", "reason": "NOT_CLOUD_SERVER"}
	auto_advance = bool(
		cint(frappe.db.get_single_value("Attendance Sync Config", "auto_advance_shift_last_sync") or 0)
	)
	if not auto_advance:
		return {"status": "Skipped", "reason": "AUTO_ADVANCE_DISABLED"}

	try:
		return advance_shift_watermarks_on_cloud(
			reference_now=reference_now,
			record_run_log=True,
			lock_timeout=max(30, cint(lock_timeout or DEFAULT_SHIFT_WATERMARK_LOCK_TIMEOUT)),
		)
	except Exception as exc:
		safe_err = _log_isolated_job_error("cloud_shift_watermark_advance", exc)
		return {"status": "Failed", "reason": "SHIFT_WATERMARK_JOB_ERROR", "error": safe_err}


def run_scheduled_log_retention(
	*,
	retention_days: int | None = None,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
	lock_timeout: int = DEFAULT_RETENTION_LOCK_TIMEOUT,
) -> dict[str, Any]:
	"""Execute bounded D4 log & queue-payload retention under its dedicated Redis lock."""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {"status": "Skipped", "reason": "SYNC_DISABLED"}
	if role not in VALID_SERVER_ROLES:
		return {"status": "Skipped", "reason": "INVALID_SERVER_ROLE"}

	with site_redis_lock(LOCK_LOG_RETENTION, timeout=max(30, cint(lock_timeout)), blocking=False) as acquired:
		if not acquired:
			return {"status": "Skipped", "reason": "LOCK_CONTENDED"}

		enabled_now, role_now = _read_sync_gate()
		if not enabled_now:
			return {"status": "Skipped", "reason": "SYNC_DISABLED"}
		if role_now not in VALID_SERVER_ROLES:
			return {"status": "Skipped", "reason": "INVALID_SERVER_ROLE"}

		try:
			return run_attendance_retention(
				retention_days=retention_days,
				chunk_size=chunk_size,
				max_chunks=max_chunks,
				time_budget_seconds=time_budget_seconds,
				reference_now=reference_now,
				record_run_log=True,
				require_enabled=True,
			)
		except Exception as exc:
			safe_err = _log_isolated_job_error("log_retention", exc)
			return {"status": "Failed", "reason": "RETENTION_JOB_ERROR", "error": safe_err}


# ----------------------------------------------------------------------
# Top-Level Scheduler Tick Entry Points (Registered in hooks.py in Step 3.6)
# ----------------------------------------------------------------------
def scheduled_branch_sync_tick(
	*,
	batch_size: int | None = None,
	max_batches: int = DEFAULT_BRANCH_MAX_BATCHES,
	time_budget_seconds: float = DEFAULT_BRANCH_TIME_BUDGET_SECONDS,
	force_watermark: bool = False,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	rand_fn: Callable[[], float] | None = None,
	http_sender: Callable[..., Any] | None = None,
) -> dict[str, Any]:
	"""1-minute Local Branch scheduler tick coordinating delivery and watermark reporting.

	Fast-exits with zero Redis/queue activity when disabled or running on ``Cloud (HQ)``.
	Delivery and watermark reporting use separate locks and isolated error boundaries so
	a failure or lock contention in one never prevents the other from executing.
	"""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"delivery": None,
			"watermark": None,
		}
	if role != SERVER_ROLE_BRANCH:
		return {
			"status": "Skipped",
			"reason": "NOT_LOCAL_BRANCH",
			"delivery": None,
			"watermark": None,
		}

	ref_now = normalize_punch_time(reference_now or now_datetime())
	delivery_res = run_scheduled_branch_delivery(
		batch_size=batch_size,
		max_batches=max_batches,
		time_budget_seconds=time_budget_seconds,
		transport_config=transport_config,
		reference_now=ref_now,
		session=session,
		clock_fn=clock_fn,
		nonce_fn=nonce_fn,
		rand_fn=rand_fn,
		http_sender=http_sender,
	)
	watermark_res = run_scheduled_branch_watermark_report(
		force=force_watermark,
		transport_config=transport_config,
		reference_now=ref_now,
		session=session,
		clock_fn=clock_fn,
		nonce_fn=nonce_fn,
		http_sender=http_sender,
	)
	return {
		"status": _aggregate_tick_status([delivery_res, watermark_res]),
		"reason": "COMPLETED",
		"delivery": delivery_res,
		"watermark": watermark_res,
	}


def scheduled_cloud_inbox_tick(
	*,
	batch_size: int = DEFAULT_INBOX_BATCH_SIZE,
	max_batches: int = DEFAULT_INBOX_MAX_BATCHES,
	time_budget_seconds: float = DEFAULT_CLOUD_INBOX_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
	rand_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
	"""1-minute Cloud HQ scheduler tick coordinating Inbox, stale-device, and shift watermark jobs.

	Fast-exits with zero Redis/queue activity when disabled or running on ``Local Branch``.
	Inbox processing, stale-device monitoring, and Shift Type watermark advancement each use
	separate site-scoped Redis locks and isolated error boundaries so a failure or lock
	contention in one never blocks the others.

	CRITICAL HRMS SCHEDULER RESTRICTION: This tick NEVER calls
	``run_cloud_auto_attendance()`` or ``ShiftType.process_auto_attendance()``; HRMS retains
	exclusive scheduling ownership of Auto Attendance execution.
	"""
	enabled, role = _read_sync_gate()
	if not enabled:
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"inbox": None,
			"stale_devices": None,
			"shift_watermarks": None,
		}
	if role != SERVER_ROLE_CLOUD:
		return {
			"status": "Skipped",
			"reason": "NOT_CLOUD_SERVER",
			"inbox": None,
			"stale_devices": None,
			"shift_watermarks": None,
		}

	ref_now = normalize_punch_time(reference_now or now_datetime())
	inbox_res = run_scheduled_cloud_inbox_process(
		batch_size=batch_size,
		max_batches=max_batches,
		time_budget_seconds=time_budget_seconds,
		reference_now=ref_now,
		rand_fn=rand_fn,
	)
	stale_res = run_scheduled_cloud_stale_device_check(
		reference_now=ref_now,
	)
	shift_wm_res = run_scheduled_cloud_shift_watermark_advance(
		reference_now=ref_now,
	)
	return {
		"status": _aggregate_tick_status([inbox_res, stale_res, shift_wm_res]),
		"reason": "COMPLETED",
		"inbox": inbox_res,
		"stale_devices": stale_res,
		"shift_watermarks": shift_wm_res,
	}


def scheduled_log_retention(
	*,
	retention_days: int | None = None,
	chunk_size: int = DEFAULT_RETENTION_CHUNK_SIZE,
	max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
	time_budget_seconds: float = DEFAULT_RETENTION_TIME_BUDGET_SECONDS,
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""Daily retention scheduler tick executing bounded D4 payload pruning & Run Log cleanup."""
	return run_scheduled_log_retention(
		retention_days=retention_days,
		chunk_size=chunk_size,
		max_chunks=max_chunks,
		time_budget_seconds=time_budget_seconds,
		reference_now=reference_now,
	)


# ----------------------------------------------------------------------
# System-Manager-Only On-Demand Operational Triggers (Desk Ready for Step 3.6)
# ----------------------------------------------------------------------
@frappe.whitelist(methods=["POST"])
def trigger_branch_sync_now() -> dict[str, Any]:
	"""On-demand System Manager trigger to run one Local Branch delivery + watermark tick."""
	assert_system_manager("Manual Local Branch attendance sync")
	enabled, role = _read_sync_gate()
	if not enabled:
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	if role != SERVER_ROLE_BRANCH:
		frappe.throw(
			_("Manual Local Branch sync is permitted only when Server Role is '{0}'.").format(SERVER_ROLE_BRANCH),
			frappe.PermissionError,
		)
	return scheduled_branch_sync_tick(force_watermark=True)


@frappe.whitelist(methods=["POST"])
def trigger_cloud_inbox_now() -> dict[str, Any]:
	"""On-demand System Manager trigger to run one Cloud HQ Inbox + stale-device tick."""
	assert_system_manager("Manual Cloud HQ Inbox processing")
	enabled, role = _read_sync_gate()
	if not enabled:
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."))
	if role != SERVER_ROLE_CLOUD:
		frappe.throw(
			_("Manual Cloud Inbox processing is permitted only when Server Role is '{0}'.").format(SERVER_ROLE_CLOUD),
			frappe.PermissionError,
		)
	return scheduled_cloud_inbox_tick()
