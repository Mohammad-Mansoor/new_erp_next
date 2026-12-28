# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Isolated background scheduling dispatcher and non-sensitive Desk UI context API.

Architectural boundaries:
- Strictly reuses ``zk_pull.pull_device_punches()`` and Phase 1's site-scoped
  Redis lock helpers (``make_site_lock_key``, ``site_redis_lock``).
- Cloud HQ NEVER initiates local biometric LAN polling.
- Dormant (<1 ms fast-exit) when ``Attendance Sync Config.enabled == 0`` or
  ``server_role != "Local Branch"``.
- Per-device job isolation: one failing/offline device never blocks other devices.
- Uses zero ``jk_sync`` queues, locks, DocTypes, or helpers.
- Physical ZKTeco K70 compatibility remains UNVERIFIED (tested via simulated
  protocol servers and fake adapters).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.constants import (
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	format_punch_time,
	normalize_punch_time,
)
from jahan_kodak.biometric.device_adapter import redact_device_text
from jahan_kodak.biometric.locks import make_site_lock_key, site_redis_lock
from jahan_kodak.biometric.usb_import import AUTHORIZED_USB_IMPORT_ROLES, USB_COLUMN_PROFILES
from jahan_kodak.biometric.zk_pull import (
	clear_device_full_pull_marker,
	enqueue_immediate_branch_delivery,
	pull_device_punches,
)

DEFAULT_POLL_INTERVAL_MINUTES = 1
CRON_JITTER_GRACE_SECONDS = 15
MIN_JOB_TIMEOUT_SECONDS = 60
MAX_JOB_TIMEOUT_SECONDS = 180
DISPATCH_LOCK_NAME = "scheduler_poll_lan_dispatch"


def _attempt_cooldown_key(device_name: str) -> str:
	return make_site_lock_key(f"scheduled_pull_attempt::{device_name}")


def _device_pull_lock_key(device_name: str) -> str:
	return make_site_lock_key(f"device_pull::{device_name}")


def _scheduled_job_id(device_name: str) -> str:
	return make_site_lock_key(f"scheduled_pull_job::{device_name}")


def _read_last_attempt_timestamp(device_name: str) -> datetime | None:
	raw = frappe.cache.get(_attempt_cooldown_key(device_name))
	if not raw:
		return None
	text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
	try:
		return normalize_punch_time(text)
	except Exception:
		return None


def _record_attempt_timestamp(device_name: str, attempt_dt: datetime, poll_interval_minutes: int) -> None:
	ttl_seconds = max(20, int(poll_interval_minutes) * 60 - CRON_JITTER_GRACE_SECONDS)
	frappe.cache.set(_attempt_cooldown_key(device_name), format_punch_time(attempt_dt), ex=ttl_seconds)


def clear_device_poll_cooldown(device_name: str) -> None:
	"""Clear the site-scoped scheduler attempt cooldown and full-pull marker for ``device_name``."""
	frappe.cache.delete(_attempt_cooldown_key(device_name))
	clear_device_full_pull_marker(device_name)


def is_device_due_for_poll(
	device_row: dict[str, Any],
	*,
	reference_now: datetime | None = None,
) -> tuple[bool, str]:
	"""Determine whether an enabled device is due for a scheduled LAN poll.

	Checks both persisted telemetry timestamps (``last_heartbeat_at`` /
	``last_successful_pull_at``) and the site-scoped Redis attempt cooldown key
	so offline devices still honor ``poll_interval_minutes`` instead of being
	retried aggressively on every tick. Applies ``CRON_JITTER_GRACE_SECONDS`` so
	a poll that finishes a few seconds past the minute boundary is not skipped on
	the next minute's cron tick.
	"""
	device_name = (device_row.get("name") or "").strip()
	if not device_name:
		return False, "MISSING_DEVICE_NAME"

	site_now = normalize_punch_time(reference_now or now_datetime())
	interval_minutes = max(1, min(60, cint(device_row.get("poll_interval_minutes") or DEFAULT_POLL_INTERVAL_MINUTES)))
	effective_delta = max(
		timedelta(seconds=30),
		timedelta(minutes=interval_minutes) - timedelta(seconds=CRON_JITTER_GRACE_SECONDS),
	)

	# Check active pull lock using the exact same Redis Lock key used by site_redis_lock()
	# (frappe.cache.exists() auto-prefixes via make_key(), whereas Redis.lock() does not).
	if frappe.cache.lock(_device_pull_lock_key(device_name)).locked():
		return False, "ALREADY_RUNNING"

	# Check Redis attempt cooldown (covers offline devices whose DB heartbeat doesn't advance).
	last_attempt = _read_last_attempt_timestamp(device_name)
	if last_attempt is not None and (site_now - last_attempt) < effective_delta:
		return False, "COOLDOWN_ACTIVE"

	# Check persisted telemetry timestamps.
	candidates: list[datetime] = []
	for fieldname in ("last_heartbeat_at", "last_successful_pull_at"):
		val = device_row.get(fieldname)
		if val:
			try:
				candidates.append(normalize_punch_time(val))
			except Exception:
				pass

	if candidates:
		latest_db_ts = max(candidates)
		if (site_now - latest_db_ts) < effective_delta:
			return False, "NOT_DUE_YET"

	return True, "DUE"


def run_scheduled_device_pull(
	device_name: str,
	*,
	reference_now: datetime | None = None,
) -> dict[str, Any]:
	"""RQ worker target executing a single isolated LAN pull via ``zk_pull.pull_device_punches()``.

	Re-validates config role/enabled flags and device enabled state inside the
	worker so queued jobs exit safely if an admin disables sync mid-flight.
	When one or more new punches are staged, immediately enqueues an asynchronous
	Local-to-Cloud delivery job (after commit, deduplicated) instead of waiting
	for the next 1-minute branch sync cron tick.
	"""
	clean_name = (device_name or "").strip()
	if not clean_name:
		return {"device": "", "status": "Skipped", "outcome_code": "MISSING_DEVICE_NAME"}

	config = frappe.get_single("Attendance Sync Config")
	if not cint(getattr(config, "enabled", 0)):
		return {"device": clean_name, "status": "Skipped", "outcome_code": "SYNC_DISABLED"}
	if getattr(config, "server_role", "") != SERVER_ROLE_BRANCH:
		return {"device": clean_name, "status": "Skipped", "outcome_code": "NOT_LOCAL_BRANCH"}

	device_meta = frappe.db.get_value(
		"Biometric Device",
		clean_name,
		["name", "enabled", "branch_id"],
		as_dict=True,
	)
	if not device_meta:
		return {"device": clean_name, "status": "Skipped", "outcome_code": "DEVICE_NOT_FOUND"}
	if not cint(device_meta.get("enabled")):
		return {"device": clean_name, "status": "Skipped", "outcome_code": "DEVICE_DISABLED"}

	config_branch_id = (getattr(config, "branch_id", "") or "").strip()
	device_branch_id = (device_meta.get("branch_id") or "").strip()
	if config_branch_id and device_branch_id != config_branch_id:
		return {"device": clean_name, "status": "Skipped", "outcome_code": "BRANCH_ID_MISMATCH"}

	try:
		result = pull_device_punches(
			clean_name,
			reference_now=reference_now,
			require_sync_enabled=True,
			blocking_lock=False,
			allow_idle_fast_path=True,
		)
		payload = result.to_dict()
		delivery_triggered = False
		if cint(result.records_new) > 0:
			delivery_triggered = enqueue_immediate_branch_delivery()
		payload["delivery_triggered"] = delivery_triggered
		return payload
	except Exception as exc:
		err_msg = redact_device_text(str(exc) or exc.__class__.__name__)
		frappe.log_error(
			title=f"Biometric Scheduled Pull Error: {clean_name}",
			message=err_msg,
		)
		return {
			"device": clean_name,
			"status": "Failed",
			"outcome_code": "UNEXPECTED_WORKER_ERROR",
			"error_message": err_msg,
		}


def scheduled_poll_lan_devices(
	*,
	reference_now: datetime | None = None,
	enqueue: bool = True,
) -> dict[str, Any]:
	"""Scheduler tick entry point dispatching deduplicated per-device LAN pull jobs.

	Fast-exits immediately when Attendance Sync is disabled or when running on
	``Cloud (HQ)``. Individual device errors are isolated so healthy devices
	continue polling unaffected.
	"""
	config = frappe.get_single("Attendance Sync Config")
	if not cint(getattr(config, "enabled", 0)):
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"enqueued": [],
			"executed": [],
			"skipped": [],
			"errors": [],
		}

	if getattr(config, "server_role", "") != SERVER_ROLE_BRANCH:
		return {
			"status": "Skipped",
			"reason": "NOT_LOCAL_BRANCH",
			"enqueued": [],
			"executed": [],
			"skipped": [],
			"errors": [],
		}

	site_now = normalize_punch_time(reference_now or now_datetime())
	config_branch_id = (getattr(config, "branch_id", "") or "").strip()

	with site_redis_lock(DISPATCH_LOCK_NAME, timeout=60, blocking=False) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "DISPATCH_LOCK_CONTENDED",
				"enqueued": [],
				"executed": [],
				"skipped": [],
				"errors": [],
			}

		filters: dict[str, Any] = {"enabled": 1}
		if config_branch_id:
			filters["branch_id"] = config_branch_id

		devices = frappe.get_all(
			"Biometric Device",
			filters=filters,
			fields=[
				"name",
				"branch_id",
				"poll_interval_minutes",
				"socket_timeout_seconds",
				"last_heartbeat_at",
				"last_successful_pull_at",
				"connection_status",
			],
			order_by="name asc",
		)

		enqueued: list[dict[str, Any]] = []
		executed: list[dict[str, Any]] = []
		skipped: list[dict[str, Any]] = []
		errors: list[dict[str, Any]] = []

		for dev in devices:
			device_name = dev["name"]
			try:
				due, reason = is_device_due_for_poll(dev, reference_now=site_now)
				if not due:
					skipped.append({"device": device_name, "reason": reason})
					continue

				interval_minutes = max(
					1, min(60, cint(dev.get("poll_interval_minutes") or DEFAULT_POLL_INTERVAL_MINUTES))
				)
				timeout_sec = max(
					MIN_JOB_TIMEOUT_SECONDS,
					min(MAX_JOB_TIMEOUT_SECONDS, cint(dev.get("socket_timeout_seconds") or 30) + 60),
				)
				job_id = _scheduled_job_id(device_name)

				# Stamp attempt cooldown before dispatching so overlapping/offline ticks respect interval.
				_record_attempt_timestamp(device_name, site_now, interval_minutes)

				if enqueue:
					frappe.enqueue(
						"jahan_kodak.biometric.scheduler.run_scheduled_device_pull",
						queue="short",
						timeout=timeout_sec,
						job_id=job_id,
						deduplicate=True,
						enqueue_after_commit=True,
						device_name=device_name,
					)
					enqueued.append(
						{
							"device": device_name,
							"job_id": job_id,
							"timeout": timeout_sec,
						}
					)
				else:
					outcome = run_scheduled_device_pull(device_name, reference_now=site_now)
					executed.append(outcome)
			except Exception as exc:
				err_msg = redact_device_text(str(exc) or exc.__class__.__name__)
				frappe.log_error(
					title=f"Biometric Scheduler Dispatch Error: {device_name}",
					message=err_msg,
				)
				errors.append({"device": device_name, "error": err_msg})

		return {
			"status": "Success" if not errors else "Partial",
			"reason": "DISPATCHED",
			"enqueued": enqueued,
			"executed": executed,
			"skipped": skipped,
			"errors": errors,
		}


@frappe.whitelist()
def get_biometric_device_ui_context() -> dict[str, Any]:
	"""Return strictly non-sensitive Desk UI role/capability context for Biometric Device form.

	Deliberately excludes all credentials and network settings (never returns
	``api_key``, ``api_secret``, ``cloud_url``, ``ip_address``, or ``comm_key``)
	so HR Managers and Branch Managers can render appropriate UI controls
	without requiring read access to ``Attendance Sync Config``.
	"""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required."), frappe.PermissionError)

	is_admin = user == "Administrator"
	roles = set(frappe.get_roles(user))
	is_system_manager = is_admin or ("System Manager" in roles)
	is_hr_manager = is_admin or ("HR Manager" in roles)
	can_usb_role = is_admin or bool(roles.intersection(AUTHORIZED_USB_IMPORT_ROLES))

	server_role = frappe.db.get_single_value("Attendance Sync Config", "server_role") or SERVER_ROLE_BRANCH
	sync_enabled = bool(cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0))
	is_local_branch = server_role == SERVER_ROLE_BRANCH
	is_cloud_hq = server_role == SERVER_ROLE_CLOUD

	return {
		"server_role": server_role,
		"is_local_branch": is_local_branch,
		"is_cloud_hq": is_cloud_hq,
		"sync_enabled": sync_enabled,
		"can_manage_lan": bool(is_system_manager and is_local_branch),
		"can_import_usb": bool(can_usb_role and is_local_branch),
		"is_hr_manager": is_hr_manager,
		"usb_profiles": sorted(USB_COLUMN_PROFILES.keys()),
	}
