# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Local Branch Attendance Sync Monitor — Backend API (Phase 5).

Strict architectural boundaries:
- Strictly ``Local Branch`` only (rejects ``Cloud (HQ)`` with ``frappe.PermissionError``).
- Enforces server-side RBAC (``System Manager``, ``HR Manager``, ``Branch Manager``, or
  ``Administrator``) and derives branch ownership strictly from trusted server-side
  ``Attendance Sync Config`` (never trusting browser-supplied branch identifiers).
- Enforces user branch permissions (``User.branch_id`` and ``User Permission`` on ``Branch``)
  against the configured Local Branch so users assigned to a different branch cannot access
  this branch's attendance stream or operational controls.
- Never exposes API keys, API secrets, HMAC keys, device comm keys, or passwords; strips
  any credentials from URLs and redacts all error text.
- Reuses existing Phase 2-3 services without duplicating business logic:
  - ``zk_pull.pull_device_punches_now()`` (strictly read-only device protocol; never ``disable_device()``)
  - ``zk_pull.test_device_connection()``
  - ``transport.test_cloud_connection()``
  - ``outbox.retry_failed_outbox_entries()``
  - ``sync_scheduler.trigger_branch_sync_now()``
- NEVER creates ``Employee Checkin`` or ``Attendance`` records locally and NEVER modifies
  ``Shift Type.last_sync_of_checkin``.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, get_system_timezone, now_datetime

from jahan_kodak.biometric import outbox, sync_scheduler, transport, zk_pull
from jahan_kodak.biometric.constants import (
	OUTBOX_STATUS_DEAD_LETTER,
	OUTBOX_STATUS_FAILED,
	OUTBOX_STATUS_PENDING,
	OUTBOX_STATUS_RETRY,
	OUTBOX_STATUS_SENDING,
	OUTBOX_STATUS_SYNCED,
	PUNCH_STATUS_DIRECT_FAILED,
	PUNCH_STATUS_DIRECT_PUSHING,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_QUEUED,
	PUNCH_STATUS_SYNCED,
	SERVER_ROLE_BRANCH,
	ZK_PUNCH_STATE_TO_LOG_TYPE,
	normalize_punch_time,
	redact_sensitive_text,
)

_PUNCH_STATE_LABELS: dict[int, str] = {
	0: "Check-In",
	1: "Check-Out",
	2: "Break-Out",
	3: "Break-In",
	4: "OT-In",
	5: "OT-Out",
}

PAGE_NAME = "branch-attendance-sync-monitor"
DEFAULT_TIMEZONE = "Asia/Kabul"

AUTHORIZED_BRANCH_MONITOR_ROLES = frozenset({"System Manager", "HR Manager", "Branch Manager"})
DEFAULT_PAGE_LIMIT = 25
MAX_PAGE_LIMIT = 100
MAX_DATE_RANGE_DAYS = 365
MAX_SEARCH_LEN = 120

# Maps UI-friendly aliases to exact Attendance Sync Outbox status values.
OUTBOX_STATUS_ALIAS_MAP = {
	"Pending": OUTBOX_STATUS_PENDING,
	"Processing": OUTBOX_STATUS_SENDING,
	"Sending": OUTBOX_STATUS_SENDING,
	"Retry": OUTBOX_STATUS_RETRY,
	"Delivered": OUTBOX_STATUS_SYNCED,
	"Synced": OUTBOX_STATUS_SYNCED,
	"Failed": OUTBOX_STATUS_FAILED,
	"Dead Letter": OUTBOX_STATUS_DEAD_LETTER,
}

VALID_BRANCH_PUNCH_STATUSES = frozenset(
	{
		"",
		"All",
		PUNCH_STATUS_PENDING,
		PUNCH_STATUS_DIRECT_PUSHING,
		PUNCH_STATUS_QUEUED,
		PUNCH_STATUS_SYNCED,
		PUNCH_STATUS_DIRECT_FAILED,
		PUNCH_STATUS_ERROR,
	}
)

VALID_SOURCE_CHANNELS = frozenset({"", "All", "LAN Pull", "Direct Push", "Branch Sync", "USB Import"})
VALID_RUN_LOG_STATUSES = frozenset({"", "All", "Success", "Partial", "Failed"})
VALID_BRANCH_RUN_TYPES = frozenset(
	{
		"",
		"All",
		"K40 LAN Pull",
		"Direct Push",
		"Direct Retry",
		"Outbox Batch Push",
		"Watermark Sync",
		"USB Import",
		"Log Retention",
	}
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/\- ]{1,120}$")


# ----------------------------------------------------------------------
# Timezone, Sanitization & Validation Helpers
# ----------------------------------------------------------------------
def _get_display_timezone() -> str:
	try:
		tz = (get_system_timezone() or DEFAULT_TIMEZONE).strip()
		return tz or DEFAULT_TIMEZONE
	except Exception:
		return DEFAULT_TIMEZONE


def _format_site_dt(value: Any) -> str | None:
	if not value:
		return None
	try:
		dt = normalize_punch_time(value)
		if dt.tzinfo is not None:
			tz_name = _get_display_timezone()
			try:
				dt = dt.astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)
			except Exception:
				dt = dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).replace(tzinfo=None)
		return dt.strftime("%Y-%m-%d %H:%M:%S")
	except Exception:
		return None


def _compute_ended_at(started_at: Any, duration_ms: Any) -> str | None:
	if not started_at:
		return None
	try:
		dt = normalize_punch_time(started_at)
		ms = max(0, cint(duration_ms or 0))
		return _format_site_dt(dt + timedelta(milliseconds=ms))
	except Exception:
		return None


def _sanitize_cloud_url(raw_url: str | None) -> str:
	"""Return Cloud HQ URL with any accidental embedded userinfo/query stripped."""
	text = (raw_url or "").strip()
	if not text:
		return ""
	try:
		parts = urlsplit(text)
		host = parts.hostname or ""
		if parts.port:
			netloc = f"{host}:{parts.port}"
		else:
			netloc = host
		if not parts.scheme or not netloc:
			return ""
		return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
	except Exception:
		return ""


def _format_age_human(seconds: int | None) -> str:
	if seconds is None:
		return "-"
	sec = max(0, int(seconds))
	if sec < 60:
		return f"{sec}s"
	if sec < 3600:
		return f"{sec // 60}m {sec % 60}s"
	hours = sec // 3600
	mins = (sec % 3600) // 60
	if hours < 48:
		return f"{hours}h {mins}m"
	days = hours // 24
	rem_h = hours % 24
	return f"{days}d {rem_h}h"


def _parse_date_filter(raw_value: str | date | None, field_label: str) -> date | None:
	if raw_value is None or raw_value == "":
		return None
	if isinstance(raw_value, datetime):
		return raw_value.date()
	if isinstance(raw_value, date):
		return raw_value
	text = str(raw_value).strip()
	if not text:
		return None
	try:
		return datetime.strptime(text[:10], "%Y-%m-%d").date() if len(text) == 10 else date.fromisoformat(text)
	except Exception:
		frappe.throw(
			_("Invalid {0} date '{1}'. Expected YYYY-MM-DD.").format(field_label, redact_sensitive_text(text, 40)),
			frappe.ValidationError,
		)
	return None


def _validate_date_range(
	from_date: str | date | None,
	to_date: str | date | None,
) -> tuple[datetime | None, datetime | None]:
	d_from = _parse_date_filter(from_date, "from_date")
	d_to = _parse_date_filter(to_date, "to_date")
	if d_from and d_to:
		if d_from > d_to:
			frappe.throw(_("from_date cannot be later than to_date."), frappe.ValidationError)
		if (d_to - d_from).days > MAX_DATE_RANGE_DAYS:
			frappe.throw(
				_("Date range cannot exceed {0} days.").format(MAX_DATE_RANGE_DAYS),
				frappe.ValidationError,
			)
	start_dt = datetime.combine(d_from, datetime.min.time()) if d_from else None
	end_dt = datetime.combine(d_to, datetime.max.time().replace(microsecond=0)) if d_to else None
	return start_dt, end_dt


def _validate_pagination(limit: Any = DEFAULT_PAGE_LIMIT, offset: Any = 0) -> tuple[int, int]:
	try:
		lim = int(DEFAULT_PAGE_LIMIT if limit in (None, "") else limit)
		off = int(0 if offset in (None, "") else offset)
	except (TypeError, ValueError):
		frappe.throw(_("Pagination limit and offset must be valid integers."), frappe.ValidationError)
	if lim < 1 or lim > MAX_PAGE_LIMIT:
		frappe.throw(
			_("Pagination limit must be between 1 and {0}.").format(MAX_PAGE_LIMIT),
			frappe.ValidationError,
		)
	if off < 0:
		frappe.throw(_("Pagination offset cannot be negative."), frappe.ValidationError)
	return lim, off


def _clean_optional_token(value: Any, label: str) -> str | None:
	if value is None:
		return None
	text = str(value).strip()
	if not text or text == "All":
		return None
	if len(text) > MAX_SEARCH_LEN or not _SAFE_ID_RE.match(text):
		frappe.throw(_("Invalid {0} filter value.").format(label), frappe.ValidationError)
	return text


def _parse_id_list(raw_ids: Any, label: str, *, max_items: int = 100, required: bool = False) -> list[str] | None:
	if raw_ids is None or raw_ids == "":
		if required:
			frappe.throw(_("{0} is required.").format(label), frappe.ValidationError)
		return None
	if isinstance(raw_ids, str):
		stripped = raw_ids.strip()
		if not stripped:
			if required:
				frappe.throw(_("{0} must not be empty.").format(label), frappe.ValidationError)
			return None
		if stripped.startswith("["):
			try:
				parsed = json.loads(stripped)
			except Exception:
				frappe.throw(_("{0} must be a valid JSON list.").format(label), frappe.ValidationError)
			if not isinstance(parsed, list):
				frappe.throw(_("{0} must be a list.").format(label), frappe.ValidationError)
			items = parsed
		else:
			items = [stripped]
	elif isinstance(raw_ids, (list, tuple)):
		items = list(raw_ids)
	else:
		frappe.throw(_("{0} must be a string or list.").format(label), frappe.ValidationError)

	cleaned: list[str] = []
	seen: set[str] = set()
	for item in items:
		val = _clean_optional_token(item, label)
		if val and val not in seen:
			seen.add(val)
			cleaned.append(val)
	if required and not cleaned:
		frappe.throw(_("{0} must contain at least one valid identifier.").format(label), frappe.ValidationError)
	if len(cleaned) > max_items:
		frappe.throw(_("{0} cannot exceed {1} items.").format(label, max_items), frappe.ValidationError)
	return cleaned or None


# ----------------------------------------------------------------------
# Server Role, RBAC & Trusted Local Branch Enforcement
# ----------------------------------------------------------------------
def _load_local_branch_config(*, require_enabled: bool = False) -> dict[str, Any]:
	"""Verify this site is configured as Local Branch and return safe non-secret config metadata."""
	server_role = (frappe.db.get_single_value("Attendance Sync Config", "server_role") or "").strip()
	if server_role != SERVER_ROLE_BRANCH:
		frappe.throw(
			_("Branch Attendance Sync Monitor is only available when Server Role is '{0}'.").format(
				SERVER_ROLE_BRANCH
			),
			frappe.PermissionError,
		)
	enabled = cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0)
	if require_enabled and not enabled:
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."), frappe.ValidationError)

	branch = (frappe.db.get_single_value("Attendance Sync Config", "branch") or "").strip()
	branch_id = (frappe.db.get_single_value("Attendance Sync Config", "branch_id") or "").strip()
	cloud_url = _sanitize_cloud_url(frappe.db.get_single_value("Attendance Sync Config", "cloud_url"))
	delivery_mode = (frappe.db.get_single_value("Attendance Sync Config", "delivery_mode") or "").strip()
	fallback_enabled = cint(
		frappe.db.get_single_value("Attendance Sync Config", "fallback_to_outbox_on_direct_failure") or 0
	)
	flash_warn_pct = cint(
		frappe.db.get_single_value("Attendance Sync Config", "flash_capacity_warn_threshold") or 64000
	)
	stale_minutes = cint(
		frappe.db.get_single_value("Attendance Sync Config", "stale_device_alert_minutes") or 30
	)
	max_clock_skew = cint(
		frappe.db.get_single_value("Attendance Sync Config", "max_clock_skew_seconds") or 120
	)
	has_api_key = bool((frappe.db.get_single_value("Attendance Sync Config", "api_key") or "").strip())
	has_api_secret = bool(
		frappe.db.exists(
			"__Auth",
			{
				"doctype": "Attendance Sync Config",
				"name": "Attendance Sync Config",
				"fieldname": "api_secret",
			},
		)
	)

	return {
		"enabled": bool(enabled),
		"server_role": server_role,
		"branch": branch,
		"branch_id": branch_id,
		"configured": bool(branch_id),
		"cloud_url": cloud_url,
		"credentials_configured": has_api_key and has_api_secret,
		"delivery_mode": delivery_mode,
		"fallback_to_outbox_on_direct_failure": bool(fallback_enabled),
		"flash_capacity_warn_threshold": flash_warn_pct,
		"stale_device_alert_minutes": stale_minutes,
		"max_clock_skew_seconds": max_clock_skew,
	}


def _assert_branch_dashboard_access(
	cfg: dict[str, Any],
	*,
	system_manager_only: bool = False,
	supplied_branch_id: str | None = None,
) -> dict[str, Any]:
	"""Enforce authenticated user, Local Branch RBAC, and strict configured-branch isolation."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required to access Branch Attendance Sync Monitor."), frappe.PermissionError)

	roles = set(frappe.get_roles(user))
	is_admin = user == "Administrator"
	is_sys_mgr = is_admin or ("System Manager" in roles)
	is_hr_mgr = is_admin or ("HR Manager" in roles)
	is_branch_mgr = is_admin or ("Branch Manager" in roles)

	if system_manager_only:
		if not is_sys_mgr:
			frappe.throw(_("Only System Manager may execute Local Branch device or sync actions."), frappe.PermissionError)
	else:
		if not is_admin and not (roles & AUTHORIZED_BRANCH_MONITOR_ROLES):
			frappe.throw(
				_("Only System Manager, HR Manager, or Branch Manager may access Branch Attendance Sync Monitor."),
				frappe.PermissionError,
			)

	cfg_branch_id = cfg["branch_id"]
	cfg_branch_name = cfg["branch"]

	# Never trust a client-supplied branch_id to widen or switch branch visibility.
	clean_supplied = _clean_optional_token(supplied_branch_id, "branch_id")
	if clean_supplied and (not cfg_branch_id or clean_supplied != cfg_branch_id):
		frappe.throw(
			_("Branch Attendance Sync Monitor only serves the configured Local Branch; cross-branch access is denied."),
			frappe.PermissionError,
		)

	# Enforce existing Jahan Kodak user branch restrictions for non-Administrator users.
	if not is_admin:
		if frappe.db.has_column("User", "branch_id"):
			user_bid = (frappe.db.get_value("User", user, "branch_id") or "").strip()
			if user_bid:
				if not cfg_branch_id or user_bid != cfg_branch_id:
					frappe.throw(
						_("Your account is restricted to branch '{0}', which does not match this Local Branch server.").format(
							user_bid
						),
						frappe.PermissionError,
					)

		up_branches = frappe.get_all(
			"User Permission",
			filters={"user": user, "allow": "Branch"},
			pluck="for_value",
			ignore_permissions=True,
		)
		clean_up = {b.strip() for b in up_branches if (b or "").strip()}
		if clean_up:
			allowed_match = (cfg_branch_name and cfg_branch_name in clean_up) or (
				cfg_branch_id and cfg_branch_id in clean_up
			)
			if not allowed_match:
				frappe.throw(
					_("Your Branch User Permissions do not include this Local Branch."),
					frappe.PermissionError,
				)

	return {
		"user": user,
		"is_admin": is_admin,
		"is_system_manager": is_sys_mgr,
		"is_hr_manager": is_hr_mgr,
		"is_branch_manager": is_branch_mgr,
	}


def _assert_device_belongs_to_local_branch(device_name: str, cfg_branch_id: str) -> dict[str, Any]:
	clean_dev = _clean_optional_token(device_name, "device_name")
	if not clean_dev or not cfg_branch_id:
		frappe.throw(_("A valid device belonging to the configured Local Branch is required."), frappe.PermissionError)
	dev = frappe.db.get_value(
		"Biometric Device",
		clean_dev,
		["name", "device_name", "serial_number", "branch_id", "enabled"],
		as_dict=True,
	)
	if not dev or (dev.get("branch_id") or "").strip() != cfg_branch_id:
		frappe.throw(
			_("Device '{0}' does not belong to the configured Local Branch.").format(clean_dev),
			frappe.PermissionError,
		)
	return dev


def _capabilities_for_branch(access: dict[str, Any], cfg: dict[str, Any]) -> dict[str, bool]:
	is_sys = access["is_system_manager"]
	configured = cfg["configured"]
	enabled = cfg["enabled"]
	return {
		"can_view": True,
		"can_pull_device": is_sys and configured and enabled,
		"can_refresh_device_status": is_sys and configured,
		"can_test_cloud_connectivity": is_sys and configured,
		"can_retry_outbox": is_sys and configured,
		"can_trigger_branch_sync": is_sys and configured and enabled,
	}


# ----------------------------------------------------------------------
# A & B. Local Branch Connection Status & Device Monitoring Overview
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_branch_dashboard_overview(
	branch_id: str | None = None,
	reference_now: str | None = None,
) -> dict[str, Any]:
	"""Return Local Branch connection status, local devices, outbox summary, and capabilities."""
	cfg = _load_local_branch_config(require_enabled=False)
	access = _assert_branch_dashboard_access(cfg, system_manager_only=False, supplied_branch_id=branch_id)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	cfg_branch_id = cfg["branch_id"]

	outbox_summary = {
		"Pending": 0,
		"Processing": 0,
		"Retry": 0,
		"Delivered": 0,
		"Failed": 0,
		"Dead Letter": 0,
		"Total": 0,
	}
	devices_out: list[dict[str, Any]] = []
	last_cloud_comm_at: datetime | None = None
	last_delivery_attempt_at: datetime | None = None
	last_successful_delivery_at: datetime | None = None
	latest_sync_error: str = ""
	cloud_connectivity = "Not Configured" if not cfg["configured"] else ("Disabled" if not cfg["enabled"] else "Unknown")

	if cfg_branch_id:
		# 1. Local Branch devices (strictly filtered to configured branch_id; NO comm_key/IP secrets)
		device_rows = frappe.db.sql(
			"""
			SELECT
				`name`, `device_name`, `device_model`, `serial_number`,
				`branch`, `branch_id`, `enabled`, `connection_status`,
				`firmware_version`, `device_user_count`, `device_log_count`,
				`device_log_capacity`, `last_device_time`, `last_heartbeat_at`,
				`last_successful_pull_at`, `last_pulled_punch_time`,
				`last_sync_watermark`, `total_punches_ingested`, `last_error`
			FROM `tabBiometric Device`
			WHERE `branch_id` = %s
			ORDER BY `device_name` ASC
			""",
			(cfg_branch_id,),
			as_dict=True,
		)

		# 2. Latest pull attempt per device & local punch count per device (single grouped queries, no N+1)
		pull_attempt_map: dict[str, dict[str, Any]] = {}
		for r in frappe.db.sql(
			"""
			SELECT `device`, MAX(`started_at`) AS last_pull_attempt_at
			FROM `tabAttendance Sync Run Log`
			WHERE `server_role` = %s
			  AND `branch_id` = %s
			  AND `run_type` = 'K40 LAN Pull'
			  AND IFNULL(`device`, '') != ''
			GROUP BY `device`
			""",
			(SERVER_ROLE_BRANCH, cfg_branch_id),
			as_dict=True,
		):
			pull_attempt_map[r["device"]] = r

		staged_count_map: dict[str, int] = {}
		for r in frappe.db.sql(
			"""
			SELECT `device`, COUNT(*) AS cnt
			FROM `tabBiometric Punch Log`
			WHERE `branch_id` = %s
			  AND IFNULL(`device`, '') != ''
			GROUP BY `device`
			""",
			(cfg_branch_id,),
			as_dict=True,
		):
			staged_count_map[r["device"]] = cint(r["cnt"])

		# 3. Outbox status rollup (single grouped query)
		ob_group = frappe.db.sql(
			"""
			SELECT `status`, COUNT(*) AS cnt, MAX(`synced_at`) AS last_synced_at, MAX(`modified`) AS last_mod
			FROM `tabAttendance Sync Outbox`
			WHERE `branch_id` = %s
			GROUP BY `status`
			""",
			(cfg_branch_id,),
			as_dict=True,
		)
		for r in ob_group:
			st = (r.get("status") or "").strip()
			cnt = cint(r.get("cnt"))
			outbox_summary["Total"] += cnt
			if st == OUTBOX_STATUS_PENDING:
				outbox_summary["Pending"] += cnt
			elif st == OUTBOX_STATUS_SENDING:
				outbox_summary["Processing"] += cnt
			elif st == OUTBOX_STATUS_RETRY:
				outbox_summary["Retry"] += cnt
			elif st == OUTBOX_STATUS_SYNCED:
				outbox_summary["Delivered"] += cnt
				if r.get("last_synced_at"):
					cand = normalize_punch_time(r["last_synced_at"])
					if last_successful_delivery_at is None or cand > last_successful_delivery_at:
						last_successful_delivery_at = cand
					if last_cloud_comm_at is None or cand > last_cloud_comm_at:
						last_cloud_comm_at = cand
			elif st == OUTBOX_STATUS_FAILED:
				outbox_summary["Failed"] += cnt
			elif st == OUTBOX_STATUS_DEAD_LETTER:
				outbox_summary["Dead Letter"] += cnt

		# 4. Delivery & Cloud communication Run Logs (single bounded query)
		delivery_runs = frappe.db.sql(
			"""
			SELECT `run_type`, `status`, `started_at`, `records_synced`, `records_failed`, `message`
			FROM `tabAttendance Sync Run Log`
			WHERE `server_role` = %s
			  AND `branch_id` = %s
			  AND `run_type` IN ('Direct Push', 'Direct Retry', 'Outbox Batch Push', 'Watermark Sync')
			ORDER BY `started_at` DESC
			LIMIT 20
			""",
			(SERVER_ROLE_BRANCH, cfg_branch_id),
			as_dict=True,
		)

		latest_cloud_run_status = None
		for r in delivery_runs:
			rt = r.get("run_type")
			st = r.get("status")
			dt_run = normalize_punch_time(r["started_at"]) if r.get("started_at") else None
			if latest_cloud_run_status is None:
				latest_cloud_run_status = st
			if rt in ("Direct Push", "Direct Retry", "Outbox Batch Push") and dt_run:
				if last_delivery_attempt_at is None or dt_run > last_delivery_attempt_at:
					last_delivery_attempt_at = dt_run
				if st in ("Success", "Partial") and cint(r.get("records_synced") or 0) > 0:
					if last_successful_delivery_at is None or dt_run > last_successful_delivery_at:
						last_successful_delivery_at = dt_run
			if st in ("Success", "Partial") and dt_run:
				if last_cloud_comm_at is None or dt_run > last_cloud_comm_at:
					last_cloud_comm_at = dt_run
			if st == "Failed" and not latest_sync_error and r.get("message"):
				latest_sync_error = redact_sensitive_text(r.get("message"), max_length=260)

		# Fallback latest error from Outbox if none in recent Run Logs
		if not latest_sync_error:
			ob_err = frappe.db.sql(
				"""
				SELECT `last_error`
				FROM `tabAttendance Sync Outbox`
				WHERE `branch_id` = %s
				  AND `status` IN (%s, %s, %s)
				  AND IFNULL(`last_error`, '') != ''
				ORDER BY `modified` DESC
				LIMIT 1
				""",
				(cfg_branch_id, OUTBOX_STATUS_RETRY, OUTBOX_STATUS_FAILED, OUTBOX_STATUS_DEAD_LETTER),
				as_dict=True,
			)
			if ob_err:
				latest_sync_error = redact_sensitive_text(ob_err[0]["last_error"], max_length=260)

		# Derive observational Cloud connectivity state (never initiates live HTTP on passive read)
		if cfg["enabled"]:
			if not cfg["cloud_url"] or not cfg["credentials_configured"]:
				cloud_connectivity = "Incomplete Configuration"
			elif latest_cloud_run_status == "Failed":
				cloud_connectivity = "Degraded (Last Attempt Failed)"
			elif last_cloud_comm_at is not None:
				age_min = (ref_now - last_cloud_comm_at).total_seconds() / 60.0
				if age_min <= max(10, cfg["stale_device_alert_minutes"]):
					cloud_connectivity = "Healthy (Recent Sync)"
				else:
					cloud_connectivity = "Idle / Stale"
			else:
				cloud_connectivity = "No Recorded Cloud Communication"

		# Format local device telemetry
		configured_flash_warn = cint(cfg["flash_capacity_warn_threshold"] or 64000)
		max_skew_sec = max(1, cint(cfg["max_clock_skew_seconds"] or 120))
		for d in device_rows:
			cap = cint(d.get("device_log_capacity") or 0)
			cnt_logs = cint(d.get("device_log_count") or 0)
			cap_pct = round((cnt_logs / cap) * 100.0, 1) if cap > 0 else None

			if 1 <= configured_flash_warn <= 100:
				capacity_warning = cap_pct is not None and cap_pct >= configured_flash_warn
			else:
				if cap > 0:
					pct_80_threshold = max(1, int(cap * 0.80))
					eff_warn_count = min(configured_flash_warn, pct_80_threshold) if configured_flash_warn > 0 else pct_80_threshold
				else:
					eff_warn_count = max(1, configured_flash_warn)
				capacity_warning = cnt_logs >= eff_warn_count

			clock_drift_sec = None
			if d.get("last_device_time") and d.get("last_heartbeat_at"):
				try:
					clock_drift_sec = int(
						(
							normalize_punch_time(d["last_device_time"])
							- normalize_punch_time(d["last_heartbeat_at"])
						).total_seconds()
					)
				except Exception:
					clock_drift_sec = None

			pull_attempt_dt = (pull_attempt_map.get(d["name"]) or {}).get("last_pull_attempt_at") or d.get(
				"last_heartbeat_at"
			)

			devices_out.append(
				{
					"name": d["name"],
					"device_name": d.get("device_name") or d["name"],
					"device_model": d.get("device_model"),
					"serial_number": d.get("serial_number"),
					"enabled": bool(cint(d.get("enabled"))),
					"connection_status": (d.get("connection_status") or "Never Connected").strip(),
					"firmware_version": d.get("firmware_version") or "",
					"last_successful_pull_at": _format_site_dt(d.get("last_successful_pull_at")),
					"last_pull_attempt_at": _format_site_dt(pull_attempt_dt),
					"last_pulled_punch_time": _format_site_dt(d.get("last_pulled_punch_time")),
					"last_sync_watermark": _format_site_dt(d.get("last_sync_watermark")),
					"last_device_time": _format_site_dt(d.get("last_device_time")),
					"last_heartbeat_at": _format_site_dt(d.get("last_heartbeat_at")),
					"clock_drift_seconds": clock_drift_sec,
					"clock_skew_warning": clock_drift_sec is not None and abs(clock_drift_sec) > max_skew_sec,
					"device_user_count": cint(d.get("device_user_count") or 0),
					"device_log_count": cnt_logs,
					"device_log_capacity": cap,
					"capacity_percent": cap_pct,
					"capacity_warning": capacity_warning,
					"total_punches_ingested": cint(d.get("total_punches_ingested") or 0),
					"staged_punch_count": staged_count_map.get(d["name"], 0),
					"last_error": redact_sensitive_text(d.get("last_error"), max_length=240),
				}
			)

	connection_status = {
		"enabled": cfg["enabled"],
		"configured": cfg["configured"],
		"branch": cfg["branch"],
		"branch_id": cfg_branch_id,
		"cloud_url": cfg["cloud_url"],
		"credentials_configured": cfg["credentials_configured"],
		"cloud_connectivity": cloud_connectivity,
		"delivery_mode": cfg["delivery_mode"],
		"fallback_to_outbox_on_direct_failure": cfg["fallback_to_outbox_on_direct_failure"],
		"last_successful_cloud_comm_at": _format_site_dt(last_cloud_comm_at),
		"last_delivery_attempt_at": _format_site_dt(last_delivery_attempt_at),
		"last_successful_delivery_at": _format_site_dt(last_successful_delivery_at),
		"pending_outbox_count": outbox_summary["Pending"] + outbox_summary["Processing"] + outbox_summary["Retry"],
		"failed_delivery_count": outbox_summary["Failed"] + outbox_summary["Dead Letter"],
		"latest_sync_error": latest_sync_error,
	}

	worker_health = _collect_branch_worker_health(cfg_branch_id=cfg_branch_id, sync_enabled=bool(cfg["enabled"]))

	return {
		"status": "OK",
		"server_role": cfg["server_role"],
		"timezone": _get_display_timezone(),
		"reference_now": _format_site_dt(ref_now),
		"user": access["user"],
		"capabilities": _capabilities_for_branch(access, cfg),
		"worker_health": worker_health,
		"connection_status": connection_status,
		"outbox_summary": outbox_summary,
		"device_summary": {
			"total": len(devices_out),
			"enabled": sum(1 for d in devices_out if d["enabled"]),
			"disabled": sum(1 for d in devices_out if not d["enabled"]),
			"online": sum(1 for d in devices_out if d["enabled"] and d["connection_status"] == "Online"),
			"offline_or_stale": sum(
				1 for d in devices_out if d["enabled"] and d["connection_status"] != "Online"
			),
		},
		"devices": devices_out,
		"filter_options": {
			"devices": [{"name": d["name"], "label": f"{d['device_name']} ({d['serial_number']})"} for d in devices_out],
		},
	}


_STANDARD_FRAPPE_QUEUES = frozenset({"default", "short", "long"})


def _collect_branch_worker_health(*, cfg_branch_id: str | None, sync_enabled: bool) -> dict[str, Any]:
	"""Inspect live RQ background workers, Frappe scheduler state, and recent Local Branch cron runs.

	Strictly read-only and secret-free: strips bench path prefixes from queue names and
	never exposes hostnames, PIDs, Redis URLs, or credentials.
	"""
	redis_queue_ok = False
	workers_online = 0
	workers_busy = 0
	workers_idle = 0
	standard_queue_workers = 0
	queues_set: set[str] = set()

	try:
		from frappe.utils.background_jobs import get_queue, get_workers

		workers = get_workers() or []
		redis_queue_ok = True

		# Live RQ workers frequently return [] from w.queue_names() even while actively
		# registered on default/short/long queues; fall back to per-queue worker sets.
		worker_queue_fallback: dict[str, set[str]] = {}
		needs_queue_lookup = any(
			not (getattr(w, "queue_names", lambda: [])() or []) and getattr(w, "name", None)
			for w in workers
		)
		if needs_queue_lookup:
			for qn in ("default", "short", "long"):
				try:
					q_workers = get_workers(queue=get_queue(qn)) or []
					for qw in q_workers:
						wname = getattr(qw, "name", None)
						if wname:
							worker_queue_fallback.setdefault(str(wname), set()).add(qn)
				except Exception:
					pass

		for w in workers:
			try:
				state = str(w.get_state() or "").strip().lower()
			except Exception:
				state = ""

			try:
				raw_queues = w.queue_names() or []
			except Exception:
				raw_queues = []
			short_names = {str(q).split(":")[-1].strip() for q in raw_queues if q}
			wname = getattr(w, "name", None)
			if not short_names and wname and str(wname) in worker_queue_fallback:
				short_names.update(worker_queue_fallback[str(wname)])

			# Skip expired/ghost Redis worker entries with unknown state and no active queue or PID
			if state in ("", "?") and not short_names and not getattr(w, "pid", None):
				continue

			workers_online += 1
			if state == "busy":
				workers_busy += 1
			else:
				workers_idle += 1

			queues_set.update(short_names)
			if short_names & _STANDARD_FRAPPE_QUEUES:
				standard_queue_workers += 1
	except Exception:
		redis_queue_ok = False

	scheduler_enabled = False
	scheduler_active = False
	maintenance_mode = bool(cint((getattr(frappe, "conf", None) or {}).get("maintenance_mode", 0)))
	pause_scheduler = bool(cint((getattr(frappe, "conf", None) or {}).get("pause_scheduler", 0)))
	try:
		from frappe.utils.scheduler import is_scheduler_disabled, is_scheduler_inactive

		scheduler_enabled = not bool(is_scheduler_disabled(verbose=False))
		scheduler_active = not bool(is_scheduler_inactive(verbose=False))
	except Exception:
		scheduler_enabled = False
		scheduler_active = False

	last_poll_dt = None
	last_delivery_dt = None
	if cfg_branch_id:
		try:
			run_rows = frappe.db.sql(
				"""
				SELECT run_type, MAX(started_at) AS last_at
				FROM `tabAttendance Sync Run Log`
				WHERE server_role = %s AND branch_id = %s
				  AND run_type IN ('K40 LAN Pull', 'Outbox Batch Push', 'Direct Push', 'Direct Retry', 'Watermark Sync')
				GROUP BY run_type
				""",
				(SERVER_ROLE_BRANCH, cfg_branch_id),
				as_dict=True,
			)
			for r in run_rows:
				if not r.get("last_at"):
					continue
				dt_val = normalize_punch_time(r["last_at"])
				if r["run_type"] == "K40 LAN Pull":
					if last_poll_dt is None or dt_val > last_poll_dt:
						last_poll_dt = dt_val
				else:
					if last_delivery_dt is None or dt_val > last_delivery_dt:
						last_delivery_dt = dt_val
		except Exception:
			pass

	last_activity_dt = max((d for d in (last_poll_dt, last_delivery_dt) if d is not None), default=None)
	standard_queues_covered = sorted(queues_set & _STANDARD_FRAPPE_QUEUES)
	all_queues_covered = sorted(queues_set)

	if not redis_queue_ok:
		overall_status = "Stopped"
		tone = "red"
		status_label = "Redis Queue Unreachable"
		summary = "Cannot reach Redis Queue — background workers cannot execute scheduled LAN pulls or Cloud sync."
	elif maintenance_mode:
		overall_status = "Stopped"
		tone = "red"
		status_label = "Maintenance Mode"
		summary = "Site is in maintenance mode; background scheduler jobs are paused."
	elif standard_queue_workers == 0:
		overall_status = "Stopped" if sync_enabled else "Degraded"
		tone = "red" if sync_enabled else "amber"
		status_label = "No Active Workers"
		if workers_online == 0:
			summary = "0 active RQ workers detected — start bench workers (bench restart / supervisorctl) for automated 1-min polling & sync."
		else:
			summary = (
				f"{workers_online} worker(s) online on specialized queues, but 0 covering default/short/long "
				"queues required by biometric cron jobs."
			)
	elif not scheduler_active:
		overall_status = "Degraded"
		tone = "amber"
		status_label = "Scheduler Paused" if pause_scheduler else "Scheduler Disabled"
		summary = (
			f"{standard_queue_workers} worker(s) ready ({workers_online} total), but Frappe Scheduler is "
			f"{'paused' if pause_scheduler else 'disabled'} — run `bench enable-scheduler` to activate automatic sync."
		)
	else:
		overall_status = "Active"
		tone = "green"
		status_label = f"Workers Active ({standard_queue_workers} std / {workers_online} total)"
		q_txt = ", ".join(standard_queues_covered) if standard_queues_covered else "default"
		summary = (
			f"{workers_online} RQ worker(s) online ({workers_busy} busy, {workers_idle} idle) · "
			f"Scheduler active · Queues: {q_txt}"
		)

	return {
		"overall_status": overall_status,
		"tone": tone,
		"status_label": status_label,
		"summary": summary,
		"redis_queue_ok": redis_queue_ok,
		"workers_online": workers_online,
		"standard_queue_workers": standard_queue_workers,
		"workers_busy": workers_busy,
		"workers_idle": workers_idle,
		"standard_queues_covered": standard_queues_covered,
		"queues_covered": all_queues_covered,
		"scheduler_enabled": scheduler_enabled,
		"scheduler_active": scheduler_active,
		"pause_scheduler": pause_scheduler,
		"maintenance_mode": maintenance_mode,
		"last_poll_run_at": _format_site_dt(last_poll_dt),
		"last_delivery_run_at": _format_site_dt(last_delivery_dt),
		"last_scheduled_activity_at": _format_site_dt(last_activity_dt),
	}


# ----------------------------------------------------------------------
# D. Local Branch Outbox Monitoring (Filtered & Paginated)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_branch_outbox_records(
	branch_id: str | None = None,
	status: str | None = None,
	device: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	punch_uid: str | None = None,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
	reference_now: str | None = None,
) -> dict[str, Any]:
	"""Return bounded, paginated Outbox rows belonging strictly to the configured Local Branch."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=False, supplied_branch_id=branch_id)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	start_dt, end_dt = _validate_date_range(from_date, to_date)
	ref_now = normalize_punch_time(reference_now or now_datetime())

	clean_status = (status or "").strip()
	mapped_status: str | None = None
	if clean_status and clean_status != "All":
		if clean_status not in OUTBOX_STATUS_ALIAS_MAP:
			frappe.throw(_("Invalid Outbox status filter '{0}'.").format(clean_status), frappe.ValidationError)
		mapped_status = OUTBOX_STATUS_ALIAS_MAP[clean_status]

	clean_dev = _clean_optional_token(device, "device")
	clean_uid = _clean_optional_token(punch_uid, "punch_uid")

	cfg_branch_id = cfg["branch_id"]
	if not cfg_branch_id:
		return {
			"status": "OK",
			"timezone": _get_display_timezone(),
			"total": 0,
			"limit": eff_limit,
			"offset": eff_offset,
			"returned_count": 0,
			"has_more": False,
			"records": [],
		}

	if clean_dev:
		_assert_device_belongs_to_local_branch(clean_dev, cfg_branch_id)

	where: list[str] = ["`branch_id` = %s"]
	params: list[Any] = [cfg_branch_id]
	if mapped_status:
		where.append("`status` = %s")
		params.append(mapped_status)
	if clean_dev:
		where.append("`device` = %s")
		params.append(clean_dev)
	if start_dt:
		where.append("`punch_time` >= %s")
		params.append(start_dt)
	if end_dt:
		where.append("`punch_time` <= %s")
		params.append(end_dt)
	if clean_uid:
		where.append("`event_id` = %s")
		params.append(clean_uid)

	where_sql = " AND ".join(where)
	total_row = frappe.db.sql(
		f"SELECT COUNT(*) AS cnt FROM `tabAttendance Sync Outbox` WHERE {where_sql}",
		tuple(params),
		as_dict=True,
	)
	total = cint(total_row[0]["cnt"]) if total_row else 0

	rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `event_id`, `branch_id`, `device`, `device_serial_number`,
			`punch_log`, `punch_time`, `delivery_origin`, `status`,
			`cloud_inbox_id`, `cloud_punch_status`, `synced_at`,
			`retry_count`, `next_retry_at`, `last_http_status`,
			`last_error`, `creation`
		FROM `tabAttendance Sync Outbox`
		WHERE {where_sql}
		ORDER BY `punch_time` DESC, `creation` DESC
		LIMIT %s OFFSET %s
		""",
		(*params, eff_limit, eff_offset),
		as_dict=True,
	)

	records = []
	for r in rows:
		created_dt = normalize_punch_time(r["creation"]) if r.get("creation") else None
		age_sec = max(0, int((ref_now - created_dt).total_seconds())) if created_dt else None
		db_status = r.get("status")
		display_status = (
			"Processing"
			if db_status == OUTBOX_STATUS_SENDING
			else ("Delivered" if db_status == OUTBOX_STATUS_SYNCED else db_status)
		)
		records.append(
			{
				"name": r["name"],
				"event_id": r["event_id"],
				"device": r.get("device"),
				"device_serial_number": r.get("device_serial_number"),
				"punch_log": r.get("punch_log"),
				"punch_time": _format_site_dt(r.get("punch_time")),
				"delivery_origin": r.get("delivery_origin"),
				"status": db_status,
				"display_status": display_status,
				"cloud_inbox_id": r.get("cloud_inbox_id") or "",
				"cloud_punch_status": r.get("cloud_punch_status") or "",
				"synced_at": _format_site_dt(r.get("synced_at")),
				"retry_count": cint(r.get("retry_count") or 0),
				"next_retry_at": _format_site_dt(r.get("next_retry_at")),
				"last_http_status": cint(r.get("last_http_status") or 0) or None,
				"last_error": redact_sensitive_text(r.get("last_error"), max_length=260),
				"event_age_seconds": age_sec,
				"event_age_human": _format_age_human(age_sec),
				"can_retry": db_status in (OUTBOX_STATUS_FAILED, OUTBOX_STATUS_DEAD_LETTER),
			}
		)

	return {
		"status": "OK",
		"timezone": _get_display_timezone(),
		"total": total,
		"limit": eff_limit,
		"offset": eff_offset,
		"returned_count": len(records),
		"has_more": (eff_offset + eff_limit) < total,
		"records": records,
	}


# ----------------------------------------------------------------------
# E. Local Branch Punch Stream (Strictly Scoped to Configured Local Branch)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_branch_punch_stream(
	branch_id: str | None = None,
	device: str | None = None,
	status: str | None = None,
	source_channel: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	punch_uid: str | None = None,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
) -> dict[str, Any]:
	"""Return bounded locally staged Biometric Punch Log rows for the configured Local Branch only."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=False, supplied_branch_id=branch_id)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	start_dt, end_dt = _validate_date_range(from_date, to_date)

	clean_status = (status or "").strip()
	if clean_status not in VALID_BRANCH_PUNCH_STATUSES:
		frappe.throw(_("Invalid Punch status filter '{0}'.").format(clean_status), frappe.ValidationError)

	clean_channel = (source_channel or "").strip()
	if clean_channel not in VALID_SOURCE_CHANNELS:
		frappe.throw(_("Invalid source_channel filter '{0}'.").format(clean_channel), frappe.ValidationError)

	clean_dev = _clean_optional_token(device, "device")
	clean_uid = _clean_optional_token(punch_uid, "punch_uid")

	cfg_branch_id = cfg["branch_id"]
	if not cfg_branch_id:
		return {
			"status": "OK",
			"timezone": _get_display_timezone(),
			"total": 0,
			"limit": eff_limit,
			"offset": eff_offset,
			"returned_count": 0,
			"has_more": False,
			"records": [],
		}

	if clean_dev:
		_assert_device_belongs_to_local_branch(clean_dev, cfg_branch_id)

	where: list[str] = ["`branch_id` = %s"]
	params: list[Any] = [cfg_branch_id]
	if clean_dev:
		where.append("`device` = %s")
		params.append(clean_dev)
	if clean_status and clean_status != "All":
		where.append("`status` = %s")
		params.append(clean_status)
	if clean_channel and clean_channel != "All":
		where.append("`source_channel` = %s")
		params.append(clean_channel)
	if start_dt:
		where.append("`punch_time` >= %s")
		params.append(start_dt)
	if end_dt:
		where.append("`punch_time` <= %s")
		params.append(end_dt)
	if clean_uid:
		where.append("`punch_uid` = %s")
		params.append(clean_uid)

	where_sql = " AND ".join(where)
	total_row = frappe.db.sql(
		f"SELECT COUNT(*) AS cnt FROM `tabBiometric Punch Log` WHERE {where_sql}",
		tuple(params),
		as_dict=True,
	)
	total = cint(total_row[0]["cnt"]) if total_row else 0

	rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `punch_uid`, `device`, `device_serial_number`,
			`device_user_id`, `employee`, `punch_time`, `punch_state_code`,
			`source_channel`, `status`, `cloud_status`, `last_outcome_code`,
			`error_message`
		FROM `tabBiometric Punch Log`
		WHERE {where_sql}
		ORDER BY `punch_time` DESC, `creation` DESC
		LIMIT %s OFFSET %s
		""",
		(*params, eff_limit, eff_offset),
		as_dict=True,
	)

	# Never join unrelated Employee personal fields (email/phone/salary/national ID); expose only ID if resolved.
	records = []
	for r in rows:
		state_code = cint(r.get("punch_state_code") or 0)
		records.append(
			{
				"name": r["name"],
				"punch_uid": r["punch_uid"],
				"device": r.get("device"),
				"device_serial_number": r.get("device_serial_number"),
				"device_user_id": r.get("device_user_id"),
				"employee": r.get("employee") or "",
				"punch_time": _format_site_dt(r.get("punch_time")),
				"punch_state_code": state_code,
				"punch_state_label": _PUNCH_STATE_LABELS.get(state_code, f"State {state_code}"),
				"inferred_log_type": ZK_PUNCH_STATE_TO_LOG_TYPE.get(state_code, ""),
				"source_channel": r.get("source_channel"),
				"status": r.get("status"),
				"cloud_status": r.get("cloud_status") or "",
				"last_outcome_code": r.get("last_outcome_code") or "",
				"error_message": redact_sensitive_text(r.get("error_message"), max_length=240),
			}
		)

	return {
		"status": "OK",
		"timezone": _get_display_timezone(),
		"total": total,
		"limit": eff_limit,
		"offset": eff_offset,
		"returned_count": len(records),
		"has_more": (eff_offset + eff_limit) < total,
		"records": records,
	}


# ----------------------------------------------------------------------
# F. Local Branch Run History (Pull, Delivery, USB Import)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_branch_run_history(
	branch_id: str | None = None,
	run_type: str | None = None,
	device: str | None = None,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
) -> dict[str, Any]:
	"""Return bounded Local Branch Attendance Sync Run Log records for the configured branch."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=False, supplied_branch_id=branch_id)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	start_dt, end_dt = _validate_date_range(from_date, to_date)

	clean_rt = (run_type or "").strip()
	if clean_rt not in VALID_BRANCH_RUN_TYPES:
		frappe.throw(_("Invalid run_type filter '{0}'.").format(clean_rt), frappe.ValidationError)

	clean_status = (status or "").strip()
	if clean_status not in VALID_RUN_LOG_STATUSES:
		frappe.throw(_("Invalid run status filter '{0}'.").format(clean_status), frappe.ValidationError)

	clean_dev = _clean_optional_token(device, "device")
	cfg_branch_id = cfg["branch_id"]
	if not cfg_branch_id:
		return {
			"status": "OK",
			"timezone": _get_display_timezone(),
			"total": 0,
			"limit": eff_limit,
			"offset": eff_offset,
			"returned_count": 0,
			"has_more": False,
			"records": [],
		}

	if clean_dev:
		_assert_device_belongs_to_local_branch(clean_dev, cfg_branch_id)

	where: list[str] = ["`server_role` = %s", "`branch_id` = %s"]
	params: list[Any] = [SERVER_ROLE_BRANCH, cfg_branch_id]
	if clean_rt and clean_rt != "All":
		where.append("`run_type` = %s")
		params.append(clean_rt)
	if clean_dev:
		where.append("`device` = %s")
		params.append(clean_dev)
	if clean_status and clean_status != "All":
		where.append("`status` = %s")
		params.append(clean_status)
	if start_dt:
		where.append("`started_at` >= %s")
		params.append(start_dt)
	if end_dt:
		where.append("`started_at` <= %s")
		params.append(end_dt)

	where_sql = " AND ".join(where)
	total_row = frappe.db.sql(
		f"SELECT COUNT(*) AS cnt FROM `tabAttendance Sync Run Log` WHERE {where_sql}",
		tuple(params),
		as_dict=True,
	)
	total = cint(total_row[0]["cnt"]) if total_row else 0

	rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `run_type`, `branch_id`, `device`, `status`,
			`started_at`, `duration_ms`, `records_fetched`, `records_new`,
			`records_synced`, `records_failed`, `message`
		FROM `tabAttendance Sync Run Log`
		WHERE {where_sql}
		ORDER BY `started_at` DESC, `creation` DESC
		LIMIT %s OFFSET %s
		""",
		(*params, eff_limit, eff_offset),
		as_dict=True,
	)

	records = [
		{
			"name": r["name"],
			"run_type": r.get("run_type"),
			"branch_id": r.get("branch_id") or "",
			"device": r.get("device") or "",
			"status": r.get("status"),
			"started_at": _format_site_dt(r.get("started_at")),
			"ended_at": _compute_ended_at(r.get("started_at"), r.get("duration_ms")),
			"duration_ms": cint(r.get("duration_ms") or 0),
			"records_fetched": cint(r.get("records_fetched") or 0),
			"records_new": cint(r.get("records_new") or 0),
			"records_synced": cint(r.get("records_synced") or 0),
			"records_failed": cint(r.get("records_failed") or 0),
			"message": redact_sensitive_text(r.get("message"), max_length=320),
		}
		for r in rows
	]

	return {
		"status": "OK",
		"timezone": _get_display_timezone(),
		"total": total,
		"limit": eff_limit,
		"offset": eff_offset,
		"returned_count": len(records),
		"has_more": (eff_offset + eff_limit) < total,
		"records": records,
	}


# ----------------------------------------------------------------------
# C & D. Safe Local Branch Operational Actions (POST ONLY, System Manager)
# ----------------------------------------------------------------------
@frappe.whitelist(methods=["POST"])
def pull_branch_device_now(device_name: str) -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``zk_pull.pull_device_punches_now()``."""
	cfg = _load_local_branch_config(require_enabled=True)
	_assert_branch_dashboard_access(cfg, system_manager_only=True)
	dev = _assert_device_belongs_to_local_branch(device_name, cfg["branch_id"])
	return zk_pull.pull_device_punches_now(dev["name"])


@frappe.whitelist(methods=["POST"])
def refresh_branch_device_status(device_name: str) -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to read-only ``zk_pull.test_device_connection()``."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=True)
	dev = _assert_device_belongs_to_local_branch(device_name, cfg["branch_id"])
	return zk_pull.test_device_connection(dev["name"])


@frappe.whitelist(methods=["POST"])
def test_branch_cloud_connectivity() -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``transport.test_cloud_connection()``."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=True)
	return transport.test_cloud_connection()


@frappe.whitelist(methods=["POST"])
def retry_branch_outbox_entries(
	event_ids: list[str] | str | None = None,
	include_dead_letter: int = 0,
	limit: int = 50,
	note: str = "Branch Dashboard Outbox Recovery",
) -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``outbox.retry_failed_outbox_entries()``."""
	cfg = _load_local_branch_config(require_enabled=False)
	_assert_branch_dashboard_access(cfg, system_manager_only=True)
	cfg_branch_id = cfg["branch_id"]
	if not cfg_branch_id:
		frappe.throw(_("Local Branch is not configured in Attendance Sync Config."), frappe.ValidationError)

	parsed_ids = _parse_id_list(event_ids, "event_ids", max_items=100, required=False)
	bounded_limit = max(1, min(100, cint(limit or 50)))

	# Enforce configured Local Branch ownership on explicit event_ids before delegating
	if parsed_ids:
		ph = ", ".join(["%s"] * len(parsed_ids))
		rows = frappe.db.sql(
			f"SELECT `name`, `branch_id` FROM `tabAttendance Sync Outbox` WHERE `name` IN ({ph})",
			tuple(parsed_ids),
			as_dict=True,
		)
		if len(rows) != len(parsed_ids) or any((r.get("branch_id") or "").strip() != cfg_branch_id for r in rows):
			frappe.throw(
				_("One or more Outbox event_ids do not belong to the configured Local Branch."),
				frappe.PermissionError,
			)
	else:
		# Restrict bulk retry strictly to this branch's eligible rows
		allowed_st = (
			(OUTBOX_STATUS_FAILED, OUTBOX_STATUS_DEAD_LETTER)
			if cint(include_dead_letter)
			else (OUTBOX_STATUS_FAILED,)
		)
		st_ph = ", ".join(["%s"] * len(allowed_st))
		branch_ids = [
			r[0]
			for r in frappe.db.sql(
				f"""
				SELECT `name`
				FROM `tabAttendance Sync Outbox`
				WHERE `branch_id` = %s
				  AND `status` IN ({st_ph})
				ORDER BY `punch_time` ASC, `creation` ASC
				LIMIT %s
				""",
				(cfg_branch_id, *allowed_st, bounded_limit),
			)
		]
		if not branch_ids:
			return {
				"status": "OK",
				"actor": frappe.session.user,
				"recovered_count": 0,
				"recovered_event_ids": [],
				"skipped": [],
				"run_log": None,
			}
		parsed_ids = branch_ids

	clean_note = redact_sensitive_text(note or "Branch Dashboard Outbox Recovery", max_length=250)
	res = outbox.retry_failed_outbox_entries(
		event_ids=parsed_ids,
		include_dead_letter=bool(cint(include_dead_letter)),
		limit=bounded_limit,
		note=clean_note,
	)
	frappe.db.commit()
	return res


@frappe.whitelist(methods=["POST"])
def trigger_branch_delivery_now() -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``sync_scheduler.trigger_branch_sync_now()``."""
	cfg = _load_local_branch_config(require_enabled=True)
	_assert_branch_dashboard_access(cfg, system_manager_only=True)
	return sync_scheduler.trigger_branch_sync_now()
