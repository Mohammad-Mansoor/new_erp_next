# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime
from hrms.hr.doctype.shift_assignment.shift_assignment import get_actual_start_end_datetime_of_shift

from jahan_kodak.biometric.constants import (
	DIRECTION_MODE_AUTO,
	DIRECTION_MODE_FORCE_IN,
	DIRECTION_MODE_FORCE_OUT,
	DIRECTION_MODE_MAP_STATE,
	MAX_REPROCESS_BATCH,
	PUNCH_STATUS_DUPLICATE,
	PUNCH_STATUS_ERROR,
	PUNCH_STATUS_INACTIVE,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_PROCESSED,
	PUNCH_STATUS_UNMAPPED,
	SERVER_ROLE_CLOUD,
	STRICT_LOG_TYPE_SHIFT_MODE,
	ZK_PUNCH_STATE_TO_LOG_TYPE,
	append_processing_history,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)

REPROCESSABLE_STATUSES = (
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_UNMAPPED,
	PUNCH_STATUS_INACTIVE,
	PUNCH_STATUS_ERROR,
)

AUTHORIZED_REPROCESS_ROLES = frozenset({"System Manager", "HR Manager"})


@dataclass(frozen=True)
class PunchProcessResult:
	punch_uid: str
	status: str
	outcome_code: str
	employee: str | None = None
	employee_checkin: str | None = None
	log_type: str | None = None
	error_message: str | None = None
	reconciled_existing: bool = False

	def to_dict(self) -> dict[str, Any]:
		return {
			"punch_uid": self.punch_uid,
			"status": self.status,
			"outcome_code": self.outcome_code,
			"employee": self.employee,
			"employee_checkin": self.employee_checkin,
			"log_type": self.log_type,
			"error_message": self.error_message,
			"reconciled_existing": self.reconciled_existing,
		}


def _assert_cloud_role() -> Any:
	config = frappe.get_single("Attendance Sync Config")
	if getattr(config, "server_role", "") != SERVER_ROLE_CLOUD:
		frappe.throw(
			_("Cloud biometric processing cannot run on a server with Server Role '{0}'.").format(
				getattr(config, "server_role", "")
			),
			frappe.PermissionError,
		)
	return config


def _load_device_info(device_name: str | None, device_serial_number: str) -> dict[str, Any] | None:
	fields = [
		"name",
		"serial_number",
		"branch",
		"branch_id",
		"enabled",
		"debounce_minutes",
		"punch_direction_mode",
		"latitude",
		"longitude",
	]
	if device_name and frappe.db.exists("Biometric Device", device_name):
		return frappe.db.get_value("Biometric Device", device_name, fields, as_dict=True)
	if device_serial_number:
		return frappe.db.get_value(
			"Biometric Device", {"serial_number": device_serial_number.strip()}, fields, as_dict=True
		)
	return None


def _lookup_employee_by_device_id(device_user_id: str) -> tuple[dict[str, Any] | None, str | None]:
	"""Lookup Employee by trimmed attendance_device_id without mutating raw device_user_id."""
	clean_pin = (device_user_id or "").strip()
	if not clean_pin:
		return None, "EMPTY_DEVICE_USER_ID"

	rows = frappe.db.sql(
		"""
		SELECT `name`, `employee_name`, `status`, `branch`, `default_shift`, `attendance_device_id`
		FROM `tabEmployee`
		WHERE TRIM(IFNULL(`attendance_device_id`, '')) = %s
		LIMIT 2
		""",
		(clean_pin,),
		as_dict=True,
	)
	if not rows:
		return None, "UNMAPPED_EMPLOYEE"
	if len(rows) > 1:
		return None, "AMBIGUOUS_EMPLOYEE_MAPPING"
	return rows[0], None


def _resolve_alternating_log_type(
	*,
	employee: str,
	punch_time: datetime,
	shift_timings: dict[str, Any] | None,
) -> str:
	"""Deterministically resolve explicit IN/OUT by alternating from prior check-ins.

	Executes under ``_lock_employee_current_row()`` (FOR UPDATE on Employee) and uses
	a ``LOCK IN SHARE MODE`` current read so concurrent MariaDB REPEATABLE READ
	transactions observe committed check-ins inside the active shift window (or same
	site calendar day when off-shift/unassigned).
	"""
	if shift_timings and shift_timings.get("actual_start"):
		window_start = normalize_punch_time(shift_timings["actual_start"])
	else:
		window_start = punch_time.replace(hour=0, minute=0, second=0, microsecond=0)

	prior_rows = frappe.db.sql(
		"""
		SELECT `name`, `log_type`
		FROM `tabEmployee Checkin`
		WHERE `employee` = %s
		  AND `time` >= %s
		  AND `time` < %s
		ORDER BY `time` DESC, `creation` DESC
		LOCK IN SHARE MODE
		""",
		(employee, window_start, punch_time),
		as_dict=True,
	)
	if not prior_rows:
		return "IN"

	latest_lt = (prior_rows[0].get("log_type") or "").strip().upper()
	if latest_lt == "IN":
		return "OUT"
	if latest_lt == "OUT":
		return "IN"
	# Prior check-in had blank log_type (legacy data): alternate by count parity in window.
	return "OUT" if (len(prior_rows) % 2 == 1) else "IN"


def _resolve_log_type_for_punch(
	*,
	employee: str,
	punch_time: datetime,
	punch_state_code: int,
	device: dict[str, Any] | None,
) -> tuple[str | None, str | None]:
	"""Resolve explicit IN/OUT log_type while protecting against strict Shift Type omissions.

	- ``Map Device Punch State`` (default when unset/unregistered): maps the biometric
	  terminal screen state (0=Check-In, 1=Check-Out, 2=Break-Out, 3=Break-In, 4=OT-In,
	  5=OT-Out) explicitly to ``IN``/``OUT``. Unmapped codes (e.g., 255) fail clearly on
	  strict Log Type shifts and safely fall back to alternating ``IN``/``OUT`` otherwise.
	- ``Auto (Alternating Shift)``: preserves strict Shift Type guards on strict shifts,
	  and assigns explicit alternating ``IN``/``OUT`` otherwise so ``Employee Checkin.log_type``
	  is never left blank.
	- ``Force IN`` / ``Force OUT``: always returns ``"IN"`` / ``"OUT"``.
	"""
	direction_mode = (device or {}).get("punch_direction_mode") or DIRECTION_MODE_MAP_STATE
	shift_timings = get_actual_start_end_datetime_of_shift(employee, punch_time, True)
	shift_name: str | None = None
	determine_mode: str | None = None
	if shift_timings and shift_timings.get("shift_type"):
		shift_name = shift_timings["shift_type"].get("name")
		if shift_name:
			determine_mode = frappe.db.get_value("Shift Type", shift_name, "determine_check_in_and_check_out")

	is_strict_shift = determine_mode == STRICT_LOG_TYPE_SHIFT_MODE
	state_mapped = ZK_PUNCH_STATE_TO_LOG_TYPE.get(cint(punch_state_code))

	if direction_mode == DIRECTION_MODE_FORCE_IN:
		return "IN", None
	if direction_mode == DIRECTION_MODE_FORCE_OUT:
		return "OUT", None

	if direction_mode == DIRECTION_MODE_MAP_STATE:
		if state_mapped:
			return state_mapped, None
		if is_strict_shift:
			return (
				None,
				f"Shift Type '{shift_name}' requires strict Log Type, but punch state code '{punch_state_code}' cannot be mapped to IN/OUT.",
			)
		return (
			_resolve_alternating_log_type(
				employee=employee,
				punch_time=punch_time,
				shift_timings=shift_timings,
			),
			None,
		)

	# Auto (Alternating Shift):
	if is_strict_shift:
		if state_mapped:
			return state_mapped, None
		return (
			None,
			f"Shift Type '{shift_name}' requires strict Log Type, but punch state code '{punch_state_code}' cannot be mapped to IN/OUT.",
		)

	return (
		_resolve_alternating_log_type(
			employee=employee,
			punch_time=punch_time,
			shift_timings=shift_timings,
		),
		None,
	)


def _lock_employee_current_row(employee_name: str) -> dict[str, Any] | None:
	"""Serialize concurrent punch processing per employee and fetch current Employee status via FOR UPDATE."""
	rows = frappe.db.sql(
		"""
		SELECT `name`, `employee_name`, `status`, `branch`, `default_shift`, `attendance_device_id`
		FROM `tabEmployee`
		WHERE `name` = %s
		FOR UPDATE
		""",
		(employee_name,),
		as_dict=True,
	)
	return rows[0] if rows else None


def _find_reconcilable_checkin(
	*,
	punch_uid: str,
	employee: str,
	punch_time: datetime,
	device_serial_number: str,
	resolved_log_type: str | None,
) -> dict[str, Any] | None:
	"""Find an existing exact-second Employee Checkin using LOCK IN SHARE MODE current reads.

	Under MariaDB REPEATABLE READ, plain SELECT reads from an older MVCC snapshot and can miss
	check-ins committed by a competing transaction after this transaction began. LOCK IN SHARE MODE
	forces a locking current read so crash/race reconciliation always observes committed check-ins.
	"""
	candidates = frappe.db.sql(
		"""
		SELECT `name`, `employee`, `time`, `log_type`, `device_id`
		FROM `tabEmployee Checkin`
		WHERE `employee` = %s
		  AND `time` = %s
		ORDER BY `creation` ASC
		LOCK IN SHARE MODE
		""",
		(employee, punch_time),
		as_dict=True,
	)
	if not candidates:
		return None

	# Prefer exact match on device_id, then exact match on HRMS unique tuple (employee, time, log_type)
	def _score(row: dict[str, Any]) -> tuple[int, int]:
		same_device = 1 if (row.get("device_id") or "").strip() == device_serial_number else 0
		row_lt = row.get("log_type") or None
		same_lt = 1 if row_lt == (resolved_log_type or None) else 0
		return (same_device, same_lt)

	for candidate in sorted(candidates, key=_score, reverse=True):
		same_device = (candidate.get("device_id") or "").strip() == device_serial_number
		same_lt = (candidate.get("log_type") or None) == (resolved_log_type or None)
		if not (same_device or same_lt):
			continue
		other_owner = frappe.db.sql(
			"""
			SELECT `name`
			FROM `tabBiometric Punch Log`
			WHERE `employee_checkin` = %s
			  AND `name` != %s
			LIMIT 1
			LOCK IN SHARE MODE
			""",
			(candidate["name"], punch_uid),
		)
		if not other_owner:
			return candidate

	return None


def _find_debounce_conflict(
	*,
	employee: str,
	punch_time: datetime,
	debounce_minutes: int,
) -> dict[str, Any] | None:
	"""Return nearest existing Employee Checkin within +/- debounce_minutes via LOCK IN SHARE MODE current read."""
	if debounce_minutes <= 0:
		return None
	window_start = punch_time - timedelta(minutes=debounce_minutes)
	window_end = punch_time + timedelta(minutes=debounce_minutes)
	rows = frappe.db.sql(
		"""
		SELECT `name`, `time`, `device_id`, `log_type`
		FROM `tabEmployee Checkin`
		WHERE `employee` = %s
		  AND `time` BETWEEN %s AND %s
		ORDER BY ABS(TIMESTAMPDIFF(SECOND, `time`, %s)) ASC, `creation` ASC
		LIMIT 1
		LOCK IN SHARE MODE
		""",
		(employee, window_start, window_end, punch_time),
		as_dict=True,
	)
	return rows[0] if rows else None


def _get_or_create_locked_punch_log(
	*,
	punch_uid: str,
	device_serial_number: str,
	branch_id: str,
	device_user_id: str,
	punch_time: datetime,
	punch_state_code: int,
	verify_type_code: int,
	source_channel: str,
	raw_payload_json: str,
	device: dict[str, Any] | None,
	branch_name: str | None,
	actor: str,
) -> tuple[Any, bool]:
	"""Lock existing Biometric Punch Log with FOR UPDATE or insert a new one race-safely."""
	existing = frappe.db.sql(
		"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` = %s FOR UPDATE",
		(punch_uid,),
	)
	if existing:
		return frappe.get_doc("Biometric Punch Log", punch_uid), False

	sp_insert = f"bio_ins_{secrets.token_hex(4)}"
	frappe.db.savepoint(sp_insert)
	try:
		doc = frappe.new_doc("Biometric Punch Log")
		doc.punch_uid = punch_uid
		doc.device = device["name"] if device else None
		doc.device_serial_number = device_serial_number
		doc.branch = (device.get("branch") if device else None) or branch_name
		doc.branch_id = branch_id
		doc.device_user_id = device_user_id
		doc.punch_time = punch_time
		doc.punch_state_code = cint(punch_state_code)
		doc.verify_type_code = cint(verify_type_code)
		doc.source_channel = source_channel
		doc.status = PUNCH_STATUS_PENDING
		doc.raw_payload = raw_payload_json
		doc.processing_history = append_processing_history(
			None,
			{
				"actor": actor,
				"from_status": None,
				"to_status": PUNCH_STATUS_PENDING,
				"outcome_code": "STAGED_ON_CLOUD",
				"note": f"Staged from {source_channel}",
			},
		)
		doc.insert(ignore_permissions=True)
		return doc, True
	except Exception as exc:
		# Handle concurrent insert race cleanly inside caller's transaction
		if isinstance(exc, (frappe.DuplicateEntryError, frappe.UniqueValidationError)) or (
			getattr(exc, "args", None) and exc.args[0] == 1062
		):
			frappe.db.rollback(save_point=sp_insert)
			frappe.db.sql(
				"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` = %s FOR UPDATE",
				(punch_uid,),
			)
			return frappe.get_doc("Biometric Punch Log", punch_uid), False
		raise


def _update_punch_log_and_audit(
	punch_doc: Any,
	*,
	new_status: str,
	outcome_code: str,
	actor: str,
	employee: str | None = None,
	employee_checkin: str | None = None,
	log_type: str | None = None,
	error_message: str | None = None,
	note: str = "",
	is_reprocess: bool = False,
	ignore_links_for_reconciled: bool = False,
) -> None:
	prev_status = punch_doc.status
	punch_doc.status = new_status
	punch_doc.last_outcome_code = outcome_code
	if employee is not None:
		punch_doc.employee = employee
	if employee_checkin is not None:
		punch_doc.employee_checkin = employee_checkin
	if log_type is not None:
		punch_doc.log_type = log_type
	punch_doc.error_message = redact_sensitive_text(error_message or "")

	if is_reprocess:
		punch_doc.reprocess_count = cint(punch_doc.reprocess_count) + 1
		punch_doc.last_reprocessed_by = actor
		punch_doc.last_reprocessed_at = now_datetime()

	punch_doc.processing_history = append_processing_history(
		punch_doc.processing_history,
		{
			"actor": actor,
			"from_status": prev_status,
			"to_status": new_status,
			"outcome_code": outcome_code,
			"employee": punch_doc.employee,
			"employee_checkin": punch_doc.employee_checkin,
			"log_type": punch_doc.log_type,
			"is_reprocess": bool(is_reprocess),
			"note": redact_sensitive_text(note, max_length=300),
		},
	)
	if ignore_links_for_reconciled:
		# Employee (FOR UPDATE) and Employee Checkin (LOCK IN SHARE MODE) were just verified
		# via locking current reads; Frappe's _validate_links() uses a plain MVCC read that
		# cannot see a check-in committed by a competing transaction after our snapshot began.
		punch_doc.flags.ignore_links = True
	punch_doc.save(ignore_permissions=True)


def process_punch_on_cloud(
	punch_data: dict[str, Any],
	*,
	source_channel: str = "Branch Sync",
	actor: str | None = None,
	is_reprocess: bool = False,
	reprocess_note: str | None = None,
) -> PunchProcessResult:
	"""Process a single biometric punch atomically on Cloud HQ without intermediate commits.

	Transaction guarantee:
	- All writes (Biometric Punch Log staging/updates, Employee Checkin creation/reconciliation,
	  and append-only processing_history) execute inside one savepoint within the caller's transaction.
	- Never calls ``frappe.db.commit()``.
	"""
	config = _assert_cloud_role()
	effective_actor = actor or frappe.session.user or "Administrator"

	device_serial = (punch_data.get("device_serial_number") or "").strip()
	branch_id = (punch_data.get("branch_id") or "").strip()
	device_user_id = str(punch_data.get("device_user_id") if punch_data.get("device_user_id") is not None else "").strip()
	punch_time = normalize_punch_time(punch_data.get("punch_time"))
	punch_state_code = cint(punch_data.get("punch_state_code", 0))
	verify_type_code = cint(punch_data.get("verify_type_code", 0))
	device_name = (punch_data.get("device") or "").strip() or None
	branch_name = (punch_data.get("branch") or "").strip() or None

	punch_uid = compute_punch_uid(device_serial, device_user_id, punch_time)
	if punch_data.get("punch_uid") and str(punch_data["punch_uid"]).strip() != punch_uid:
		frappe.throw(
			_("Supplied punch_uid '{0}' does not match deterministic UID '{1}'.").format(
				punch_data["punch_uid"], punch_uid
			)
		)

	raw_payload_json = (
		punch_data["raw_payload"]
		if isinstance(punch_data.get("raw_payload"), str) and punch_data.get("raw_payload")
		else json.dumps(
			{
				"device_serial_number": device_serial,
				"branch_id": branch_id,
				"device_user_id": device_user_id,
				"punch_time": format_punch_time(punch_time),
				"punch_state_code": punch_state_code,
				"verify_type_code": verify_type_code,
				"source_channel": source_channel,
			},
			sort_keys=True,
			separators=(",", ":"),
			ensure_ascii=False,
		)
	)

	device = _load_device_info(device_name, device_serial)

	sp_main = f"bio_proc_{secrets.token_hex(4)}"
	frappe.db.savepoint(sp_main)
	try:
		punch_doc, _created = _get_or_create_locked_punch_log(
			punch_uid=punch_uid,
			device_serial_number=device_serial,
			branch_id=branch_id,
			device_user_id=device_user_id,
			punch_time=punch_time,
			punch_state_code=punch_state_code,
			verify_type_code=verify_type_code,
			source_channel=source_channel,
			raw_payload_json=raw_payload_json,
			device=device,
			branch_name=branch_name,
			actor=effective_actor,
		)

		# Idempotent short-circuit if already linked to a valid Employee Checkin (current read)
		if (
			punch_doc.status == PUNCH_STATUS_PROCESSED
			and punch_doc.employee_checkin
			and frappe.db.sql(
				"SELECT `name` FROM `tabEmployee Checkin` WHERE `name` = %s LOCK IN SHARE MODE",
				(punch_doc.employee_checkin,),
			)
		):
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_PROCESSED,
				outcome_code="ALREADY_PROCESSED",
				employee=punch_doc.employee,
				employee_checkin=punch_doc.employee_checkin,
				log_type=punch_doc.log_type,
			)

		# 1. Resolve Employee by Attendance Device ID
		emp, emp_err = _lookup_employee_by_device_id(device_user_id)
		if emp_err == "UNMAPPED_EMPLOYEE" or emp_err == "EMPTY_DEVICE_USER_ID":
			msg = f"No Employee mapped with Attendance Device ID '{device_user_id}'."
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_UNMAPPED,
				outcome_code=emp_err,
				actor=effective_actor,
				error_message=msg,
				note=reprocess_note or msg,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_UNMAPPED,
				outcome_code=emp_err,
				error_message=msg,
			)

		if emp_err == "AMBIGUOUS_EMPLOYEE_MAPPING":
			msg = f"Multiple Employee records share Attendance Device ID '{device_user_id}'."
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_ERROR,
				outcome_code=emp_err,
				actor=effective_actor,
				error_message=msg,
				note=reprocess_note or msg,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_ERROR,
				outcome_code=emp_err,
				error_message=msg,
			)

		# Serialize all concurrent punch processing for this employee via single-row PK FOR UPDATE
		# and re-read current Employee status under MariaDB REPEATABLE READ.
		locked_emp = _lock_employee_current_row(emp["name"])
		if not locked_emp:
			msg = f"Employee '{emp['name']}' no longer exists."
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_UNMAPPED,
				outcome_code="UNMAPPED_EMPLOYEE",
				actor=effective_actor,
				error_message=msg,
				note=reprocess_note or msg,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_UNMAPPED,
				outcome_code="UNMAPPED_EMPLOYEE",
				error_message=msg,
			)
		emp = locked_emp

		# Strict Active employee guard (catches Inactive, Left, and Suspended)
		emp_status = (emp.get("status") or "").strip()
		if emp_status != "Active":
			code = f"EMPLOYEE_STATUS_{emp_status.upper() or 'UNKNOWN'}"
			msg = f"Employee '{emp['name']}' has status '{emp_status}'; only Active employees receive check-ins."
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_INACTIVE,
				outcome_code=code,
				actor=effective_actor,
				employee=emp["name"],
				error_message=msg,
				note=reprocess_note or msg,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_INACTIVE,
				outcome_code=code,
				employee=emp["name"],
				error_message=msg,
			)

		# 2. Resolve Log Type (guarding HRMS v15.60.4 get_shift_type omission)
		resolved_log_type, log_type_err = _resolve_log_type_for_punch(
			employee=emp["name"],
			punch_time=punch_time,
			punch_state_code=punch_state_code,
			device=device,
		)
		if log_type_err:
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_ERROR,
				outcome_code="SHIFT_REQUIRES_LOG_TYPE",
				actor=effective_actor,
				employee=emp["name"],
				error_message=log_type_err,
				note=reprocess_note or log_type_err,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_ERROR,
				outcome_code="SHIFT_REQUIRES_LOG_TYPE",
				employee=emp["name"],
				error_message=log_type_err,
			)

		# 3. Crash-safe idempotent reconciliation BEFORE debounce check
		existing_checkin = _find_reconcilable_checkin(
			punch_uid=punch_uid,
			employee=emp["name"],
			punch_time=punch_time,
			device_serial_number=device_serial,
			resolved_log_type=resolved_log_type,
		)
		if existing_checkin:
			note_txt = reprocess_note or f"Reconciled to existing Employee Checkin {existing_checkin['name']}"
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_PROCESSED,
				outcome_code="RECONCILED_EXISTING_CHECKIN",
				actor=effective_actor,
				employee=emp["name"],
				employee_checkin=existing_checkin["name"],
				log_type=existing_checkin.get("log_type") or resolved_log_type or "",
				error_message="",
				note=note_txt,
				is_reprocess=is_reprocess,
				ignore_links_for_reconciled=True,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_PROCESSED,
				outcome_code="RECONCILED_EXISTING_CHECKIN",
				employee=emp["name"],
				employee_checkin=existing_checkin["name"],
				log_type=existing_checkin.get("log_type") or resolved_log_type,
				reconciled_existing=True,
			)

		# 4. Configurable N-minute debounce window (replaces nonexistent HRMS Strict Check-in Buffer)
		device_debounce = cint((device or {}).get("debounce_minutes"))
		debounce_mins = (
			device_debounce
			if device_debounce > 0
			else cint(getattr(config, "default_debounce_minutes", 5))
		)
		debounce_conflict = _find_debounce_conflict(
			employee=emp["name"],
			punch_time=punch_time,
			debounce_minutes=debounce_mins,
		)
		if debounce_conflict:
			delta_sec = abs(int((punch_time - normalize_punch_time(debounce_conflict["time"])).total_seconds()))
			note_txt = (
				f"Suppressed within {debounce_mins}m debounce window "
				f"({delta_sec}s from Employee Checkin {debounce_conflict['name']})."
			)
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_DUPLICATE,
				outcome_code="DEBOUNCE_SUPPRESSED",
				actor=effective_actor,
				employee=emp["name"],
				error_message="",
				note=reprocess_note or note_txt,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_DUPLICATE,
				outcome_code="DEBOUNCE_SUPPRESSED",
				employee=emp["name"],
			)

		# 5. Geolocation compatibility check (HR Settings.allow_geolocation_tracking)
		latitude = None
		longitude = None
		geo_enabled = cint(frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking"))
		if geo_enabled:
			latitude = flt((device or {}).get("latitude"))
			longitude = flt((device or {}).get("longitude"))
			if not (latitude or longitude):
				msg = (
					"HR Settings.allow_geolocation_tracking is enabled, but Biometric Device "
					f"'{device_serial}' has no latitude/longitude configured."
				)
				_update_punch_log_and_audit(
					punch_doc,
					new_status=PUNCH_STATUS_ERROR,
					outcome_code="MISSING_DEVICE_GEOLOCATION",
					actor=effective_actor,
					employee=emp["name"],
					error_message=msg,
					note=reprocess_note or msg,
					is_reprocess=is_reprocess,
				)
				return PunchProcessResult(
					punch_uid=punch_uid,
					status=PUNCH_STATUS_ERROR,
					outcome_code="MISSING_DEVICE_GEOLOCATION",
					employee=emp["name"],
					error_message=msg,
				)

		# 6. Create Employee Checkin inside the same transaction with concurrent duplicate reconciliation
		sp_checkin = f"bio_ckin_{secrets.token_hex(4)}"
		frappe.db.savepoint(sp_checkin)
		try:
			checkin = frappe.new_doc("Employee Checkin")
			checkin.employee = emp["name"]
			checkin.employee_name = emp.get("employee_name")
			checkin.time = punch_time
			checkin.device_id = device_serial
			if resolved_log_type:
				checkin.log_type = resolved_log_type
			if geo_enabled:
				checkin.latitude = latitude
				checkin.longitude = longitude
			checkin.insert(ignore_permissions=True)
		except frappe.ValidationError as val_exc:
			frappe.db.rollback(save_point=sp_checkin)
			# Check if a concurrent worker created the exact Employee Checkin
			raced = _find_reconcilable_checkin(
				punch_uid=punch_uid,
				employee=emp["name"],
				punch_time=punch_time,
				device_serial_number=device_serial,
				resolved_log_type=resolved_log_type,
			)
			if raced:
				_update_punch_log_and_audit(
					punch_doc,
					new_status=PUNCH_STATUS_PROCESSED,
					outcome_code="RECONCILED_EXISTING_CHECKIN",
					actor=effective_actor,
					employee=emp["name"],
					employee_checkin=raced["name"],
					log_type=raced.get("log_type") or resolved_log_type or "",
					error_message="",
					note=reprocess_note or f"Reconciled after concurrent insert with {raced['name']}",
					is_reprocess=is_reprocess,
					ignore_links_for_reconciled=True,
				)
				return PunchProcessResult(
					punch_uid=punch_uid,
					status=PUNCH_STATUS_PROCESSED,
					outcome_code="RECONCILED_EXISTING_CHECKIN",
					employee=emp["name"],
					employee_checkin=raced["name"],
					log_type=raced.get("log_type") or resolved_log_type,
					reconciled_existing=True,
				)

			err_txt = redact_sensitive_text(str(val_exc))
			_update_punch_log_and_audit(
				punch_doc,
				new_status=PUNCH_STATUS_ERROR,
				outcome_code="CHECKIN_VALIDATION_ERROR",
				actor=effective_actor,
				employee=emp["name"],
				error_message=err_txt,
				note=reprocess_note or err_txt,
				is_reprocess=is_reprocess,
			)
			return PunchProcessResult(
				punch_uid=punch_uid,
				status=PUNCH_STATUS_ERROR,
				outcome_code="CHECKIN_VALIDATION_ERROR",
				employee=emp["name"],
				error_message=err_txt,
			)

		_update_punch_log_and_audit(
			punch_doc,
			new_status=PUNCH_STATUS_PROCESSED,
			outcome_code="CHECKIN_CREATED",
			actor=effective_actor,
			employee=emp["name"],
			employee_checkin=checkin.name,
			log_type=checkin.log_type or "",
			error_message="",
			note=reprocess_note or f"Created Employee Checkin {checkin.name}",
			is_reprocess=is_reprocess,
		)
		return PunchProcessResult(
			punch_uid=punch_uid,
			status=PUNCH_STATUS_PROCESSED,
			outcome_code="CHECKIN_CREATED",
			employee=emp["name"],
			employee_checkin=checkin.name,
			log_type=checkin.log_type,
		)
	except Exception:
		frappe.db.rollback(save_point=sp_main)
		raise


def _assert_reprocess_permission() -> str:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Login is required to reprocess biometric punches."), frappe.PermissionError)
	if user == "Administrator":
		return user
	roles = set(frappe.get_roles(user))
	if not (roles & AUTHORIZED_REPROCESS_ROLES):
		frappe.throw(
			_("Only System Manager or HR Manager may reprocess biometric punches."),
			frappe.PermissionError,
		)
	return user


@frappe.whitelist()
def reprocess_biometric_punches(
	punch_uids: list[str] | str | None = None,
	status_filter: str | None = None,
	branch_id: str | None = None,
	limit: int = 200,
	reprocess_note: str | None = None,
) -> dict[str, Any]:
	"""Auditable, bounded Cloud HQ reprocessing of unmapped/error/inactive/pending biometric punches."""
	actor = _assert_reprocess_permission()
	_assert_cloud_role()

	bounded_limit = max(1, min(cint(limit or 200), MAX_REPROCESS_BATCH))

	if isinstance(punch_uids, str):
		punch_uids = json.loads(punch_uids)

	filters: dict[str, Any] = {}
	if punch_uids:
		if not isinstance(punch_uids, list) or len(punch_uids) > MAX_REPROCESS_BATCH:
			frappe.throw(_("punch_uids must be a list of at most {0} items.").format(MAX_REPROCESS_BATCH))
		filters["name"] = ["in", [str(x).strip() for x in punch_uids if str(x).strip()]]
	else:
		if status_filter:
			if status_filter not in REPROCESSABLE_STATUSES:
				frappe.throw(_("Status '{0}' is not reprocessable.").format(status_filter))
			filters["status"] = status_filter
		else:
			filters["status"] = ["in", list(REPROCESSABLE_STATUSES)]
		if branch_id:
			filters["branch_id"] = branch_id.strip()

	rows = frappe.get_all(
		"Biometric Punch Log",
		filters=filters,
		fields=[
			"name",
			"punch_uid",
			"device",
			"device_serial_number",
			"branch",
			"branch_id",
			"device_user_id",
			"punch_time",
			"punch_state_code",
			"verify_type_code",
			"source_channel",
			"raw_payload",
		],
		order_by="punch_time asc, creation asc",
		limit_page_length=bounded_limit,
	)

	summary: dict[str, Any] = {
		"total": len(rows),
		"processed": 0,
		"reconciled": 0,
		"duplicates": 0,
		"unmapped": 0,
		"inactive": 0,
		"errors": 0,
		"results": [],
	}

	for row in rows:
		res = process_punch_on_cloud(
			row,
			source_channel=row.get("source_channel") or "Branch Sync",
			actor=actor,
			is_reprocess=True,
			reprocess_note=reprocess_note or "Manual reprocess",
		)
		summary["results"].append(res.to_dict())
		if res.status == PUNCH_STATUS_PROCESSED:
			summary["processed"] += 1
			if res.reconciled_existing:
				summary["reconciled"] += 1
		elif res.status == PUNCH_STATUS_DUPLICATE:
			summary["duplicates"] += 1
		elif res.status == PUNCH_STATUS_UNMAPPED:
			summary["unmapped"] += 1
		elif res.status == PUNCH_STATUS_INACTIVE:
			summary["inactive"] += 1
		else:
			summary["errors"] += 1

	return summary
