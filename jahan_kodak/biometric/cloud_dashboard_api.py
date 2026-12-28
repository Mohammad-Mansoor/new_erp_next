# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Cloud HQ Attendance Sync Monitor — Backend API (Phase 5).

Strict architectural boundaries:
- Strictly ``Cloud (HQ)`` only (rejects ``Local Branch`` with ``frappe.PermissionError``).
- Enforces server-side RBAC (``System Manager``, ``HR Manager``, or ``Administrator``) and
  branch-level access isolation (``User.branch_id`` and ``User Permission`` on ``Branch``)
  so a branch-scoped user can never read or mutate another branch's records via URL/API tampering.
- Never exposes API keys, API secrets, HMAC keys, device comm keys, or passwords; all error
  messages pass through ``redact_sensitive_text()``.
- Reuses existing Phase 1-4 services without duplicating business logic:
  - ``inbox.retry_failed_inbox_entries()``
  - ``processor.reprocess_biometric_punches()``
  - ``sync_scheduler.trigger_cloud_inbox_now()``
  - ``attendance_completion.get_shift_watermark_diagnostics()``
  - ``attendance_completion.trigger_shift_watermark_advance()``
  - ``attendance_completion.get_attendance_completion_exceptions()``
  - ``attendance_completion.refresh_unassigned_biometric_checkin_shifts()``
  - ``attendance_completion.requeue_skipped_biometric_checkins()``
- CRITICAL HRMS BOUNDARY: NEVER exposes or invokes ``run_cloud_auto_attendance()`` or
  ``ShiftType.process_auto_attendance()``. Manual watermark advancement advances
  ``Shift Type.last_sync_of_checkin`` only; HRMS retains exclusive Auto Attendance execution.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, get_system_timezone, now_datetime

from jahan_kodak.biometric import attendance_completion, inbox, processor, sync_scheduler
from jahan_kodak.biometric.constants import (
	INBOX_STATUS_DEAD_LETTER,
	INBOX_STATUS_FAILED,
	INBOX_STATUS_PROCESSED,
	INBOX_STATUS_PROCESSING,
	INBOX_STATUS_RECEIVED,
	INBOX_STATUS_RETRY,
	PUNCH_STATUS_DUPLICATE,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_INACTIVE,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_UNMAPPED,
	SERVER_ROLE_CLOUD,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.watermark import UNPROCESSED_INBOX_STATUSES

PAGE_NAME = "cloud-attendance-sync-monitor"
DEFAULT_TIMEZONE = "Asia/Kabul"

AUTHORIZED_CLOUD_MONITOR_ROLES = frozenset({"System Manager", "HR Manager"})
SYSTEM_MANAGER_ROLES = frozenset({"System Manager"})

DEFAULT_PAGE_LIMIT = 25
MAX_PAGE_LIMIT = 100
MAX_DATE_RANGE_DAYS = 365
MAX_SEARCH_LEN = 120

VALID_INBOX_STATUS_FILTERS = frozenset(
	{
		"",
		"All",
		INBOX_STATUS_RECEIVED,
		"Pending",  # Alias for actionable queue (Received + Retry)
		INBOX_STATUS_PROCESSING,
		INBOX_STATUS_PROCESSED,
		INBOX_STATUS_RETRY,
		INBOX_STATUS_FAILED,
		INBOX_STATUS_DEAD_LETTER,
		"Duplicate",
	}
)

VALID_RUN_LOG_STATUS_FILTERS = frozenset({"", "All", "Success", "Partial", "Failed"})
VALID_RUN_LOG_TYPE_FILTERS = frozenset(
	{
		"",
		"All",
		"Cloud Batch Receive",
		"Cloud Inbox Process",
		"Watermark Sync",
		"Shift Watermark Advance",
		"Log Retention",
		"USB Import",
	}
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/\- ]{1,120}$")


# ----------------------------------------------------------------------
# Timezone, Validation & Redaction Helpers
# ----------------------------------------------------------------------
def _get_display_timezone() -> str:
	try:
		tz = (get_system_timezone() or DEFAULT_TIMEZONE).strip()
		return tz or DEFAULT_TIMEZONE
	except Exception:
		return DEFAULT_TIMEZONE


def _format_site_dt(value: Any) -> str | None:
	"""Format naive/aware datetimes consistently in Asia/Kabul site timezone."""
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
				frappe.throw(_("{0} must be valid JSON list.").format(label), frappe.ValidationError)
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
# Server Role, RBAC & Branch Isolation Enforcement
# ----------------------------------------------------------------------
def _assert_cloud_server_role(*, require_enabled: bool = False) -> dict[str, Any]:
	"""Verify this site is configured as Cloud (HQ) and return safe non-secret config metadata."""
	enabled = cint(frappe.db.get_single_value("Attendance Sync Config", "enabled") or 0)
	server_role = (frappe.db.get_single_value("Attendance Sync Config", "server_role") or "").strip()
	if server_role != SERVER_ROLE_CLOUD:
		frappe.throw(
			_("Cloud Attendance Sync Monitor is only available when Server Role is '{0}'.").format(
				SERVER_ROLE_CLOUD
			),
			frappe.PermissionError,
		)
	if require_enabled and not enabled:
		frappe.throw(_("Attendance Sync is disabled in Attendance Sync Config."), frappe.ValidationError)
	return {
		"enabled": enabled,
		"server_role": server_role,
		"auto_advance_shift_last_sync": cint(
			frappe.db.get_single_value("Attendance Sync Config", "auto_advance_shift_last_sync") or 0
		),
		"stale_device_alert_minutes": cint(
			frappe.db.get_single_value("Attendance Sync Config", "stale_device_alert_minutes") or 30
		),
		"log_retention_days": cint(
			frappe.db.get_single_value("Attendance Sync Config", "log_retention_days") or 30
		),
	}


def _assert_cloud_dashboard_access(*, system_manager_only: bool = False) -> dict[str, Any]:
	"""Enforce authenticated user, Cloud HQ dashboard RBAC, and server-side branch scope."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required to access Cloud Attendance Sync Monitor."), frappe.PermissionError)

	roles = set(frappe.get_roles(user))
	is_admin = user == "Administrator"
	is_sys_mgr = is_admin or ("System Manager" in roles)
	is_hr_mgr = is_admin or ("HR Manager" in roles)

	if system_manager_only:
		if not is_sys_mgr:
			frappe.throw(_("Only System Manager may perform this Cloud HQ operation."), frappe.PermissionError)
	else:
		if not is_admin and not (roles & AUTHORIZED_CLOUD_MONITOR_ROLES):
			frappe.throw(
				_("Only System Manager or HR Manager may access Cloud Attendance Sync Monitor."),
				frappe.PermissionError,
			)

	allowed_branch_ids = _resolve_user_allowed_branch_ids(user, is_admin=is_admin)
	return {
		"user": user,
		"is_admin": is_admin,
		"is_system_manager": is_sys_mgr,
		"is_hr_manager": is_hr_mgr,
		"branch_scoped": allowed_branch_ids is not None,
		"allowed_branch_ids": allowed_branch_ids,  # None => unrestricted across all branches
	}


def _resolve_user_allowed_branch_ids(user: str, *, is_admin: bool) -> list[str] | None:
	"""Resolve trusted server-side branch restriction for a Cloud HQ user.

	Uses existing Jahan Kodak conventions:
	1. ``User.branch_id`` if populated on the logged-in user.
	2. Frappe ``User Permission`` rows where ``allow = 'Branch'`` (mapped to ``branch_id``
	   via ``Biometric Device`` / ``Branch`` naming) if present.
	Returns ``None`` when the user is unrestricted across all branches.
	"""
	if is_admin:
		return None

	restricted: set[str] = set()
	has_restriction = False

	if frappe.db.has_column("User", "branch_id"):
		user_branch_id = (frappe.db.get_value("User", user, "branch_id") or "").strip()
		if user_branch_id:
			has_restriction = True
			restricted.add(user_branch_id)

	up_branches = frappe.get_all(
		"User Permission",
		filters={"user": user, "allow": "Branch"},
		pluck="for_value",
		ignore_permissions=True,
	)
	if up_branches:
		has_restriction = True
		clean_branch_names = [b.strip() for b in up_branches if (b or "").strip()]
		if clean_branch_names:
			dev_bids = frappe.get_all(
				"Biometric Device",
				filters={"branch": ["in", clean_branch_names]},
				pluck="branch_id",
				ignore_permissions=True,
			)
			for bid in dev_bids:
				if (bid or "").strip():
					restricted.add(bid.strip())
			# Also allow direct match when Branch.name == branch_id
			for bn in clean_branch_names:
				restricted.add(bn)

	if not has_restriction:
		return None
	return sorted(restricted)


def _enforce_branch_filter(
	requested_branch_id: str | None,
	access: dict[str, Any],
) -> tuple[str | None, list[str] | None]:
	"""Validate ``requested_branch_id`` against the user's server-derived branch scope.

	Returns ``(effective_single_branch_id, allowed_branch_id_list_or_None)``.
	Raises ``frappe.PermissionError`` if a branch-scoped user attempts to access another branch.
	"""
	clean_req = _clean_optional_token(requested_branch_id, "branch_id")
	allowed = access["allowed_branch_ids"]

	if allowed is None:
		return clean_req, None

	if clean_req:
		if clean_req not in allowed:
			frappe.throw(
				_("You do not have permission to access branch '{0}'.").format(clean_req),
				frappe.PermissionError,
			)
		return clean_req, [clean_req]

	if len(allowed) == 1:
		return allowed[0], allowed
	return None, allowed


def _enforce_device_scope(device_filter: str | None, allowed_branches: list[str] | None) -> str | None:
	clean_dev = _clean_optional_token(device_filter, "device")
	if not clean_dev:
		return None
	if allowed_branches is None:
		return clean_dev

	dev_row = frappe.db.get_value(
		"Biometric Device",
		clean_dev,
		["name", "branch_id"],
		as_dict=True,
	)
	if not dev_row:
		dev_row = frappe.db.get_value(
			"Biometric Device",
			{"serial_number": clean_dev},
			["name", "branch_id"],
			as_dict=True,
		)
	if not dev_row or (dev_row.get("branch_id") or "").strip() not in allowed_branches:
		frappe.throw(
			_("You do not have permission to access device '{0}'.").format(clean_dev),
			frappe.PermissionError,
		)
	return dev_row["name"]


def _append_branch_sql_filter(
	where: list[str],
	params: list[Any],
	column_expr: str,
	single_branch: str | None,
	allowed_branches: list[str] | None,
) -> None:
	if single_branch:
		where.append(f"{column_expr} = %s")
		params.append(single_branch)
	elif allowed_branches is not None:
		if not allowed_branches:
			where.append("1 = 0")
		else:
			ph = ", ".join(["%s"] * len(allowed_branches))
			where.append(f"{column_expr} IN ({ph})")
			params.extend(allowed_branches)


def _capabilities_for_access(access: dict[str, Any], cfg: dict[str, Any]) -> dict[str, bool]:
	enabled = bool(cfg["enabled"])
	is_sys = access["is_system_manager"]
	is_unscoped = not access["branch_scoped"]
	can_hr_recover = enabled and (access["is_system_manager"] or access["is_hr_manager"])
	return {
		"can_view": True,
		"can_retry_inbox": is_sys,
		"can_trigger_inbox_tick": enabled and is_sys and is_unscoped,
		"can_reprocess_punches": can_hr_recover,
		"can_refresh_checkin_shifts": can_hr_recover,
		"can_requeue_skipped_checkins": can_hr_recover,
		"can_advance_shift_watermarks": enabled and is_sys and is_unscoped and bool(cfg["auto_advance_shift_last_sync"]),
		# Explicitly NEVER allowed from dashboard UI per Phase 5 Section 5E
		"can_run_hrms_auto_attendance": False,
	}


# ----------------------------------------------------------------------
# A. Cloud HQ Overview, Fleet & Branch Health
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_cloud_dashboard_overview(
	branch_id: str | None = None,
	device: str | None = None,
	reference_now: str | None = None,
) -> dict[str, Any]:
	"""Return Cloud HQ fleet health, branch/device rollup, inbox summary, and capabilities."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	cfg = _assert_cloud_server_role(require_enabled=False)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	scoped_device = _enforce_device_scope(device, allowed_branches)
	ref_now = normalize_punch_time(reference_now or now_datetime())
	stale_minutes = max(5, cint(cfg["stale_device_alert_minutes"] or 30))
	stale_cutoff = ref_now - timedelta(minutes=stale_minutes)

	# 1. Registered Branches from Cloud Branch Master (NEVER read api_key or api_secret!)
	cbm_where: list[str] = ["1 = 1"]
	cbm_params: list[Any] = []
	_append_branch_sql_filter(cbm_where, cbm_params, "`branch_id`", single_branch, allowed_branches)

	branch_rows = []
	if frappe.db.exists("DocType", "Cloud Branch Master"):
		branch_rows = frappe.db.sql(
			f"""
			SELECT `name`, `branch_id`, `is_active`
			FROM `tabCloud Branch Master`
			WHERE {" AND ".join(cbm_where)}
			ORDER BY `branch_id` ASC
			""",
			tuple(cbm_params),
			as_dict=True,
		)

	# 2. Registered Biometric Devices (NEVER read comm_key, ip_address, or credentials!)
	dev_where: list[str] = ["1 = 1"]
	dev_params: list[Any] = []
	_append_branch_sql_filter(dev_where, dev_params, "`branch_id`", single_branch, allowed_branches)
	if scoped_device:
		dev_where.append("`name` = %s")
		dev_params.append(scoped_device)

	device_rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `device_name`, `device_model`, `serial_number`,
			`branch`, `branch_id`, `enabled`, `connection_status`,
			`last_delivery_mode`, `last_heartbeat_at`, `last_successful_pull_at`,
			`last_sync_watermark`, `device_log_count`, `device_log_capacity`,
			`total_punches_ingested`, `last_error`
		FROM `tabBiometric Device`
		WHERE {" AND ".join(dev_where)}
		ORDER BY `branch_id` ASC, `device_name` ASC
		""",
		tuple(dev_params),
		as_dict=True,
	)

	# 3. Aggregated Inbox counts by (branch_id, status) — single grouped query (no N+1)
	ib_where: list[str] = ["1 = 1"]
	ib_params: list[Any] = []
	_append_branch_sql_filter(ib_where, ib_params, "`branch_id`", single_branch, allowed_branches)
	if scoped_device:
		ib_where.append("`device` = %s")
		ib_params.append(scoped_device)

	inbox_group_rows = frappe.db.sql(
		f"""
		SELECT
			IFNULL(`branch_id`, '') AS branch_id,
			`status`,
			COUNT(*) AS cnt,
			MAX(`processed_at`) AS last_processed_at,
			MAX(`received_at`) AS last_received_at
		FROM `tabAttendance Sync Inbox`
		WHERE {" AND ".join(ib_where)}
		GROUP BY IFNULL(`branch_id`, ''), `status`
		""",
		tuple(ib_params),
		as_dict=True,
	)

	dup_count_rows = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt
		FROM `tabAttendance Sync Inbox`
		WHERE {" AND ".join(ib_where)}
		  AND `punch_outcome` = 'DEBOUNCE_SUPPRESSED'
		""",
		tuple(ib_params),
		as_dict=True,
	)
	inbox_duplicates = cint(dup_count_rows[0]["cnt"]) if dup_count_rows else 0

	# 4. Latest synchronization error per branch from Inbox (bounded)
	err_where = [*ib_where, "`status` IN (%s, %s, %s)", "IFNULL(`last_error`, '') != ''"]
	err_params = [*ib_params, INBOX_STATUS_RETRY, INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER]
	latest_inbox_errors = frappe.db.sql(
		f"""
		SELECT `name`, `branch_id`, `device`, `device_serial_number`, `status`, `last_error`, `modified`
		FROM `tabAttendance Sync Inbox`
		WHERE {" AND ".join(err_where)}
		ORDER BY `modified` DESC
		LIMIT 20
		""",
		tuple(err_params),
		as_dict=True,
	)

	# 5. Latest Cloud Run Log summary per branch (last successful sync & latest error)
	rl_where: list[str] = ["`server_role` = %s"]
	rl_params: list[Any] = [SERVER_ROLE_CLOUD]
	_append_branch_sql_filter(rl_where, rl_params, "`branch_id`", single_branch, allowed_branches)
	if scoped_device:
		rl_where.append("`device` = %s")
		rl_params.append(scoped_device)

	run_summary_rows = frappe.db.sql(
		f"""
		SELECT
			IFNULL(`branch_id`, '') AS branch_id,
			MAX(CASE WHEN `status` IN ('Success', 'Partial') THEN `started_at` END) AS last_success_run_at,
			MAX(CASE WHEN `status` = 'Failed' THEN `started_at` END) AS last_failed_run_at
		FROM `tabAttendance Sync Run Log`
		WHERE {" AND ".join(rl_where)}
		GROUP BY IFNULL(`branch_id`, '')
		""",
		tuple(rl_params),
		as_dict=True,
	)

	# Build per-branch map without N+1 queries
	inbox_counts: dict[str, int] = {
		INBOX_STATUS_RECEIVED: 0,
		INBOX_STATUS_RETRY: 0,
		"Pending": 0,
		INBOX_STATUS_PROCESSING: 0,
		INBOX_STATUS_PROCESSED: 0,
		INBOX_STATUS_FAILED: 0,
		INBOX_STATUS_DEAD_LETTER: 0,
		"Duplicate": inbox_duplicates,
		"Total": 0,
	}

	branch_stats: dict[str, dict[str, Any]] = {}
	for b in branch_rows:
		bid = (b["branch_id"] or "").strip()
		if not bid:
			continue
		branch_stats[bid] = {
			"branch_id": bid,
			"is_active": bool(cint(b.get("is_active"))),
			"registered_in_cbm": True,
			"device_count": 0,
			"enabled_device_count": 0,
			"online_device_count": 0,
			"stale_or_offline_device_count": 0,
			"pending_inbox_count": 0,
			"failed_inbox_count": 0,
			"processed_inbox_count": 0,
			"last_successful_sync_at": None,
			"latest_error": None,
		}

	for d in device_rows:
		bid = (d.get("branch_id") or "").strip()
		if not bid:
			continue
		st = branch_stats.setdefault(
			bid,
			{
				"branch_id": bid,
				"is_active": False,
				"registered_in_cbm": False,
				"device_count": 0,
				"enabled_device_count": 0,
				"online_device_count": 0,
				"stale_or_offline_device_count": 0,
				"pending_inbox_count": 0,
				"failed_inbox_count": 0,
				"processed_inbox_count": 0,
				"last_successful_sync_at": None,
				"latest_error": None,
			},
		)
		st["device_count"] += 1
		is_en = bool(cint(d.get("enabled")))
		if is_en:
			st["enabled_device_count"] += 1
			hb = d.get("last_heartbeat_at")
			conn = (d.get("connection_status") or "").strip()
			if conn == "Online" and hb and normalize_punch_time(hb) >= stale_cutoff:
				st["online_device_count"] += 1
			else:
				st["stale_or_offline_device_count"] += 1
		if d.get("last_error") and not st["latest_error"]:
			st["latest_error"] = redact_sensitive_text(d.get("last_error"), max_length=240)

	last_global_success_dt: datetime | None = None
	for r in inbox_group_rows:
		st_name = (r.get("status") or "").strip()
		cnt = cint(r.get("cnt"))
		bid = (r.get("branch_id") or "").strip()
		if st_name in inbox_counts:
			inbox_counts[st_name] += cnt
		inbox_counts["Total"] += cnt
		if st_name in (INBOX_STATUS_RECEIVED, INBOX_STATUS_RETRY):
			inbox_counts["Pending"] += cnt

		if st_name == INBOX_STATUS_PROCESSED and r.get("last_processed_at"):
			dt_proc = normalize_punch_time(r["last_processed_at"])
			if last_global_success_dt is None or dt_proc > last_global_success_dt:
				last_global_success_dt = dt_proc

		if bid:
			bst = branch_stats.setdefault(
				bid,
				{
					"branch_id": bid,
					"is_active": False,
					"registered_in_cbm": False,
					"device_count": 0,
					"enabled_device_count": 0,
					"online_device_count": 0,
					"stale_or_offline_device_count": 0,
					"pending_inbox_count": 0,
					"failed_inbox_count": 0,
					"processed_inbox_count": 0,
					"last_successful_sync_at": None,
					"latest_error": None,
				},
			)
			if st_name in (INBOX_STATUS_RECEIVED, INBOX_STATUS_RETRY, INBOX_STATUS_PROCESSING):
				bst["pending_inbox_count"] += cnt
			elif st_name in (INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER):
				bst["failed_inbox_count"] += cnt
			elif st_name == INBOX_STATUS_PROCESSED:
				bst["processed_inbox_count"] += cnt
				if r.get("last_processed_at"):
					cand_dt = normalize_punch_time(r["last_processed_at"])
					prev = bst["last_successful_sync_at"]
					if prev is None or cand_dt > prev:
						bst["last_successful_sync_at"] = cand_dt

	for r in run_summary_rows:
		bid = (r.get("branch_id") or "").strip()
		dt_ok = normalize_punch_time(r["last_success_run_at"]) if r.get("last_success_run_at") else None
		if dt_ok and (last_global_success_dt is None or dt_ok > last_global_success_dt):
			last_global_success_dt = dt_ok
		if bid and bid in branch_stats and dt_ok:
			prev = branch_stats[bid]["last_successful_sync_at"]
			if prev is None or dt_ok > prev:
				branch_stats[bid]["last_successful_sync_at"] = dt_ok

	formatted_errors: list[dict[str, Any]] = []
	for err in latest_inbox_errors:
		bid = (err.get("branch_id") or "").strip()
		safe_err = redact_sensitive_text(err.get("last_error"), max_length=240)
		if bid and bid in branch_stats and not branch_stats[bid]["latest_error"]:
			branch_stats[bid]["latest_error"] = safe_err
		formatted_errors.append(
			{
				"event_id": err["name"],
				"branch_id": bid,
				"device": err.get("device"),
				"device_serial_number": err.get("device_serial_number"),
				"status": err.get("status"),
				"error": safe_err,
				"timestamp": _format_site_dt(err.get("modified")),
			}
		)

	# Compute device communication metrics
	enabled_devices = 0
	disabled_devices = 0
	recent_comm_devices = 0
	stale_comm_devices = 0
	formatted_devices: list[dict[str, Any]] = []
	for d in device_rows:
		is_en = bool(cint(d.get("enabled")))
		hb_dt = normalize_punch_time(d["last_heartbeat_at"]) if d.get("last_heartbeat_at") else None
		conn = (d.get("connection_status") or "Never Connected").strip()
		is_recent = is_en and conn == "Online" and hb_dt is not None and hb_dt >= stale_cutoff
		is_stale = is_en and not is_recent
		if is_en:
			enabled_devices += 1
			if is_recent:
				recent_comm_devices += 1
			else:
				stale_comm_devices += 1
		else:
			disabled_devices += 1
		cap = cint(d.get("device_log_capacity") or 0)
		cnt_logs = cint(d.get("device_log_count") or 0)
		formatted_devices.append(
			{
				"name": d["name"],
				"device_name": d.get("device_name") or d["name"],
				"device_model": d.get("device_model"),
				"serial_number": d.get("serial_number"),
				"branch": d.get("branch"),
				"branch_id": d.get("branch_id"),
				"enabled": is_en,
				"connection_status": conn,
				"communication_health": "Disabled" if not is_en else ("Recent" if is_recent else "Stale"),
				"last_delivery_mode": d.get("last_delivery_mode") or "",
				"last_heartbeat_at": _format_site_dt(d.get("last_heartbeat_at")),
				"last_successful_pull_at": _format_site_dt(d.get("last_successful_pull_at")),
				"last_sync_watermark": _format_site_dt(d.get("last_sync_watermark")),
				"device_log_count": cnt_logs,
				"device_log_capacity": cap,
				"capacity_percent": round((cnt_logs / cap) * 100.0, 1) if cap > 0 else None,
				"total_punches_ingested": cint(d.get("total_punches_ingested") or 0),
				"last_error": redact_sensitive_text(d.get("last_error"), max_length=240),
			}
		)

	branches_list = []
	for bid in sorted(branch_stats.keys()):
		item = dict(branch_stats[bid])
		item["last_successful_sync_at"] = _format_site_dt(item["last_successful_sync_at"])
		branches_list.append(item)

	fleet_health = {
		"total_registered_branches": len(branch_rows),
		"active_branches": sum(1 for b in branch_rows if cint(b.get("is_active")) == 1),
		"inactive_branches": sum(1 for b in branch_rows if cint(b.get("is_active")) == 0),
		"total_devices": len(device_rows),
		"enabled_devices": enabled_devices,
		"disabled_devices": disabled_devices,
		"devices_recent_comm": recent_comm_devices,
		"devices_stale_comm": stale_comm_devices,
		"branches_with_pending_sync": sum(1 for b in branches_list if b["pending_inbox_count"] > 0),
		"branches_with_delivery_failures": sum(1 for b in branches_list if b["failed_inbox_count"] > 0),
		"last_successful_sync_at": _format_site_dt(last_global_success_dt),
		"latest_error_count": len(formatted_errors),
	}

	# Available filter options (respecting branch scope)
	filter_branches = [b["branch_id"] for b in branches_list]
	filter_devices = [{"name": d["name"], "label": f"{d['device_name']} ({d['serial_number']})"} for d in formatted_devices]

	worker_health = _collect_cloud_worker_health(sync_enabled=bool(cfg["enabled"]))

	return {
		"status": "OK",
		"server_role": cfg["server_role"],
		"sync_enabled": bool(cfg["enabled"]),
		"auto_advance_shift_last_sync": bool(cfg["auto_advance_shift_last_sync"]),
		"stale_device_alert_minutes": stale_minutes,
		"timezone": _get_display_timezone(),
		"reference_now": _format_site_dt(ref_now),
		"user_scope": {
			"user": access["user"],
			"branch_scoped": access["branch_scoped"],
			"allowed_branch_ids": access["allowed_branch_ids"],
		},
		"capabilities": _capabilities_for_access(access, cfg),
		"worker_health": worker_health,
		"fleet_health": fleet_health,
		"inbox_summary": inbox_counts,
		"branches": branches_list,
		"devices": formatted_devices,
		"latest_errors": formatted_errors[:10],
		"filter_options": {
			"branches": filter_branches,
			"devices": filter_devices,
		},
	}


_STANDARD_FRAPPE_QUEUES = frozenset({"default", "short", "long"})


def _collect_cloud_worker_health(*, sync_enabled: bool) -> dict[str, Any]:
	"""Inspect live RQ background workers, Frappe scheduler state, and recent Cloud HQ cron runs.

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

	last_inbox_dt = None
	last_wm_dt = None
	try:
		run_rows = frappe.db.sql(
			"""
			SELECT run_type, MAX(started_at) AS last_at
			FROM `tabAttendance Sync Run Log`
			WHERE server_role = %s
			  AND run_type IN ('Cloud Inbox Process', 'Shift Watermark Advance')
			GROUP BY run_type
			""",
			(SERVER_ROLE_CLOUD,),
			as_dict=True,
		)
		for r in run_rows:
			if not r.get("last_at"):
				continue
			dt_val = normalize_punch_time(r["last_at"])
			if r["run_type"] == "Cloud Inbox Process":
				last_inbox_dt = dt_val
			elif r["run_type"] == "Shift Watermark Advance":
				last_wm_dt = dt_val
	except Exception:
		pass

	last_activity_dt = max((d for d in (last_inbox_dt, last_wm_dt) if d is not None), default=None)
	standard_queues_covered = sorted(queues_set & _STANDARD_FRAPPE_QUEUES)
	all_queues_covered = sorted(queues_set)

	if not redis_queue_ok:
		overall_status = "Stopped"
		tone = "red"
		status_label = "Redis Queue Unreachable"
		summary = "Cannot reach Redis Queue — Cloud HQ Inbox processing and Shift Watermark jobs cannot execute."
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
			summary = "0 active RQ workers detected — start Cloud HQ bench workers for 1-min Inbox & Watermark processing."
		else:
			summary = (
				f"{workers_online} worker(s) online on specialized queues, but 0 covering default/short/long "
				"queues required by Cloud HQ cron jobs."
			)
	elif not scheduler_active:
		overall_status = "Degraded"
		tone = "amber"
		status_label = "Scheduler Paused" if pause_scheduler else "Scheduler Disabled"
		summary = (
			f"{standard_queue_workers} worker(s) ready ({workers_online} total), but Frappe Scheduler is "
			f"{'paused' if pause_scheduler else 'disabled'} — run `bench enable-scheduler` on Cloud HQ."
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
		"last_inbox_process_run_at": _format_site_dt(last_inbox_dt),
		"last_watermark_advance_run_at": _format_site_dt(last_wm_dt),
		"last_scheduled_activity_at": _format_site_dt(last_activity_dt),
	}


# ----------------------------------------------------------------------
# B. Cloud HQ Inbox Monitoring (Filtered & Bounded Pagination)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_cloud_inbox_records(
	branch_id: str | None = None,
	device: str | None = None,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	employee_or_pin: str | None = None,
	punch_uid: str | None = None,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
) -> dict[str, Any]:
	"""Return bounded, paginated Cloud Inbox rows with Asia/Kabul timestamps and safe links."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=False)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	scoped_device = _enforce_device_scope(device, allowed_branches)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	start_dt, end_dt = _validate_date_range(from_date, to_date)

	clean_status = (status or "").strip()
	if clean_status not in VALID_INBOX_STATUS_FILTERS:
		frappe.throw(_("Invalid Inbox status filter '{0}'.").format(clean_status), frappe.ValidationError)

	clean_emp_pin = _clean_optional_token(employee_or_pin, "employee_or_pin")
	clean_uid = _clean_optional_token(punch_uid, "punch_uid")

	where: list[str] = ["1 = 1"]
	params: list[Any] = []
	_append_branch_sql_filter(where, params, "ib.`branch_id`", single_branch, allowed_branches)

	if scoped_device:
		where.append("ib.`device` = %s")
		params.append(scoped_device)
	if clean_status and clean_status != "All":
		if clean_status == "Pending":
			where.append("ib.`status` IN (%s, %s)")
			params.extend([INBOX_STATUS_RECEIVED, INBOX_STATUS_RETRY])
		elif clean_status == "Duplicate":
			where.append("ib.`punch_outcome` = 'DEBOUNCE_SUPPRESSED'")
		else:
			where.append("ib.`status` = %s")
			params.append(clean_status)
	if start_dt:
		where.append("ib.`punch_time` >= %s")
		params.append(start_dt)
	if end_dt:
		where.append("ib.`punch_time` <= %s")
		params.append(end_dt)
	if clean_uid:
		where.append("ib.`event_id` = %s")
		params.append(clean_uid)
	if clean_emp_pin:
		where.append("(bpl.`employee` = %s OR bpl.`device_user_id` = %s)")
		params.extend([clean_emp_pin, clean_emp_pin])

	where_sql = " AND ".join(where)

	total_row = frappe.db.sql(
		f"""
		SELECT COUNT(*) AS cnt
		FROM `tabAttendance Sync Inbox` AS ib
		LEFT JOIN `tabBiometric Punch Log` AS bpl
		       ON bpl.`name` = ib.`punch_log`
		WHERE {where_sql}
		""",
		tuple(params),
		as_dict=True,
	)
	total = cint(total_row[0]["cnt"]) if total_row else 0

	rows = frappe.db.sql(
		f"""
		SELECT
			ib.`name`, ib.`event_id`, ib.`branch_id`, ib.`branch`,
			ib.`device`, ib.`device_serial_number`, ib.`delivery_mode`,
			ib.`punch_time`, ib.`status`, ib.`punch_log`, ib.`punch_outcome`,
			ib.`employee_checkin`, ib.`received_at`, ib.`processed_at`,
			ib.`retry_count`, ib.`next_retry_at`, ib.`last_error`,
			bpl.`device_user_id`, bpl.`employee`, bpl.`status` AS punch_log_status,
			bpl.`punch_state_code`, bpl.`log_type` AS punch_log_type,
			ec.`log_type` AS checkin_log_type
		FROM `tabAttendance Sync Inbox` AS ib
		LEFT JOIN `tabBiometric Punch Log` AS bpl
		       ON bpl.`name` = ib.`punch_log`
		LEFT JOIN `tabEmployee Checkin` AS ec
		       ON ec.`name` = ib.`employee_checkin`
		WHERE {where_sql}
		ORDER BY ib.`punch_time` DESC, ib.`creation` DESC
		LIMIT %s OFFSET %s
		""",
		(*params, eff_limit, eff_offset),
		as_dict=True,
	)

	records = []
	for r in rows:
		eff_log_type = (r.get("checkin_log_type") or r.get("punch_log_type") or "").strip()
		records.append(
			{
				"name": r["name"],
				"event_id": r["event_id"],
				"branch_id": r.get("branch_id"),
				"branch": r.get("branch"),
				"device": r.get("device"),
				"device_serial_number": r.get("device_serial_number"),
				"delivery_mode": r.get("delivery_mode"),
				"punch_time": _format_site_dt(r.get("punch_time")),
				"log_type": eff_log_type,
				"punch_state_code": r.get("punch_state_code"),
				"status": r.get("status"),
				"punch_log": r.get("punch_log"),
				"punch_log_status": r.get("punch_log_status"),
				"punch_outcome": r.get("punch_outcome"),
				"employee": r.get("employee"),
				"device_user_id": r.get("device_user_id"),
				"employee_checkin": r.get("employee_checkin"),
				"received_at": _format_site_dt(r.get("received_at")),
				"processed_at": _format_site_dt(r.get("processed_at")),
				"retry_count": cint(r.get("retry_count") or 0),
				"next_retry_at": _format_site_dt(r.get("next_retry_at")),
				"last_error": redact_sensitive_text(r.get("last_error"), max_length=260),
				"can_retry": r.get("status") in (INBOX_STATUS_FAILED, INBOX_STATUS_DEAD_LETTER),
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
# C. Cloud HQ Punch Exceptions & Operational Triage (Reusing Phase 4)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_cloud_exceptions(
	branch_id: str | None = None,
	device: str | None = None,
	shift_type: str | None = None,
	employee: str | None = None,
	lookback_days: int = 30,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
	reference_now: str | None = None,
) -> dict[str, Any]:
	"""Aggregate Cloud HQ triage exceptions reusing Phase 4 diagnostics + inactive/duplicate punches."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=False)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	scoped_device = _enforce_device_scope(device, allowed_branches)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	eff_lookback = max(1, min(MAX_DATE_RANGE_DAYS, cint(lookback_days or 30)))

	clean_shift = _clean_optional_token(shift_type, "shift_type")
	clean_emp = _clean_optional_token(employee, "employee")
	device_serial = (
		frappe.db.get_value("Biometric Device", scoped_device, "serial_number") if scoped_device else None
	)

	# 1. Reuse Phase 4 attendance_completion.get_attendance_completion_exceptions()
	#    Respecting multi-branch user scope when a user has >1 allowed branch.
	combined_by_key: dict[tuple[str, str], dict[str, Any]] = {}
	branch_targets = [single_branch] if single_branch else (allowed_branches if allowed_branches is not None else [None])

	for b_target in branch_targets:
		diag = attendance_completion.get_attendance_completion_exceptions(
			branch_id=b_target,
			shift_type=clean_shift,
			employee=clean_emp,
			device_serial_number=device_serial,
			lookback_days=eff_lookback,
			limit=attendance_completion.MAX_DIAGNOSTIC_LIMIT,
			offset=0,
			reference_now=reference_now,
		)
		for it in diag.get("exceptions", []):
			key = (it["entity_doctype"], it["entity_name"])
			if key not in combined_by_key:
				combined_by_key[key] = it

	# 2. Supplement with Inactive Employee & Duplicate Suppressed Punch Logs (not in Phase 4 completion query)
	ref_dt = normalize_punch_time(reference_now or now_datetime())
	cutoff_dt = ref_dt - timedelta(days=eff_lookback)
	pl_where = ["`status` IN (%s, %s)", "(`punch_time` IS NULL OR `punch_time` >= %s)"]
	pl_params: list[Any] = [PUNCH_STATUS_INACTIVE, PUNCH_STATUS_DUPLICATE, cutoff_dt]
	_append_branch_sql_filter(pl_where, pl_params, "`branch_id`", single_branch, allowed_branches)
	if device_serial:
		pl_where.append("`device_serial_number` = %s")
		pl_params.append(device_serial)
	if clean_emp:
		pl_where.append("`employee` = %s")
		pl_params.append(clean_emp)

	extra_pl_rows = frappe.db.sql(
		f"""
		SELECT
			`name`, `branch_id`, `device`, `device_serial_number`, `device_user_id`,
			`employee`, `punch_time`, `status`, `last_outcome_code`, `error_message`
		FROM `tabBiometric Punch Log`
		WHERE {" AND ".join(pl_where)}
		ORDER BY `punch_time` DESC, `name` ASC
		LIMIT 150
		""",
		tuple(pl_params),
		as_dict=True,
	)

	for row in extra_pl_rows:
		key = ("Biometric Punch Log", row["name"])
		if key in combined_by_key:
			continue
		st = row.get("status")
		if st == PUNCH_STATUS_INACTIVE:
			category = "INACTIVE_BIOMETRIC_EMPLOYEE"
			severity = "error"
			reason = (
				f"Punch '{row['name']}' matched inactive employee '{row.get('employee') or row.get('device_user_id')}'."
			)
			rec_action = "Verify Employee status in HRMS; reprocess if employee status was corrected."
		else:
			category = "DUPLICATE_PUNCH_SUPPRESSED"
			severity = "warning"
			reason = redact_sensitive_text(
				row.get("error_message") or row.get("last_outcome_code") or "Suppressed within debounce window.",
				max_length=300,
			)
			rec_action = "Informational duplicate suppression; no action needed unless debounce window is misconfigured."

		flags = [f"PUNCH_STATUS_{str(st).upper().replace(' ', '_')}"]
		if not row.get("device"):
			flags.append("UNREGISTERED_DEVICE_EVENT")

		combined_by_key[key] = {
			"entity_doctype": "Biometric Punch Log",
			"entity_name": row["name"],
			"severity": severity,
			"category": category,
			"employee": row.get("employee"),
			"device_user_id": row.get("device_user_id"),
			"employee_checkin": None,
			"punch_uid": row["name"],
			"event_id": row["name"],
			"branch_id": row.get("branch_id"),
			"device": row.get("device"),
			"device_serial_number": row.get("device_serial_number"),
			"shift_type": clean_shift,
			"event_time": _format_site_dt(row.get("punch_time")),
			"attendance_date": str(normalize_punch_time(row["punch_time"]).date()) if row.get("punch_time") else None,
			"existing_attendance": None,
			"auto_recoverable": False,
			"secondary_flags": flags,
			"reason": redact_sensitive_text(reason, max_length=400),
			"recommended_action": rec_action,
		}

	severity_rank = {"error": 0, "investigation": 1, "warning": 2}
	all_items = sorted(
		combined_by_key.values(),
		key=lambda it: (
			severity_rank.get(it.get("severity", ""), 9),
			it.get("event_time") or "",
			it.get("entity_doctype") or "",
			it.get("entity_name") or "",
		),
	)

	counts_by_severity: dict[str, int] = {"error": 0, "investigation": 0, "warning": 0}
	counts_by_category: dict[str, int] = {}
	for it in all_items:
		sev = it.get("severity") or "warning"
		counts_by_severity[sev] = counts_by_severity.get(sev, 0) + 1
		cat = it.get("category") or "UNKNOWN"
		counts_by_category[cat] = counts_by_category.get(cat, 0) + 1

	page_items = all_items[eff_offset : eff_offset + eff_limit]
	return {
		"status": "OK",
		"timezone": _get_display_timezone(),
		"lookback_days": eff_lookback,
		"total": len(all_items),
		"limit": eff_limit,
		"offset": eff_offset,
		"returned_count": len(page_items),
		"has_more": (eff_offset + eff_limit) < len(all_items),
		"counts_by_severity": counts_by_severity,
		"counts_by_category": counts_by_category,
		"exceptions": page_items,
	}


@frappe.whitelist()
def inspect_cloud_event_detail(
	entity_doctype: str,
	entity_name: str,
) -> dict[str, Any]:
	"""Read-only inspection of why an Inbox event, Punch Log, or biometric Checkin was rejected/skipped."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=False)

	dt = (entity_doctype or "").strip()
	name = _clean_optional_token(entity_name, "entity_name")
	if dt not in ("Attendance Sync Inbox", "Biometric Punch Log", "Employee Checkin") or not name:
		frappe.throw(_("Unsupported inspection target."), frappe.ValidationError)

	allowed = access["allowed_branch_ids"]

	if dt == "Attendance Sync Inbox":
		row = frappe.db.get_value(
			"Attendance Sync Inbox",
			name,
			[
				"name",
				"event_id",
				"branch_id",
				"branch",
				"device",
				"device_serial_number",
				"delivery_mode",
				"punch_time",
				"status",
				"punch_log",
				"punch_outcome",
				"employee_checkin",
				"received_at",
				"processed_at",
				"retry_count",
				"next_retry_at",
				"last_error",
				"payload_hash",
			],
			as_dict=True,
		)
		if not row:
			frappe.throw(_("Attendance Sync Inbox record not found."), frappe.DoesNotExistError)
		if allowed is not None and (row.get("branch_id") or "").strip() not in allowed:
			frappe.throw(_("You do not have permission to inspect this branch's event."), frappe.PermissionError)
		row["punch_time"] = _format_site_dt(row.get("punch_time"))
		row["received_at"] = _format_site_dt(row.get("received_at"))
		row["processed_at"] = _format_site_dt(row.get("processed_at"))
		row["next_retry_at"] = _format_site_dt(row.get("next_retry_at"))
		row["last_error"] = redact_sensitive_text(row.get("last_error"), max_length=500)
		return {"status": "OK", "entity_doctype": dt, "detail": row}

	if dt == "Biometric Punch Log":
		row = frappe.db.get_value(
			"Biometric Punch Log",
			name,
			[
				"name",
				"punch_uid",
				"branch_id",
				"branch",
				"device",
				"device_serial_number",
				"device_user_id",
				"punch_time",
				"source_channel",
				"status",
				"last_outcome_code",
				"employee",
				"employee_checkin",
				"log_type",
				"reprocess_count",
				"last_reprocessed_by",
				"last_reprocessed_at",
				"error_message",
				"processing_history",
			],
			as_dict=True,
		)
		if not row:
			frappe.throw(_("Biometric Punch Log record not found."), frappe.DoesNotExistError)
		if allowed is not None and (row.get("branch_id") or "").strip() not in allowed:
			frappe.throw(_("You do not have permission to inspect this branch's punch."), frappe.PermissionError)
		history = []
		if row.get("processing_history"):
			try:
				parsed = json.loads(row["processing_history"])
				if isinstance(parsed, list):
					history = parsed[-25:]
			except Exception:
				history = []
		row["punch_time"] = _format_site_dt(row.get("punch_time"))
		row["last_reprocessed_at"] = _format_site_dt(row.get("last_reprocessed_at"))
		row["error_message"] = redact_sensitive_text(row.get("error_message"), max_length=500)
		row["processing_history"] = history
		return {"status": "OK", "entity_doctype": dt, "detail": row}

	# Employee Checkin — strictly confirm biometric origin and branch scope
	bpl = frappe.db.get_value(
		"Biometric Punch Log",
		{"employee_checkin": name},
		["name", "branch_id", "device", "device_serial_number", "processing_history"],
		as_dict=True,
	)
	if not bpl:
		frappe.throw(_("Only biometric-origin Employee Checkin records can be inspected here."), frappe.PermissionError)
	if allowed is not None and (bpl.get("branch_id") or "").strip() not in allowed:
		frappe.throw(_("You do not have permission to inspect this branch's checkin."), frappe.PermissionError)

	ck = frappe.db.get_value(
		"Employee Checkin",
		name,
		[
			"name",
			"employee",
			"time",
			"log_type",
			"shift",
			"shift_start",
			"shift_actual_end",
			"offshift",
			"skip_auto_attendance",
			"attendance",
		],
		as_dict=True,
	)
	if not ck:
		frappe.throw(_("Employee Checkin record not found."), frappe.DoesNotExistError)

	comments = frappe.db.sql(
		"""
		SELECT `creation`, `owner`, `content`
		FROM `tabComment`
		WHERE `reference_doctype` = 'Employee Checkin'
		  AND `comment_type` = 'Comment'
		  AND `reference_name` = %s
		ORDER BY `creation` DESC
		LIMIT 10
		""",
		(name,),
		as_dict=True,
	)
	safe_comments = [
		{
			"timestamp": _format_site_dt(c.get("creation")),
			"owner": c.get("owner"),
			"content": redact_sensitive_text(c.get("content"), max_length=300),
		}
		for c in comments
	]
	history = []
	if bpl.get("processing_history"):
		try:
			parsed = json.loads(bpl["processing_history"])
			if isinstance(parsed, list):
				history = parsed[-25:]
		except Exception:
			history = []

	ck["time"] = _format_site_dt(ck.get("time"))
	ck["shift_start"] = _format_site_dt(ck.get("shift_start"))
	ck["shift_actual_end"] = _format_site_dt(ck.get("shift_actual_end"))
	ck["punch_uid"] = bpl["name"]
	ck["branch_id"] = bpl.get("branch_id")
	ck["device"] = bpl.get("device")
	ck["comments"] = safe_comments
	ck["processing_history"] = history
	return {"status": "OK", "entity_doctype": dt, "detail": ck}


# ----------------------------------------------------------------------
# E. Cloud HQ Shift Watermark & Attendance Completion (NO Auto Attendance!)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_cloud_shift_watermarks(
	branch_id: str | None = None,
	shift_type: str | None = None,
) -> dict[str, Any]:
	"""Return linked Shift Type watermark diagnostics reusing Phase 4 without triggering HRMS Auto Attendance."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	cfg = _assert_cloud_server_role(require_enabled=False)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	clean_shift = _clean_optional_token(shift_type, "shift_type")

	diag = attendance_completion.get_shift_watermark_diagnostics(shift_type=clean_shift)
	shifts = diag.get("shifts", [])

	# Enforce branch filter / branch scope on linked shift rows
	if single_branch or allowed_branches is not None:
		target_branches = {single_branch} if single_branch else set(allowed_branches or [])
		shifts = [
			s
			for s in shifts
			if any((d.get("branch_id") or "").strip() in target_branches for d in s.get("linked_devices", []))
		]

	# Fetch last Shift Watermark Advance Run Log timestamp (single bounded query)
	last_adv_row = frappe.db.sql(
		"""
		SELECT `started_at`, `status`, `records_synced`, `message`
		FROM `tabAttendance Sync Run Log`
		WHERE `server_role` = %s
		  AND `run_type` = %s
		ORDER BY `started_at` DESC
		LIMIT 1
		""",
		(SERVER_ROLE_CLOUD, attendance_completion.RUN_TYPE_SHIFT_WATERMARK_ADVANCE),
		as_dict=True,
	)
	last_adv_at = _format_site_dt(last_adv_row[0]["started_at"]) if last_adv_row else None

	# Fetch Shift Type modified timestamps in one query for per-shift last advancement visibility
	shift_names = [s["shift_type"] for s in shifts if s.get("shift_type")]
	shift_mod_map: dict[str, str | None] = {}
	if shift_names:
		ph = ", ".join(["%s"] * len(shift_names))
		for row in frappe.db.sql(
			f"SELECT `name`, `modified` FROM `tabShift Type` WHERE `name` IN ({ph})",
			tuple(shift_names),
			as_dict=True,
		):
			shift_mod_map[row["name"]] = _format_site_dt(row.get("modified"))

	enriched = []
	for s in shifts:
		item = dict(s)
		item["w_cloud"] = s.get("base_min_device_watermark")
		item["last_shift_modified_at"] = shift_mod_map.get(s["shift_type"])
		enriched.append(item)

	return {
		"status": "OK",
		"server_role": cfg["server_role"],
		"sync_enabled": bool(cfg["enabled"]),
		"auto_advance_shift_last_sync": bool(cfg["auto_advance_shift_last_sync"]),
		"timezone": _get_display_timezone(),
		"reference_now": diag.get("reference_now"),
		"last_watermark_advance_run_at": last_adv_at,
		"hrms_boundary_notice": (
			"Advancing Shift Type.last_sync_of_checkin only updates the safe durable watermark frontier. "
			"HRMS Auto Attendance execution remains solely managed by the standard HRMS scheduler and "
			"is never triggered directly from this monitoring dashboard."
		),
		"shift_count": len(enriched),
		"shifts": enriched,
	}


# ----------------------------------------------------------------------
# F. Cloud HQ Run History (Filtered & Paginated)
# ----------------------------------------------------------------------
@frappe.whitelist()
def get_cloud_run_history(
	branch_id: str | None = None,
	device: str | None = None,
	run_type: str | None = None,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = DEFAULT_PAGE_LIMIT,
	offset: int = 0,
) -> dict[str, Any]:
	"""Return bounded, paginated Cloud HQ Attendance Sync Run Log records."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=False)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	scoped_device = _enforce_device_scope(device, allowed_branches)
	eff_limit, eff_offset = _validate_pagination(limit, offset)
	start_dt, end_dt = _validate_date_range(from_date, to_date)

	clean_rt = (run_type or "").strip()
	if clean_rt not in VALID_RUN_LOG_TYPE_FILTERS:
		frappe.throw(_("Invalid run_type filter '{0}'.").format(clean_rt), frappe.ValidationError)
	clean_status = (status or "").strip()
	if clean_status not in VALID_RUN_LOG_STATUS_FILTERS:
		frappe.throw(_("Invalid run status filter '{0}'.").format(clean_status), frappe.ValidationError)

	where: list[str] = ["`server_role` = %s"]
	params: list[Any] = [SERVER_ROLE_CLOUD]
	_append_branch_sql_filter(where, params, "`branch_id`", single_branch, allowed_branches)
	if scoped_device:
		where.append("`device` = %s")
		params.append(scoped_device)
	if clean_rt and clean_rt != "All":
		where.append("`run_type` = %s")
		params.append(clean_rt)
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
			`name`, `run_type`, `server_role`, `branch_id`, `device`, `status`,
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
# D. Safe Cloud HQ Operational Recovery Actions (POST ONLY, Reusing Phase 1-4)
# ----------------------------------------------------------------------
@frappe.whitelist(methods=["POST"])
def retry_cloud_inbox_entries(
	event_ids: list[str] | str | None = None,
	include_dead_letter: int = 0,
	limit: int = 50,
	note: str = "Cloud Dashboard Inbox Recovery",
) -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``inbox.retry_failed_inbox_entries()``."""
	access = _assert_cloud_dashboard_access(system_manager_only=True)
	_assert_cloud_server_role(require_enabled=False)

	parsed_ids = _parse_id_list(event_ids, "event_ids", max_items=100, required=False)
	bounded_limit = max(1, min(100, cint(limit or 50)))

	# Enforce branch ownership if the System Manager is branch-scoped
	if access["branch_scoped"]:
		if not parsed_ids:
			frappe.throw(
				_("Branch-scoped users must specify explicit event_ids belonging to their branch."),
				frappe.PermissionError,
			)
		ph = ", ".join(["%s"] * len(parsed_ids))
		rows = frappe.db.sql(
			f"SELECT `name`, `branch_id` FROM `tabAttendance Sync Inbox` WHERE `name` IN ({ph})",
			tuple(parsed_ids),
			as_dict=True,
		)
		allowed = set(access["allowed_branch_ids"] or [])
		if len(rows) != len(parsed_ids) or any((r.get("branch_id") or "").strip() not in allowed for r in rows):
			frappe.throw(_("One or more event_ids do not belong to your authorized branch."), frappe.PermissionError)

	clean_note = redact_sensitive_text(note or "Cloud Dashboard Inbox Recovery", max_length=250)
	res = inbox.retry_failed_inbox_entries(
		event_ids=parsed_ids,
		include_dead_letter=bool(cint(include_dead_letter)),
		limit=bounded_limit,
		note=clean_note,
	)
	frappe.db.commit()
	return res


@frappe.whitelist(methods=["POST"])
def trigger_cloud_inbox_processing() -> dict[str, Any]:
	"""Unscoped System Manager POST wrapper delegating to ``sync_scheduler.trigger_cloud_inbox_now()``."""
	access = _assert_cloud_dashboard_access(system_manager_only=True)
	_assert_cloud_server_role(require_enabled=True)
	if access["branch_scoped"]:
		frappe.throw(
			_("Site-wide Cloud Inbox processing requires unrestricted System Manager access."),
			frappe.PermissionError,
		)
	return sync_scheduler.trigger_cloud_inbox_now()


@frappe.whitelist(methods=["POST"])
def reprocess_cloud_punch_logs(
	punch_uids: list[str] | str | None = None,
	status_filter: str | None = None,
	branch_id: str | None = None,
	limit: int = 50,
	reprocess_note: str = "Cloud Dashboard Punch Reprocess",
) -> dict[str, Any]:
	"""System Manager / HR Manager POST wrapper delegating to ``processor.reprocess_biometric_punches()``."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=True)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	parsed_uids = _parse_id_list(punch_uids, "punch_uids", max_items=100, required=False)
	bounded_limit = max(1, min(100, cint(limit or 50)))

	if parsed_uids and allowed_branches is not None:
		ph = ", ".join(["%s"] * len(parsed_uids))
		rows = frappe.db.sql(
			f"SELECT `name`, `branch_id` FROM `tabBiometric Punch Log` WHERE `name` IN ({ph})",
			tuple(parsed_uids),
			as_dict=True,
		)
		allowed_set = set(allowed_branches)
		if len(rows) != len(parsed_uids) or any((r.get("branch_id") or "").strip() not in allowed_set for r in rows):
			frappe.throw(_("One or more punch_uids do not belong to your authorized branch."), frappe.PermissionError)

	if not parsed_uids and allowed_branches is not None and not single_branch:
		frappe.throw(_("Please select a specific authorized branch before bulk reprocessing."), frappe.PermissionError)

	clean_note = redact_sensitive_text(reprocess_note or "Cloud Dashboard Punch Reprocess", max_length=250)
	res = processor.reprocess_biometric_punches(
		punch_uids=parsed_uids,
		status_filter=_clean_optional_token(status_filter, "status_filter"),
		branch_id=single_branch,
		limit=bounded_limit,
		reprocess_note=clean_note,
	)
	frappe.db.commit()
	return res


@frappe.whitelist(methods=["POST"])
def refresh_cloud_unassigned_checkin_shifts(
	checkin_names: list[str] | str | None = None,
	branch_id: str | None = None,
	limit: int = 50,
	note: str = "Cloud Dashboard Shift Refresh",
) -> dict[str, Any]:
	"""System Manager / HR Manager POST wrapper delegating to Phase 4 shift refresh helper."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=True)
	single_branch, allowed_branches = _enforce_branch_filter(branch_id, access)
	parsed_names = _parse_id_list(checkin_names, "checkin_names", max_items=100, required=False)
	bounded_limit = max(1, min(100, cint(limit or 50)))

	if parsed_names and allowed_branches is not None:
		ph = ", ".join(["%s"] * len(parsed_names))
		rows = frappe.db.sql(
			f"SELECT `employee_checkin`, `branch_id` FROM `tabBiometric Punch Log` WHERE `employee_checkin` IN ({ph})",
			tuple(parsed_names),
			as_dict=True,
		)
		allowed_set = set(allowed_branches)
		by_ck = {r["employee_checkin"]: (r.get("branch_id") or "").strip() for r in rows}
		if any(by_ck.get(ck) not in allowed_set for ck in parsed_names):
			frappe.throw(
				_("One or more checkins do not belong to your authorized branch."),
				frappe.PermissionError,
			)

	if not parsed_names and allowed_branches is not None and not single_branch:
		frappe.throw(_("Please select an authorized branch before refreshing shifts."), frappe.PermissionError)

	return attendance_completion.refresh_unassigned_biometric_checkin_shifts(
		checkin_names=parsed_names,
		branch_id=single_branch,
		limit=bounded_limit,
		note=redact_sensitive_text(note or "Cloud Dashboard Shift Refresh", max_length=250),
	)


@frappe.whitelist(methods=["POST"])
def requeue_cloud_skipped_checkins(
	checkin_names: list[str] | str,
	note: str = "Cloud Dashboard Skipped Checkin Requeue",
) -> dict[str, Any]:
	"""System Manager / HR Manager POST wrapper delegating to Phase 4 skipped-checkin requeue helper."""
	access = _assert_cloud_dashboard_access(system_manager_only=False)
	_assert_cloud_server_role(require_enabled=True)
	parsed_names = _parse_id_list(checkin_names, "checkin_names", max_items=100, required=True) or []

	if access["branch_scoped"]:
		ph = ", ".join(["%s"] * len(parsed_names))
		rows = frappe.db.sql(
			f"SELECT `employee_checkin`, `branch_id` FROM `tabBiometric Punch Log` WHERE `employee_checkin` IN ({ph})",
			tuple(parsed_names),
			as_dict=True,
		)
		allowed_set = set(access["allowed_branch_ids"] or [])
		by_ck = {r["employee_checkin"]: (r.get("branch_id") or "").strip() for r in rows}
		if any(by_ck.get(ck) not in allowed_set for ck in parsed_names):
			frappe.throw(
				_("One or more checkins do not belong to your authorized branch."),
				frappe.PermissionError,
			)

	return attendance_completion.requeue_skipped_biometric_checkins(
		checkin_names=parsed_names,
		note=redact_sensitive_text(note or "Cloud Dashboard Skipped Checkin Requeue", max_length=250),
	)


@frappe.whitelist(methods=["POST"])
def advance_cloud_shift_watermarks(shift_type: str | None = None) -> dict[str, Any]:
	"""System Manager POST wrapper delegating strictly to ``trigger_shift_watermark_advance()``.

	NEVER calls ``run_cloud_auto_attendance()`` or ``ShiftType.process_auto_attendance()``.
	"""
	access = _assert_cloud_dashboard_access(system_manager_only=True)
	_assert_cloud_server_role(require_enabled=True)
	if access["branch_scoped"]:
		frappe.throw(
			_("Advancing Shift Type watermarks requires unrestricted System Manager access."),
			frappe.PermissionError,
		)
	clean_shift = _clean_optional_token(shift_type, "shift_type")
	return attendance_completion.trigger_shift_watermark_advance(shift_type=clean_shift)
