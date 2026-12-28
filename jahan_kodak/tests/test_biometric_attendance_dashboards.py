# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Phase 5 automated tests for Cloud HQ & Local Branch Biometric Monitoring Dashboards.

Verification scope:
- Runs strictly on ``development.localhost`` (never accesses ``branch01.local``).
- Never connects to physical ZKTeco K70 hardware or performs live external network calls.
- Covers:
  1. API & Security: server-role isolation, authentication, RBAC, POST method enforcement,
     branch-level isolation (``User.branch_id`` & ``User Permission``), secret redaction,
     invalid filter rejection, bounded pagination, and empty-DB resilience.
  2. Cloud HQ Dashboard: fleet & branch health, device communication health, Inbox status
     aggregation & filtering, exception triage + Phase 4 diagnostics reuse, event inspection,
     Shift Type watermarks, Run History, safe recovery actions, and ZERO HRMS Auto Attendance
     invocation.
  3. Local Branch Dashboard: connection status & sanitized Cloud URL, device telemetry
     (clock skew, capacity warnings), Outbox aggregation & filtering, Punch Stream scoping,
     Branch Run History, strict cross-branch isolation, and safe Phase 2-3 action delegation.
  4. Desk Pages: Frappe standard Page JSON validation and real JavaScript execution of both
     ``cloud_attendance_sync_monitor.js`` and ``branch_attendance_sync_monitor.js`` in Node.js
     VM verifying loading/empty/success/error states, filters, pagination, unauthorized action
     hiding, confirmation gates on mutations, XSS escaping, and zero console errors.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import (
	attendance_completion,
	branch_dashboard_api,
	cloud_dashboard_api,
	constants,
	inbox,
	outbox,
	sync_scheduler,
	transport,
	zk_pull,
)


class TestBiometricAttendanceDashboards(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		frappe.set_user("Administrator")
		self._run_tag = secrets.token_hex(4).upper()
		self._test_started_at = datetime.now() - timedelta(seconds=2)

		self._created_branches: list[str] = []
		self._created_cbm: list[str] = []
		self._created_devices: list[str] = []
		self._created_shifts: list[str] = []
		self._created_employees: list[str] = []
		self._created_users: list[str] = []
		self._created_user_perms: list[str] = []
		self._created_inbox: list[str] = []
		self._created_outbox: list[str] = []
		self._created_punches: list[str] = []
		self._created_run_logs: list[str] = []

		cfg = frappe.get_single("Attendance Sync Config")
		self._orig_sync_cfg = {
			"enabled": cfg.enabled,
			"server_role": cfg.server_role,
			"branch": cfg.branch,
			"branch_id": cfg.branch_id,
			"cloud_url": cfg.cloud_url,
			"api_key": cfg.api_key,
			"delivery_mode": cfg.delivery_mode,
			"fallback_to_outbox_on_direct_failure": cfg.fallback_to_outbox_on_direct_failure,
			"auto_advance_shift_last_sync": cfg.auto_advance_shift_last_sync,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
			"flash_capacity_warn_threshold": cfg.flash_capacity_warn_threshold,
			"max_clock_skew_seconds": cfg.max_clock_skew_seconds,
			"default_debounce_minutes": cfg.default_debounce_minutes,
		}
		self._had_auth_secret = bool(
			frappe.db.exists(
				"__Auth",
				{
					"doctype": "Attendance Sync Config",
					"name": "Attendance Sync Config",
					"fieldname": "api_secret",
				},
			)
		)
		self._orig_api_secret = (
			cfg.get_password("api_secret", raise_exception=False) if self._had_auth_secret else None
		)

		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")
		if self._orig_geo:
			frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 0)

		self.company = (
			frappe.db.get_value("Company", {}, "name")
			or frappe.defaults.get_global_default("company")
		)
		self.assertTrue(bool(self.company), "Expected an existing Company on development.localhost")

		self.branch_a_id = f"P5BRA_{self._run_tag}"
		self.branch_a_name = f"P5 Branch A {self._run_tag}"
		self.branch_b_id = f"P5BRB_{self._run_tag}"
		self.branch_b_name = f"P5 Branch B {self._run_tag}"

		self.secret_a = f"P5_SUPER_SECRET_A_{secrets.token_hex(6)}"
		self.secret_b = f"P5_SUPER_SECRET_B_{secrets.token_hex(6)}"
		self.key_a = f"P5_API_KEY_A_{self._run_tag}"
		self.key_b = f"P5_API_KEY_B_{self._run_tag}"

		self._create_branch(self.branch_a_name)
		self._create_branch(self.branch_b_name)
		self._create_cbm(self.branch_a_id, self.key_a, self.secret_a, is_active=1)
		self._create_cbm(self.branch_b_id, self.key_b, self.secret_b, is_active=0)

		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_CLOUD,
			auto_advance_shift_last_sync=1,
			stale_device_alert_minutes=30,
			flash_capacity_warn_threshold=80,
			max_clock_skew_seconds=120,
		)
		frappe.db.commit()

	def tearDown(self):
		frappe.set_user("Administrator")
		try:
			frappe.db.rollback()
		except Exception:
			pass

		# Clean Attendance, Checkins, Comments, Shift Assignments for synthetic employees
		if self._created_employees:
			att_names = frappe.get_all(
				"Attendance", filters={"employee": ["in", self._created_employees]}, pluck="name"
			)
			for an in att_names:
				frappe.db.delete("Comment", {"reference_doctype": "Attendance", "reference_name": an})
				frappe.db.sql("DELETE FROM `tabAttendance` WHERE `name` = %s", (an,))

			ck_names = frappe.get_all(
				"Employee Checkin", filters={"employee": ["in", self._created_employees]}, pluck="name"
			)
			for cn in ck_names:
				frappe.db.delete("Comment", {"reference_doctype": "Employee Checkin", "reference_name": cn})
			if ck_names:
				frappe.db.delete("Employee Checkin", {"name": ["in", ck_names]})

			frappe.db.delete("Shift Assignment", {"employee": ["in", self._created_employees]})

		branch_ids = [self.branch_a_id, self.branch_b_id]
		if self._created_inbox:
			frappe.db.delete("Attendance Sync Inbox", {"name": ["in", self._created_inbox]})
		frappe.db.delete("Attendance Sync Inbox", {"branch_id": ["in", branch_ids]})

		if self._created_outbox:
			frappe.db.delete("Attendance Sync Outbox", {"name": ["in", self._created_outbox]})
		frappe.db.delete("Attendance Sync Outbox", {"branch_id": ["in", branch_ids]})

		if self._created_punches:
			frappe.db.delete("Biometric Punch Log", {"name": ["in", self._created_punches]})
		frappe.db.delete("Biometric Punch Log", {"branch_id": ["in", branch_ids]})

		if self._created_run_logs:
			frappe.db.delete("Attendance Sync Run Log", {"name": ["in", self._created_run_logs]})
		frappe.db.sql(
			"""
			DELETE FROM `tabAttendance Sync Run Log`
			WHERE `branch_id` IN (%s, %s)
			   OR (`creation` >= %s AND `run_type` IN (%s, %s, %s, %s, %s, %s))
			""",
			(
				self.branch_a_id,
				self.branch_b_id,
				self._test_started_at,
				"Cloud Inbox Process",
				"Shift Watermark Advance",
				"Outbox Batch Push",
				"K40 LAN Pull",
				"Watermark Sync",
				"USB Import",
			),
		)

		if self._created_devices:
			frappe.db.delete("Biometric Device Shift", {"parent": ["in", self._created_devices]})
			frappe.db.delete("__Auth", {"doctype": "Biometric Device", "name": ["in", self._created_devices]})
			frappe.db.delete("Biometric Device", {"name": ["in", self._created_devices]})

		if self._created_shifts:
			frappe.db.delete("Shift Type", {"name": ["in", self._created_shifts]})

		if self._created_employees:
			frappe.db.delete("Employee", {"name": ["in", self._created_employees]})

		if self._created_user_perms:
			frappe.db.delete("User Permission", {"name": ["in", self._created_user_perms]})

		for email in self._created_users:
			frappe.db.delete("User Permission", {"user": email})
			frappe.db.delete("Has Role", {"parent": email})
			frappe.db.delete("__Auth", {"doctype": "User", "name": email})
			frappe.db.delete("User", {"name": email})

		if self._created_cbm:
			frappe.db.delete("__Auth", {"doctype": "Cloud Branch Master", "name": ["in", self._created_cbm]})
			frappe.db.delete("Cloud Branch Master", {"name": ["in", self._created_cbm]})

		if self._created_branches:
			frappe.db.delete("Branch", {"name": ["in", self._created_branches]})

		# Restore Attendance Sync Config cleanly to original disabled Local Branch baseline
		cfg = frappe.get_single("Attendance Sync Config")
		for k, v in self._orig_sync_cfg.items():
			setattr(cfg, k, v)
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)
		if self._had_auth_secret and self._orig_api_secret is not None:
			from frappe.utils.password import set_encrypted_password

			set_encrypted_password(
				"Attendance Sync Config", "Attendance Sync Config", self._orig_api_secret, "api_secret"
			)
		else:
			frappe.db.delete(
				"__Auth",
				{
					"doctype": "Attendance Sync Config",
					"name": "Attendance Sync Config",
					"fieldname": "api_secret",
				},
			)

		if self._orig_geo is not None:
			frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", self._orig_geo)

		frappe.db.commit()
		frappe.set_user(self._orig_user)
		super().tearDown()

	# ------------------------------------------------------------------
	# Fixture Builders
	# ------------------------------------------------------------------
	def _set_config(self, **kwargs: Any) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		if kwargs.get("server_role") == constants.SERVER_ROLE_BRANCH and kwargs.get("enabled"):
			kwargs.setdefault("branch", self.branch_a_name)
			kwargs.setdefault("branch_id", self.branch_a_id)
			kwargs.setdefault("cloud_url", "https://cloud.example.local")
			kwargs.setdefault("api_key", self.key_a)
			kwargs.setdefault("api_secret", self.secret_a)
		for k, v in kwargs.items():
			setattr(cfg, k, v)
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)
		frappe.db.commit()

	def _create_branch(self, name: str) -> str:
		if not frappe.db.exists("Branch", name):
			d: dict[str, Any] = {"doctype": "Branch", "branch": name}
			if frappe.get_meta("Branch").has_field("custom_company"):
				d["custom_company"] = self.company
			doc = frappe.get_doc(d)
			doc.insert(ignore_permissions=True)
			self._created_branches.append(doc.name)
		return name

	def _create_cbm(self, branch_id: str, api_key: str, api_secret: str, *, is_active: int = 1) -> Any:
		doc = frappe.get_doc(
			{
				"doctype": "Cloud Branch Master",
				"branch_id": branch_id,
				"api_key": api_key,
				"api_secret": api_secret,
				"is_active": is_active,
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_cbm.append(doc.name)
		return doc

	def _create_shift(self, suffix: str, *, last_sync_of_checkin: datetime | None = None, auto_update: int = 0) -> Any:
		name = f"P5 Shift {suffix} {self._run_tag}"
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"__newname": name,
				"start_time": "08:00:00",
				"end_time": "17:00:00",
				"enable_auto_attendance": 1,
				"auto_update_last_sync": auto_update,
				"process_attendance_after": "2026-12-20",
				"last_sync_of_checkin": last_sync_of_checkin,
				"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
				"working_hours_calculation_based_on": "First Check-in and Last Check-out",
				"begin_check_in_before_shift_start_time": 60,
				"allow_check_out_after_shift_end_time": 60,
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_shifts.append(doc.name)
		return doc

	def _create_device(
		self,
		suffix: str,
		*,
		branch_name: str | None = None,
		branch_id: str | None = None,
		enabled: int = 1,
		connection_status: str = "Online",
		last_heartbeat_at: datetime | None = None,
		last_device_time: datetime | None = None,
		last_successful_pull_at: datetime | None = None,
		last_sync_watermark: datetime | None = None,
		device_log_count: int = 1200,
		device_log_capacity: int = 80000,
		linked_shifts: list[str] | None = None,
		last_error: str = "",
	) -> Any:
		sn = f"P5SN_{suffix}_{self._run_tag}"
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Device",
				"device_name": f"P5 Dev {suffix} {self._run_tag}",
				"device_model": "ZKTeco K40",
				"serial_number": sn,
				"branch": branch_name or self.branch_a_name,
				"branch_id": branch_id or self.branch_a_id,
				"enabled": enabled,
				"ip_address": "192.168.77.21",
				"port": 4370,
				"comm_key": 987654,
				"connection_status": connection_status,
				"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
				"linked_shifts": [{"shift_type": s} for s in (linked_shifts or [])],
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Biometric Device",
			doc.name,
			{
				"last_heartbeat_at": last_heartbeat_at,
				"last_device_time": last_device_time,
				"last_successful_pull_at": last_successful_pull_at,
				"last_sync_watermark": last_sync_watermark,
				"device_log_count": device_log_count,
				"device_log_capacity": device_log_capacity,
				"total_punches_ingested": 42,
				"last_error": last_error,
			},
			update_modified=False,
		)
		self._created_devices.append(doc.name)
		return frappe.get_doc("Biometric Device", doc.name)

	def _create_employee(
		self,
		*,
		pin: str,
		suffix: str,
		default_shift: str | None = None,
		status: str = "Active",
	) -> Any:
		emp_data: dict[str, Any] = {
			"doctype": "Employee",
			"employee_number": f"P5EMP-{suffix}-{self._run_tag}",
			"first_name": f"P5Emp{suffix}",
			"last_name": self._run_tag,
			"gender": frappe.db.get_value("Gender", {}, "name") or "Male",
			"date_of_birth": "1994-05-10",
			"date_of_joining": "2026-12-01",
			"company": self.company,
			"status": status,
			"branch": self.branch_a_name,
			"default_shift": default_shift,
			"attendance_device_id": pin,
		}
		if status == "Left":
			emp_data["relieving_date"] = "2026-12-10"
		emp = frappe.get_doc(emp_data)
		emp.insert(ignore_permissions=True)
		self._created_employees.append(emp.name)
		return emp

	def _create_user(
		self,
		suffix: str,
		roles: list[str],
		*,
		branch_id: str | None = None,
		user_perm_branch: str | None = None,
	) -> str:
		email = f"p5_{suffix.lower()}_{self._run_tag.lower()}@example.com"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"P5{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		)
		u.insert(ignore_permissions=True)
		self._created_users.append(email)
		if branch_id and frappe.db.has_column("User", "branch_id"):
			frappe.db.set_value("User", email, "branch_id", branch_id, update_modified=False)
		if user_perm_branch:
			up = frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": email,
					"allow": "Branch",
					"for_value": user_perm_branch,
				}
			)
			up.insert(ignore_permissions=True)
			self._created_user_perms.append(up.name)
		return email

	def _insert_inbox(
		self,
		*,
		branch_id: str,
		device: Any | None,
		device_serial: str,
		pin: str,
		punch_time: datetime,
		status: str = constants.INBOX_STATUS_RECEIVED,
		punch_outcome: str = "",
		last_error: str = "",
		processed_at: datetime | None = None,
	) -> Any:
		uid = constants.compute_punch_uid(device_serial, pin, punch_time)
		canon = inbox.build_canonical_event_dict(
			branch_id=branch_id,
			device_serial_number=device_serial,
			device_user_id=pin,
			punch_time=punch_time,
		)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Inbox",
				"event_id": uid,
				"branch_id": branch_id,
				"branch": device.branch if device else None,
				"device_serial_number": device_serial,
				"device": device.name if device else None,
				"delivery_mode": inbox.DELIVERY_MODE_INBOX_OUTBOX,
				"punch_time": punch_time,
				"status": status,
				"punch_outcome": punch_outcome,
				"received_at": punch_time,
				"processed_at": processed_at,
				"last_error": last_error,
				"payload_hash": inbox.compute_event_payload_hash(canon),
				"payload_json": constants.canonical_json_bytes(canon).decode("utf-8"),
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_inbox.append(doc.name)
		return doc

	def _insert_punch_log(
		self,
		*,
		device: Any,
		pin: str,
		punch_time: datetime,
		status: str = constants.PUNCH_STATUS_PENDING,
		source_channel: str = "LAN Pull",
		employee: str | None = None,
		error_message: str = "",
	) -> Any:
		uid = constants.compute_punch_uid(device.serial_number, pin, punch_time)
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": uid,
				"device": device.name,
				"device_serial_number": device.serial_number,
				"branch": device.branch,
				"branch_id": device.branch_id,
				"device_user_id": pin,
				"punch_time": punch_time,
				"punch_state_code": 0,
				"verify_type_code": 1,
				"source_channel": source_channel,
				"status": status,
				"employee": employee,
				"error_message": error_message,
				"raw_payload": json.dumps({"pin": pin, "ts": constants.format_punch_time(punch_time)}),
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_punches.append(doc.name)
		return doc

	def _insert_outbox(
		self,
		*,
		punch_doc: Any,
		status: str = constants.OUTBOX_STATUS_PENDING,
		retry_count: int = 0,
		last_error: str = "",
		synced_at: datetime | None = None,
	) -> Any:
		canon = inbox.build_canonical_event_dict(
			branch_id=punch_doc.branch_id,
			device_serial_number=punch_doc.device_serial_number,
			device_user_id=punch_doc.device_user_id,
			punch_time=punch_doc.punch_time,
			punch_state_code=punch_doc.punch_state_code,
			verify_type_code=punch_doc.verify_type_code,
			raw_payload=punch_doc.raw_payload,
		)
		payload_json = constants.canonical_json_bytes(canon).decode("utf-8")
		payload_hash = inbox.compute_event_payload_hash(canon)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Outbox",
				"event_id": punch_doc.punch_uid,
				"branch_id": punch_doc.branch_id,
				"device": punch_doc.device,
				"device_serial_number": punch_doc.device_serial_number,
				"punch_log": punch_doc.name,
				"punch_time": punch_doc.punch_time,
				"delivery_origin": outbox.DELIVERY_ORIGIN_ASYNC_OUTBOX,
				"status": status,
				"retry_count": retry_count,
				"synced_at": synced_at,
				"last_error": last_error,
				"payload_hash": payload_hash,
				"payload_json": payload_json,
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_outbox.append(doc.name)
		return doc

	def _insert_run_log(
		self,
		*,
		server_role: str,
		run_type: str,
		branch_id: str,
		device: str | None = None,
		status: str = "Success",
		started_at: datetime | None = None,
		duration_ms: int = 1250,
		records_fetched: int = 10,
		records_synced: int = 10,
		records_failed: int = 0,
		message: str = "OK",
	) -> Any:
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Run Log",
				"run_type": run_type,
				"server_role": server_role,
				"branch_id": branch_id,
				"device": device,
				"status": status,
				"started_at": started_at or datetime(2026, 12, 24, 10, 0, 0),
				"duration_ms": duration_ms,
				"records_fetched": records_fetched,
				"records_new": records_synced,
				"records_synced": records_synced,
				"records_failed": records_failed,
				"message": message,
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_run_logs.append(doc.name)
		return doc

	# ------------------------------------------------------------------
	# 1. Server Role Isolation (Cloud vs Local Branch)
	# ------------------------------------------------------------------
	def test_server_role_isolation_rejects_cross_role_dashboards(self):
		# On Cloud (HQ): ALL Branch dashboard endpoints MUST raise PermissionError
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		for fn in (
			branch_dashboard_api.get_branch_dashboard_overview,
			branch_dashboard_api.get_branch_outbox_records,
			branch_dashboard_api.get_branch_punch_stream,
			branch_dashboard_api.get_branch_run_history,
			branch_dashboard_api.test_branch_cloud_connectivity,
			branch_dashboard_api.trigger_branch_delivery_now,
		):
			with self.assertRaises(frappe.PermissionError):
				fn()

		# On Local Branch: ALL Cloud dashboard endpoints MUST raise PermissionError
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		for fn in (
			cloud_dashboard_api.get_cloud_dashboard_overview,
			cloud_dashboard_api.get_cloud_inbox_records,
			cloud_dashboard_api.get_cloud_exceptions,
			cloud_dashboard_api.get_cloud_shift_watermarks,
			cloud_dashboard_api.get_cloud_run_history,
			cloud_dashboard_api.trigger_cloud_inbox_processing,
			cloud_dashboard_api.advance_cloud_shift_watermarks,
		):
			with self.assertRaises(frappe.PermissionError):
				fn()

	# ------------------------------------------------------------------
	# 2. Authentication, RBAC & POST Method Enforcement
	# ------------------------------------------------------------------
	def test_authentication_rbac_and_post_method_enforcement(self):
		# Verify POST-only restrictions on ALL state-changing dashboard endpoints
		for post_fn in (
			cloud_dashboard_api.retry_cloud_inbox_entries,
			cloud_dashboard_api.trigger_cloud_inbox_processing,
			cloud_dashboard_api.reprocess_cloud_punch_logs,
			cloud_dashboard_api.refresh_cloud_unassigned_checkin_shifts,
			cloud_dashboard_api.requeue_cloud_skipped_checkins,
			cloud_dashboard_api.advance_cloud_shift_watermarks,
			branch_dashboard_api.pull_branch_device_now,
			branch_dashboard_api.refresh_branch_device_status,
			branch_dashboard_api.test_branch_cloud_connectivity,
			branch_dashboard_api.retry_branch_outbox_entries,
			branch_dashboard_api.trigger_branch_delivery_now,
		):
			self.assertEqual(
				frappe.allowed_http_methods_for_whitelisted_func.get(post_fn),
				["POST"],
				f"{post_fn.__name__} must enforce POST",
			)

		hr_user = self._create_user("HRUSR", ["HR User"])
		br_mgr = self._create_user("BRMGR", ["Branch Manager"])
		hr_mgr = self._create_user("HRMGR", ["HR Manager"])
		sys_mgr = self._create_user("SYSMGR", ["System Manager"])
		frappe.db.commit()

		# A. Cloud HQ RBAC
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		for blocked in ("Guest", hr_user, br_mgr):
			frappe.set_user(blocked)
			with self.assertRaises(frappe.PermissionError):
				cloud_dashboard_api.get_cloud_dashboard_overview()
			with self.assertRaises(frappe.PermissionError):
				cloud_dashboard_api.get_cloud_inbox_records()

		# HR Manager can read Cloud dashboard & recover HR exceptions, but CANNOT run System Manager actions
		frappe.set_user(hr_mgr)
		ov_hr = cloud_dashboard_api.get_cloud_dashboard_overview()
		self.assertEqual(ov_hr["status"], "OK")
		self.assertFalse(ov_hr["capabilities"]["can_retry_inbox"])
		self.assertFalse(ov_hr["capabilities"]["can_advance_shift_watermarks"])
		self.assertFalse(ov_hr["capabilities"]["can_run_hrms_auto_attendance"])
		self.assertTrue(ov_hr["capabilities"]["can_reprocess_punches"])
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.retry_cloud_inbox_entries()
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.trigger_cloud_inbox_processing()
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.advance_cloud_shift_watermarks()

		# System Manager gets full Cloud operational capabilities (still NEVER HRMS Auto Attendance!)
		frappe.set_user(sys_mgr)
		ov_sm = cloud_dashboard_api.get_cloud_dashboard_overview()
		self.assertTrue(ov_sm["capabilities"]["can_retry_inbox"])
		self.assertTrue(ov_sm["capabilities"]["can_advance_shift_watermarks"])
		self.assertFalse(ov_sm["capabilities"]["can_run_hrms_auto_attendance"])

		# B. Local Branch RBAC
		frappe.set_user("Administrator")
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		for blocked in ("Guest", hr_user):
			frappe.set_user(blocked)
			with self.assertRaises(frappe.PermissionError):
				branch_dashboard_api.get_branch_dashboard_overview()

		for ro_user in (br_mgr, hr_mgr):
			frappe.set_user(ro_user)
			b_ov = branch_dashboard_api.get_branch_dashboard_overview()
			self.assertEqual(b_ov["status"], "OK")
			self.assertFalse(b_ov["capabilities"]["can_pull_device"])
			self.assertFalse(b_ov["capabilities"]["can_retry_outbox"])
			self.assertFalse(b_ov["capabilities"]["can_trigger_branch_sync"])
			with self.assertRaises(frappe.PermissionError):
				branch_dashboard_api.retry_branch_outbox_entries()
			with self.assertRaises(frappe.PermissionError):
				branch_dashboard_api.trigger_branch_delivery_now()

		frappe.set_user(sys_mgr)
		b_sm = branch_dashboard_api.get_branch_dashboard_overview()
		self.assertTrue(b_sm["capabilities"]["can_pull_device"])
		self.assertTrue(b_sm["capabilities"]["can_retry_outbox"])
		self.assertTrue(b_sm["capabilities"]["can_trigger_branch_sync"])

	# ------------------------------------------------------------------
	# 3. Invalid Filters, Bounded Pagination & Empty DB Handling
	# ------------------------------------------------------------------
	def test_invalid_filters_bounded_pagination_and_empty_db_handling(self):
		# Cloud HQ validation + empty DB responses
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(status="INVALID_STATUS")
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(limit=101)
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(limit=0)
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(offset=-1)
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(from_date="not-a-date")
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(from_date="2026-12-25", to_date="2026-12-20")
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(from_date="2025-01-01", to_date="2026-12-24")
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_inbox_records(punch_uid="bad'; DROP TABLE tabUser;--")
		with self.assertRaises(frappe.ValidationError):
			cloud_dashboard_api.get_cloud_run_history(run_type="UNKNOWN_TYPE")

		empty_ib = cloud_dashboard_api.get_cloud_inbox_records(branch_id=self.branch_a_id)
		self.assertEqual(empty_ib["total"], 0)
		self.assertEqual(empty_ib["records"], [])
		self.assertFalse(empty_ib["has_more"])

		# Local Branch validation + unconfigured/empty branch handling
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_BRANCH, branch=None, branch_id=None)
		unconf = branch_dashboard_api.get_branch_dashboard_overview()
		self.assertEqual(unconf["status"], "OK")
		self.assertFalse(unconf["connection_status"]["configured"])
		self.assertEqual(unconf["devices"], [])
		self.assertEqual(branch_dashboard_api.get_branch_outbox_records()["total"], 0)
		self.assertEqual(branch_dashboard_api.get_branch_punch_stream()["total"], 0)
		self.assertEqual(branch_dashboard_api.get_branch_run_history()["total"], 0)

		with self.assertRaises(frappe.ValidationError):
			branch_dashboard_api.get_branch_outbox_records(status="INVALID")
		with self.assertRaises(frappe.ValidationError):
			branch_dashboard_api.get_branch_punch_stream(limit=250)
		with self.assertRaises(frappe.ValidationError):
			branch_dashboard_api.get_branch_run_history(from_date="2026-12-25", to_date="2026-12-20")

	# ------------------------------------------------------------------
	# 4. Secrets & Credentials Never Returned
	# ------------------------------------------------------------------
	def test_secrets_and_credentials_never_returned_by_any_dashboard_endpoint(self):
		dev_a = self._create_device(
			"SEC",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			last_error=f"Auth error api_secret={self.secret_a} api_key={self.key_a}",
		)
		self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_a,
			device_serial=dev_a.serial_number,
			pin="501",
			punch_time=datetime(2026, 12, 24, 9, 0, 0),
			status=constants.INBOX_STATUS_FAILED,
			last_error=f"Header X-Attendance-Signature: sig_{self.secret_a} api_secret={self.secret_a}",
		)
		pl = self._insert_punch_log(
			device=dev_a,
			pin="502",
			punch_time=datetime(2026, 12, 24, 9, 5, 0),
			status=constants.PUNCH_STATUS_ERROR,
			error_message=f"password={self.secret_a}",
		)
		self._insert_outbox(
			punch_doc=pl,
			status=constants.OUTBOX_STATUS_FAILED,
			last_error=f"token={self.secret_a}",
		)
		self._insert_run_log(
			server_role=constants.SERVER_ROLE_CLOUD,
			run_type="Cloud Inbox Process",
			branch_id=self.branch_a_id,
			status="Failed",
			message=f"Failed api_secret={self.secret_a}",
		)
		self._insert_run_log(
			server_role=constants.SERVER_ROLE_BRANCH,
			run_type="Outbox Batch Push",
			branch_id=self.branch_a_id,
			status="Failed",
			message=f"Failed api_key={self.key_a} api_secret={self.secret_a}",
		)
		frappe.db.commit()

		# Check Cloud HQ endpoints
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		cloud_payloads = [
			cloud_dashboard_api.get_cloud_dashboard_overview(branch_id=self.branch_a_id),
			cloud_dashboard_api.get_cloud_inbox_records(branch_id=self.branch_a_id),
			cloud_dashboard_api.get_cloud_exceptions(branch_id=self.branch_a_id),
			cloud_dashboard_api.get_cloud_shift_watermarks(branch_id=self.branch_a_id),
			cloud_dashboard_api.get_cloud_run_history(branch_id=self.branch_a_id),
		]
		cloud_dump = json.dumps(cloud_payloads)
		for secret in (self.secret_a, self.secret_b, self.key_a, self.key_b, "987654"):
			self.assertNotIn(secret, cloud_dump)

		# Check Local Branch endpoints (even with credentials embedded in cloud_url!)
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
			cloud_url=f"https://user:{self.secret_a}@cloud.example.local:8443/path?token={self.key_a}",
			api_key=self.key_a,
			api_secret=self.secret_a,
		)
		branch_payloads = [
			branch_dashboard_api.get_branch_dashboard_overview(),
			branch_dashboard_api.get_branch_outbox_records(),
			branch_dashboard_api.get_branch_punch_stream(),
			branch_dashboard_api.get_branch_run_history(),
		]
		branch_dump = json.dumps(branch_payloads)
		for secret in (self.secret_a, self.secret_b, self.key_a, self.key_b, "987654"):
			self.assertNotIn(secret, branch_dump)
		self.assertEqual(
			branch_payloads[0]["connection_status"]["cloud_url"],
			"https://cloud.example.local:8443/path",
		)

	# ------------------------------------------------------------------
	# 5. Cloud HQ Fleet Health, Filtering & Inbox Aggregation
	# ------------------------------------------------------------------
	def test_cloud_fleet_health_branch_device_filtering_and_inbox_aggregation(self):
		ref_now = datetime(2026, 12, 24, 18, 0, 0)
		dev_online = self._create_device(
			"CL_ON",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			enabled=1,
			connection_status="Online",
			last_heartbeat_at=datetime(2026, 12, 24, 17, 50, 0),
			last_sync_watermark=datetime(2026, 12, 24, 17, 45, 0),
		)
		dev_stale = self._create_device(
			"CL_ST",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			enabled=1,
			connection_status="Online",
			last_heartbeat_at=datetime(2026, 12, 24, 14, 0, 0),  # > 30m stale
		)
		dev_disabled = self._create_device(
			"CL_DIS",
			branch_name=self.branch_b_name,
			branch_id=self.branch_b_id,
			enabled=0,
			connection_status="Offline",
		)

		ib_rec = self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_online,
			device_serial=dev_online.serial_number,
			pin="5101",
			punch_time=datetime(2026, 12, 24, 8, 0, 0),
			status=constants.INBOX_STATUS_RECEIVED,
		)
		self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_online,
			device_serial=dev_online.serial_number,
			pin="5102",
			punch_time=datetime(2026, 12, 24, 8, 5, 0),
			status=constants.INBOX_STATUS_RETRY,
		)
		self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_online,
			device_serial=dev_online.serial_number,
			pin="5103",
			punch_time=datetime(2026, 12, 24, 8, 10, 0),
			status=constants.INBOX_STATUS_PROCESSED,
			punch_outcome="DEBOUNCE_SUPPRESSED",
			processed_at=datetime(2026, 12, 24, 8, 12, 0),
		)
		self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_stale,
			device_serial=dev_stale.serial_number,
			pin="5104",
			punch_time=datetime(2026, 12, 24, 8, 15, 0),
			status=constants.INBOX_STATUS_FAILED,
			last_error="Transient DB lock",
		)
		self._insert_inbox(
			branch_id=self.branch_b_id,
			device=dev_disabled,
			device_serial=dev_disabled.serial_number,
			pin="5105",
			punch_time=datetime(2026, 12, 23, 8, 20, 0),
			status=constants.INBOX_STATUS_DEAD_LETTER,
			last_error="Max retries exhausted",
		)
		frappe.db.commit()

		ov = cloud_dashboard_api.get_cloud_dashboard_overview(
			branch_id=self.branch_a_id, reference_now=constants.format_punch_time(ref_now)
		)
		fh = ov["fleet_health"]
		self.assertEqual(fh["total_registered_branches"], 1)
		self.assertEqual(fh["active_branches"], 1)
		self.assertEqual(fh["total_devices"], 2)
		self.assertEqual(fh["enabled_devices"], 2)
		self.assertEqual(fh["devices_recent_comm"], 1)
		self.assertEqual(fh["devices_stale_comm"], 1)
		self.assertEqual(fh["branches_with_pending_sync"], 1)
		self.assertEqual(fh["branches_with_delivery_failures"], 1)
		self.assertEqual(fh["last_successful_sync_at"], "2026-12-24 08:12:00")

		ib_sum = ov["inbox_summary"]
		self.assertEqual(ib_sum["Received"], 1)
		self.assertEqual(ib_sum["Retry"], 1)
		self.assertEqual(ib_sum["Pending"], 2)
		self.assertEqual(ib_sum["Processed"], 1)
		self.assertEqual(ib_sum["Duplicate"], 1)
		self.assertEqual(ib_sum["Failed"], 1)

		# Test Inbox filtering & bounded pagination
		pending_list = cloud_dashboard_api.get_cloud_inbox_records(
			branch_id=self.branch_a_id, status="Pending", limit=1, offset=0
		)
		self.assertEqual(pending_list["total"], 2)
		self.assertEqual(pending_list["returned_count"], 1)
		self.assertTrue(pending_list["has_more"])

		dup_list = cloud_dashboard_api.get_cloud_inbox_records(branch_id=self.branch_a_id, status="Duplicate")
		self.assertEqual(dup_list["total"], 1)
		self.assertEqual(dup_list["records"][0]["punch_outcome"], "DEBOUNCE_SUPPRESSED")

		uid_list = cloud_dashboard_api.get_cloud_inbox_records(branch_id=self.branch_a_id, punch_uid=ib_rec.event_id)
		self.assertEqual(uid_list["total"], 1)
		self.assertEqual(uid_list["records"][0]["event_id"], ib_rec.event_id)

	# ------------------------------------------------------------------
	# 6. Cloud Exceptions, Triage, Event Inspection & Phase 4 Diagnostics Integration
	# ------------------------------------------------------------------
	def test_cloud_exceptions_triage_event_inspection_and_phase4_integration(self):
		shift = self._create_shift("EX5", last_sync_of_checkin=datetime(2026, 12, 24, 18, 0, 0))
		dev = self._create_device(
			"EX5D",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			last_sync_watermark=datetime(2026, 12, 24, 18, 0, 0),
			linked_shifts=[shift.name],
		)
		emp_inactive = self._create_employee(pin=f"521{self._run_tag[:3]}", suffix="INACT", status="Left")
		emp_non_bio = self._create_employee(pin="", suffix="NOBIO", default_shift=shift.name)
		emp_manual = self._create_employee(pin="", suffix="MAN5", default_shift=None)

		pl_unmap = self._insert_punch_log(
			device=dev, pin="999999", punch_time=datetime(2026, 12, 24, 8, 5, 0), status=constants.PUNCH_STATUS_UNMAPPED
		)
		pl_inact = self._insert_punch_log(
			device=dev,
			pin=emp_inactive.attendance_device_id,
			punch_time=datetime(2026, 12, 24, 8, 10, 0),
			status=constants.PUNCH_STATUS_INACTIVE,
			employee=emp_inactive.name,
		)
		pl_dup = self._insert_punch_log(
			device=dev,
			pin="5210",
			punch_time=datetime(2026, 12, 24, 8, 15, 0),
			status=constants.PUNCH_STATUS_DUPLICATE,
		)
		ib_unreg = self._insert_inbox(
			branch_id=self.branch_a_id,
			device=None,
			device_serial=f"UNREG_P5_{self._run_tag}",
			pin="5211",
			punch_time=datetime(2026, 12, 24, 8, 20, 0),
			status=constants.INBOX_STATUS_FAILED,
			last_error="Unregistered device retry failure",
		)
		ck_manual = frappe.get_doc(
			{"doctype": "Employee Checkin", "employee": emp_manual.name, "time": datetime(2026, 12, 24, 9, 0, 0)}
		)
		ck_manual.insert(ignore_permissions=True)
		frappe.db.commit()

		ex_res = cloud_dashboard_api.get_cloud_exceptions(
			branch_id=self.branch_a_id,
			lookback_days=7,
			limit=50,
			reference_now="2026-12-24 20:00:00",
		)
		by_cat = {e["category"] for e in ex_res["exceptions"]}
		self.assertIn("UNMAPPED_BIOMETRIC_EMPLOYEE", by_cat)
		self.assertIn("INACTIVE_BIOMETRIC_EMPLOYEE", by_cat)
		self.assertIn("DUPLICATE_PUNCH_SUPPRESSED", by_cat)
		self.assertIn("UNRESOLVED_INBOX_FAILED_OR_DEAD_LETTER", by_cat)
		self.assertIn("SHIFT_CONTAINS_NON_BIOMETRIC_EMPLOYEES", by_cat)

		# Event inspection works on Inbox & Punch Log, and refuses manual/non-biometric Employee Checkin
		det_ib = cloud_dashboard_api.inspect_cloud_event_detail("Attendance Sync Inbox", ib_unreg.name)
		self.assertEqual(det_ib["detail"]["event_id"], ib_unreg.event_id)
		det_pl = cloud_dashboard_api.inspect_cloud_event_detail("Biometric Punch Log", pl_unmap.name)
		self.assertEqual(det_pl["detail"]["punch_uid"], pl_unmap.punch_uid)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.inspect_cloud_event_detail("Employee Checkin", ck_manual.name)
		_ = (pl_inact, pl_dup, emp_non_bio)

	# ------------------------------------------------------------------
	# 7. Cloud Watermarks, Run History & ZERO Direct HRMS Auto Attendance Execution
	# ------------------------------------------------------------------
	def test_cloud_watermarks_run_history_and_no_direct_hrms_auto_attendance(self):
		from hrms.hr.doctype.shift_type.shift_type import ShiftType

		shift = self._create_shift("WM5", last_sync_of_checkin=datetime(2026, 12, 21, 18, 0, 0))
		dev = self._create_device(
			"WM5D",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			last_heartbeat_at=datetime(2026, 12, 24, 17, 50, 0),
			last_sync_watermark=datetime(2026, 12, 23, 18, 0, 0),
			linked_shifts=[shift.name],
		)
		self._insert_run_log(
			server_role=constants.SERVER_ROLE_CLOUD,
			run_type="Cloud Inbox Process",
			branch_id=self.branch_a_id,
			device=dev.name,
			started_at=datetime(2026, 12, 24, 11, 0, 0),
			duration_ms=2500,
			records_fetched=5,
			records_synced=5,
		)
		frappe.db.commit()

		with (
			patch.object(
				ShiftType,
				"process_auto_attendance",
				side_effect=AssertionError("Cloud Dashboard MUST NEVER invoke ShiftType.process_auto_attendance"),
			),
			patch.object(
				attendance_completion,
				"run_cloud_auto_attendance",
				side_effect=AssertionError("Cloud Dashboard MUST NEVER invoke run_cloud_auto_attendance"),
			),
		):
			wm = cloud_dashboard_api.get_cloud_shift_watermarks(branch_id=self.branch_a_id, shift_type=shift.name)
			self.assertEqual(wm["shift_count"], 1)
			self.assertEqual(wm["shifts"][0]["w_cloud"], "2026-12-23 18:00:00")
			self.assertIn("HRMS Auto Attendance", wm["hrms_boundary_notice"])

			adv = cloud_dashboard_api.advance_cloud_shift_watermarks(shift_type=shift.name)
			self.assertEqual(adv["advanced"], 1)
			self.assertEqual(
				constants.format_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
				"2026-12-23 18:00:00",
			)

			tick = cloud_dashboard_api.trigger_cloud_inbox_processing()
			self.assertIn(tick["status"], ("OK", "Skipped"))

		runs = cloud_dashboard_api.get_cloud_run_history(branch_id=self.branch_a_id, run_type="Cloud Inbox Process")
		self.assertGreaterEqual(runs["total"], 1)
		self.assertEqual(runs["records"][0]["ended_at"], "2026-12-24 11:00:02")

	# ------------------------------------------------------------------
	# 8. Cloud Branch Isolation & Safe Recovery Actions
	# ------------------------------------------------------------------
	def test_cloud_branch_isolation_and_safe_recovery_action_authorization(self):
		shift = self._create_shift("ISO5")
		dev_a = self._create_device("ISOA", branch_name=self.branch_a_name, branch_id=self.branch_a_id, linked_shifts=[shift.name])
		dev_b = self._create_device("ISOB", branch_name=self.branch_b_name, branch_id=self.branch_b_id)

		emp_a = self._create_employee(pin=f"531{self._run_tag[:3]}", suffix="ISOA", default_shift=None)

		ib_a = self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev_a,
			device_serial=dev_a.serial_number,
			pin=emp_a.attendance_device_id,
			punch_time=datetime(2026, 12, 24, 8, 5, 0),
			status=constants.INBOX_STATUS_FAILED,
			last_error="Recoverable error",
		)
		ib_b = self._insert_inbox(
			branch_id=self.branch_b_id,
			device=dev_b,
			device_serial=dev_b.serial_number,
			pin="5320",
			punch_time=datetime(2026, 12, 24, 8, 10, 0),
			status=constants.INBOX_STATUS_FAILED,
			last_error="Other branch error",
		)
		pl_b = self._insert_punch_log(
			device=dev_b, pin="5321", punch_time=datetime(2026, 12, 24, 8, 15, 0), status=constants.PUNCH_STATUS_UNMAPPED
		)

		hr_branch_a = self._create_user("HR_A", ["HR Manager"], branch_id=self.branch_a_id)
		sys_branch_a = self._create_user("SM_A", ["System Manager"], branch_id=self.branch_a_id)
		frappe.db.commit()

		# Branch-A-scoped HR Manager CANNOT query or mutate Branch B via parameter tampering!
		frappe.set_user(hr_branch_a)
		ov_a = cloud_dashboard_api.get_cloud_dashboard_overview()
		self.assertTrue(ov_a["user_scope"]["branch_scoped"])
		self.assertEqual([b["branch_id"] for b in ov_a["branches"]], [self.branch_a_id])

		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.get_cloud_dashboard_overview(branch_id=self.branch_b_id)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.get_cloud_inbox_records(branch_id=self.branch_b_id)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.get_cloud_inbox_records(device=dev_b.name)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.inspect_cloud_event_detail("Attendance Sync Inbox", ib_b.name)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.reprocess_cloud_punch_logs(punch_uids=[pl_b.name])

		# Branch-A-scoped System Manager can retry ib_a, NOT ib_b, and CANNOT run site-wide watermark advance
		frappe.set_user(sys_branch_a)
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.retry_cloud_inbox_entries(event_ids=[ib_b.event_id])
		with self.assertRaises(frappe.PermissionError):
			cloud_dashboard_api.advance_cloud_shift_watermarks()

		ret_a = cloud_dashboard_api.retry_cloud_inbox_entries(event_ids=[ib_a.event_id], note="Safe branch A retry")
		self.assertEqual(ret_a["recovered_count"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", ib_a.name, "status"), constants.INBOX_STATUS_RECEIVED)

		# Process ib_a -> creates unassigned Employee Checkin -> assign default_shift -> HR Manager refreshes via dashboard API!
		frappe.set_user("Administrator")
		self.assertEqual(inbox.process_inbox_batch(reference_now=datetime(2026, 12, 24, 18, 0, 0))["processed"], 1)
		ck_a = frappe.db.get_value("Employee Checkin", {"employee": emp_a.name}, "name")
		self.assertTrue(bool(ck_a))
		frappe.db.set_value("Employee", emp_a.name, "default_shift", shift.name)
		frappe.db.commit()

		frappe.set_user(hr_branch_a)
		ref_res = cloud_dashboard_api.refresh_cloud_unassigned_checkin_shifts(checkin_names=[ck_a])
		self.assertEqual(ref_res["refreshed"], 1)
		self.assertEqual(frappe.db.get_value("Employee Checkin", ck_a, "shift"), shift.name)

	# ------------------------------------------------------------------
	# 9. Local Branch Overview, Devices, Outbox, Punch Stream & Run History
	# ------------------------------------------------------------------
	def test_branch_overview_connectivity_devices_outbox_punches_and_run_history(self):
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
			delivery_mode=constants.DELIVERY_MODE_OUTBOX,
			fallback_to_outbox_on_direct_failure=1,
		)
		ref_now = datetime(2026, 12, 24, 18, 0, 0)
		dev_a = self._create_device(
			"BR5A",
			branch_name=self.branch_a_name,
			branch_id=self.branch_a_id,
			enabled=1,
			connection_status="Online",
			last_heartbeat_at=datetime(2026, 12, 24, 17, 50, 0),
			last_device_time=datetime(2026, 12, 24, 17, 55, 0),  # +300s drift > 120s threshold -> skew warning!
			last_successful_pull_at=datetime(2026, 12, 24, 17, 48, 0),
			device_log_count=68000,
			device_log_capacity=80000,  # 85% >= 80% threshold -> capacity warning!
		)

		pl_pend = self._insert_punch_log(
			device=dev_a, pin="601", punch_time=datetime(2026, 12, 24, 8, 0, 0), status=constants.PUNCH_STATUS_QUEUED
		)
		pl_send = self._insert_punch_log(
			device=dev_a, pin="602", punch_time=datetime(2026, 12, 24, 8, 5, 0), status=constants.PUNCH_STATUS_QUEUED
		)
		pl_sync = self._insert_punch_log(
			device=dev_a,
			pin="603",
			punch_time=datetime(2026, 12, 24, 8, 10, 0),
			status=constants.PUNCH_STATUS_SYNCED,
			source_channel="USB Import",
		)
		pl_fail = self._insert_punch_log(
			device=dev_a, pin="604", punch_time=datetime(2026, 12, 24, 8, 15, 0), status=constants.PUNCH_STATUS_ERROR
		)

		self._insert_outbox(punch_doc=pl_pend, status=constants.OUTBOX_STATUS_PENDING)
		self._insert_outbox(punch_doc=pl_send, status=constants.OUTBOX_STATUS_SENDING)
		self._insert_outbox(
			punch_doc=pl_sync,
			status=constants.OUTBOX_STATUS_SYNCED,
			synced_at=datetime(2026, 12, 24, 17, 52, 0),
		)
		self._insert_outbox(
			punch_doc=pl_fail, status=constants.OUTBOX_STATUS_FAILED, retry_count=3, last_error="HTTP 503"
		)

		self._insert_run_log(
			server_role=constants.SERVER_ROLE_BRANCH,
			run_type="K40 LAN Pull",
			branch_id=self.branch_a_id,
			device=dev_a.name,
			started_at=datetime(2026, 12, 24, 17, 48, 0),
			duration_ms=4000,
			records_fetched=4,
			records_synced=4,
		)
		self._insert_run_log(
			server_role=constants.SERVER_ROLE_BRANCH,
			run_type="Outbox Batch Push",
			branch_id=self.branch_a_id,
			started_at=datetime(2026, 12, 24, 17, 52, 0),
			duration_ms=1500,
			records_fetched=2,
			records_synced=1,
			records_failed=1,
			status="Partial",
		)
		self._insert_run_log(
			server_role=constants.SERVER_ROLE_BRANCH,
			run_type="USB Import",
			branch_id=self.branch_a_id,
			device=dev_a.name,
			started_at=datetime(2026, 12, 24, 16, 0, 0),
			records_fetched=1,
			records_synced=1,
		)
		frappe.db.commit()

		ov = branch_dashboard_api.get_branch_dashboard_overview(reference_now=constants.format_punch_time(ref_now))
		cs = ov["connection_status"]
		self.assertEqual(cs["branch_id"], self.branch_a_id)
		self.assertEqual(cs["cloud_connectivity"], "Healthy (Recent Sync)")
		self.assertEqual(cs["pending_outbox_count"], 2)  # Pending + Processing(Sending)
		self.assertEqual(cs["failed_delivery_count"], 1)

		ob_sum = ov["outbox_summary"]
		self.assertEqual(ob_sum["Pending"], 1)
		self.assertEqual(ob_sum["Processing"], 1)
		self.assertEqual(ob_sum["Delivered"], 1)
		self.assertEqual(ob_sum["Failed"], 1)

		dev_info = ov["devices"][0]
		self.assertEqual(dev_info["capacity_percent"], 85.0)
		self.assertTrue(dev_info["capacity_warning"])
		self.assertEqual(dev_info["clock_drift_seconds"], 300)
		self.assertTrue(dev_info["clock_skew_warning"])
		self.assertEqual(dev_info["staged_punch_count"], 4)

		# Verify real production record-count flash_capacity_warn_threshold=64000 still alerts at 80% on 50k K70
		frappe.db.set_single_value("Attendance Sync Config", "flash_capacity_warn_threshold", 64000)
		frappe.db.set_value("Biometric Device", dev_a.name, {"device_log_capacity": 50000, "device_log_count": 40000})
		frappe.db.commit()
		ov_50k_warn = branch_dashboard_api.get_branch_dashboard_overview(reference_now=constants.format_punch_time(ref_now))
		self.assertEqual(ov_50k_warn["devices"][0]["capacity_percent"], 80.0)
		self.assertTrue(ov_50k_warn["devices"][0]["capacity_warning"])

		frappe.db.set_value("Biometric Device", dev_a.name, {"device_log_count": 35000})
		frappe.db.commit()
		ov_50k_ok = branch_dashboard_api.get_branch_dashboard_overview(reference_now=constants.format_punch_time(ref_now))
		self.assertEqual(ov_50k_ok["devices"][0]["capacity_percent"], 70.0)
		self.assertFalse(ov_50k_ok["devices"][0]["capacity_warning"])

		# Restore test fixture counts
		frappe.db.set_single_value("Attendance Sync Config", "flash_capacity_warn_threshold", 80)
		frappe.db.set_value("Biometric Device", dev_a.name, {"device_log_capacity": 80000, "device_log_count": 68000})
		frappe.db.commit()

		# Outbox alias filtering (Processing -> Sending, Delivered -> Synced)
		ob_proc = branch_dashboard_api.get_branch_outbox_records(status="Processing")
		self.assertEqual(ob_proc["total"], 1)
		self.assertEqual(ob_proc["records"][0]["display_status"], "Processing")
		ob_deliv = branch_dashboard_api.get_branch_outbox_records(status="Delivered")
		self.assertEqual(ob_deliv["total"], 1)
		self.assertEqual(ob_deliv["records"][0]["display_status"], "Delivered")

		# Punch stream filtering (source_channel & punch_uid)
		usb_punches = branch_dashboard_api.get_branch_punch_stream(source_channel="USB Import")
		self.assertEqual(usb_punches["total"], 1)
		self.assertEqual(usb_punches["records"][0]["punch_uid"], pl_sync.punch_uid)

		# Branch run history includes pull, delivery & USB runs
		runs_all = branch_dashboard_api.get_branch_run_history()
		self.assertEqual(runs_all["total"], 3)
		self.assertEqual({r["run_type"] for r in runs_all["records"]}, {"K40 LAN Pull", "Outbox Batch Push", "USB Import"})

	# ------------------------------------------------------------------
	# 10. Local Branch Strict Cross-Branch Isolation & Safe Action Delegation
	# ------------------------------------------------------------------
	def test_branch_strict_isolation_and_safe_device_outbox_actions(self):
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
		)
		dev_a = self._create_device("BR_IS_A", branch_name=self.branch_a_name, branch_id=self.branch_a_id)
		dev_b = self._create_device("BR_IS_B", branch_name=self.branch_b_name, branch_id=self.branch_b_id)

		pl_a = self._insert_punch_log(
			device=dev_a, pin="701", punch_time=datetime(2026, 12, 24, 9, 0, 0), status=constants.PUNCH_STATUS_ERROR
		)
		ob_a = self._insert_outbox(punch_doc=pl_a, status=constants.OUTBOX_STATUS_FAILED, last_error="Timeout")

		pl_b = self._insert_punch_log(
			device=dev_b, pin="702", punch_time=datetime(2026, 12, 24, 9, 5, 0), status=constants.PUNCH_STATUS_ERROR
		)
		ob_b = self._insert_outbox(punch_doc=pl_b, status=constants.OUTBOX_STATUS_FAILED, last_error="Other branch")

		bm_other = self._create_user("BM_OTH", ["Branch Manager"], branch_id=self.branch_b_id)
		bm_same = self._create_user("BM_OK", ["Branch Manager"], branch_id=self.branch_a_id)
		frappe.db.commit()

		# Branch B data NEVER leaks into Branch A views
		ov = branch_dashboard_api.get_branch_dashboard_overview()
		self.assertEqual([d["name"] for d in ov["devices"]], [dev_a.name])
		self.assertEqual([r["event_id"] for r in branch_dashboard_api.get_branch_outbox_records()["records"]], [ob_a.event_id])
		self.assertEqual([r["punch_uid"] for r in branch_dashboard_api.get_branch_punch_stream()["records"]], [pl_a.punch_uid])

		# Supplying another branch_id, device, or event_id MUST raise PermissionError
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.get_branch_dashboard_overview(branch_id=self.branch_b_id)
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.get_branch_outbox_records(device=dev_b.name)
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.pull_branch_device_now(dev_b.name)
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.refresh_branch_device_status(dev_b.name)
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.retry_branch_outbox_entries(event_ids=[ob_b.event_id])

		# Branch Manager assigned to Branch B cannot access Branch A monitor; Branch A manager can read!
		frappe.set_user(bm_other)
		with self.assertRaises(frappe.PermissionError):
			branch_dashboard_api.get_branch_dashboard_overview()

		frappe.set_user(bm_same)
		self.assertEqual(branch_dashboard_api.get_branch_dashboard_overview()["status"], "OK")

		# System Manager safe action delegation (mocked LAN/HTTP transport — zero physical hardware or network!)
		frappe.set_user("Administrator")
		ret = branch_dashboard_api.retry_branch_outbox_entries(event_ids=[ob_a.event_id], note="Safe branch retry")
		self.assertEqual(ret["recovered_count"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", ob_a.name, "status"), constants.OUTBOX_STATUS_PENDING)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", ob_b.name, "status"), constants.OUTBOX_STATUS_FAILED)

		with patch.object(zk_pull, "pull_device_punches_now", return_value={"status": "Success", "fetched": 3}) as mock_pull:
			res_pull = branch_dashboard_api.pull_branch_device_now(dev_a.name)
			mock_pull.assert_called_once_with(dev_a.name)
			self.assertEqual(res_pull["fetched"], 3)

		with patch.object(zk_pull, "test_device_connection", return_value={"ok": True, "outcome_code": "CONNECTION_OK"}) as mock_ref:
			res_ref = branch_dashboard_api.refresh_branch_device_status(dev_a.name)
			mock_ref.assert_called_once_with(dev_a.name)
			self.assertTrue(res_ref["ok"])

		with patch.object(transport, "test_cloud_connection", return_value={"ok": True, "http_status": 200}) as mock_ping:
			res_ping = branch_dashboard_api.test_branch_cloud_connectivity()
			mock_ping.assert_called_once_with()
			self.assertTrue(res_ping["ok"])

		with patch.object(sync_scheduler, "trigger_branch_sync_now", return_value={"status": "OK"}) as mock_sync:
			res_sync = branch_dashboard_api.trigger_branch_delivery_now()
			mock_sync.assert_called_once_with()
			self.assertEqual(res_sync["status"], "OK")

	# ------------------------------------------------------------------
	# 11. Desk Page JSON Metadata & Asset Conventions
	# ------------------------------------------------------------------
	def test_desk_page_json_metadata_and_asset_conventions(self):
		page_root = frappe.get_app_path("jahan_kodak", "jahan_kodak", "page")
		specs = [
			(
				"cloud_attendance_sync_monitor",
				"cloud-attendance-sync-monitor",
				"Cloud Attendance Sync Monitor",
				{"System Manager", "HR Manager"},
			),
			(
				"branch_attendance_sync_monitor",
				"branch-attendance-sync-monitor",
				"Branch Attendance Sync Monitor",
				{"System Manager", "HR Manager", "Branch Manager"},
			),
		]
		for folder, expected_name, expected_title, expected_roles in specs:
			folder_path = os.path.join(page_root, folder)
			for ext in (".json", ".js", ".css"):
				fpath = os.path.join(folder_path, f"{folder}{ext}")
				self.assertTrue(os.path.isfile(fpath), f"Expected page asset {fpath}")
			self.assertTrue(os.path.isfile(os.path.join(folder_path, "__init__.py")))

			with open(os.path.join(folder_path, f"{folder}.json")) as fh:
				meta = json.load(fh)
			self.assertEqual(meta["doctype"], "Page")
			self.assertEqual(meta["module"], "Jahan Kodak")
			self.assertEqual(meta["standard"], "Yes")
			self.assertEqual(meta["name"], expected_name)
			self.assertEqual(meta["page_name"], expected_name)
			self.assertEqual(meta["title"], expected_title)
			self.assertEqual({r["role"] for r in meta["roles"]}, expected_roles)

			# Static safety checks on JS sources: never reference HRMS Auto Attendance or destructive device commands
			with open(os.path.join(folder_path, f"{folder}.js")) as fh:
				js_src = fh.read()
			self.assertNotIn("process_auto_attendance", js_src)
			self.assertNotIn("run_cloud_auto_attendance", js_src)
			self.assertNotIn("disable_device", js_src)
			self.assertNotIn("clear_attendance", js_src)

	# ------------------------------------------------------------------
	# 12. Real Desk Page JavaScript Verification in Node.js VM
	# ------------------------------------------------------------------
	def test_desk_pages_js_lifecycle_filters_pagination_rbac_confirmations_and_zero_console_errors(self):
		node_bin = shutil.which("node")
		self.assertIsNotNone(node_bin, "Node.js binary is required to verify Desk Page JavaScript")

		cloud_js = frappe.get_app_path(
			"jahan_kodak", "jahan_kodak", "page", "cloud_attendance_sync_monitor", "cloud_attendance_sync_monitor.js"
		)
		branch_js = frappe.get_app_path(
			"jahan_kodak", "jahan_kodak", "page", "branch_attendance_sync_monitor", "branch_attendance_sync_monitor.js"
		)

		harness = r"""
const fs = require("fs");
const vm = require("vm");

function runPageTests(cloudPath, branchPath) {
	const consoleErrors = [];
	const calls = [];
	const confirms = [];
	let autoConfirm = false;

	// Lightweight jQuery-compatible DOM tree sufficient for Frappe Page controllers
	function makeEl(initialHtml = "") {
		const el = {
			_html: initialHtml,
			_val: "",
			_attrs: {},
			_classes: new Set(),
			_handlers: [],
			_children: {},
			empty() { this._html = ""; this._children = {}; return this; },
			append(child) { this._html += typeof child === "string" ? child : (child._html || ""); return this; },
			html(v) { if (v === undefined) return this._html; this._html = String(v); return this; },
			val(v) { if (v === undefined) return this._val; this._val = String(v); return this; },
			attr(k, v) { if (v === undefined) return this._attrs[k]; this._attrs[k] = String(v); return this; },
			addClass(c) { this._classes.add(c); return this; },
			removeClass(c) { this._classes.delete(c); return this; },
			find(sel) {
				if (!this._children[sel]) this._children[sel] = makeEl("");
				return this._children[sel];
			},
			each(fn) { return this; },
			on(ev, sel, fn) { this._handlers.push({ ev, sel, fn }); return this; },
		};
		return el;
	}

	const $ = (input) => {
		if (typeof input === "string") return makeEl(input);
		return input || makeEl("");
	};

	const alerts = [];
	const msgprints = [];
	const frappe = {
		pages: {
			"cloud-attendance-sync-monitor": {},
			"branch-attendance-sync-monitor": {},
		},
		ui: {
			make_app_page({ parent, title }) {
				return {
					parent,
					title,
					main: makeEl(""),
					primary_actions: [],
					set_primary_action(label, fn) { this.primary_actions.push({ label, fn }); },
				};
			},
		},
		utils: {
			escape_html(str) {
				return String(str)
					.replace(/&/g, "&amp;")
					.replace(/</g, "&lt;")
					.replace(/>/g, "&gt;")
					.replace(/"/g, "&quot;")
					.replace(/'/g, "&#39;");
			},
		},
		router: { slug(s) { return String(s).toLowerCase().replace(/\s+/g, "-"); } },
		confirm(msg, yesCb) {
			confirms.push({ msg, accepted: autoConfirm });
			if (autoConfirm && typeof yesCb === "function") yesCb();
		},
		show_alert(opts) { alerts.push(opts); },
		msgprint(opts) { msgprints.push(opts); },
		call(opts) { calls.push(opts); },
	};

	const __ = (s, args) => {
		let out = String(s);
		if (Array.isArray(args)) {
			args.forEach((a, i) => { out = out.replace(`{${i}}`, String(a)); });
		}
		return out;
	};

	const sandbox = {
		frappe,
		$,
		__,
		console: {
			log() {},
			warn() {},
			error(...a) { consoleErrors.push(a.join(" ")); },
		},
	};
	vm.createContext(sandbox);
	vm.runInContext(fs.readFileSync(cloudPath, "utf8"), sandbox, { filename: cloudPath });
	vm.runInContext(fs.readFileSync(branchPath, "utf8"), sandbox, { filename: branchPath });

	// --- Test Cloud HQ Page ---
	const cloudWrap = {};
	frappe.pages["cloud-attendance-sync-monitor"].on_page_load(cloudWrap);
	const cm = cloudWrap.cloud_attendance_monitor;
	const cloudInitMethod = calls.shift();
	const cloudLoadingHtml = cm.$panel.html();

	// Error state
	cloudInitMethod.error({ message: "Cloud Role Required" });
	const cloudErrorHtml = cm.$panel.html();

	// Reload -> Success state (HR Manager: limited capabilities, XSS payload in error)
	cm.refresh_all();
	const cloudOkCall = calls.shift();
	cloudOkCall.callback({
		message: {
			status: "OK",
			sync_enabled: true,
			timezone: "Asia/Kabul",
			reference_now: "2026-12-24 18:00:00",
			user_scope: { user: "hr@example.com", branch_scoped: false, allowed_branch_ids: null },
			capabilities: {
				can_view: true,
				can_retry_inbox: false,
				can_trigger_inbox_tick: false,
				can_reprocess_punches: true,
				can_refresh_checkin_shifts: true,
				can_requeue_skipped_checkins: true,
				can_advance_shift_watermarks: false,
				can_run_hrms_auto_attendance: false,
			},
			worker_health: {
				overall_status: "Active",
				tone: "green",
				status_label: "Workers Active (2 std / 2 total)",
				summary: "2 RQ worker(s) online (0 busy, 2 idle) · Scheduler active · Queues: default, long, short",
				redis_queue_ok: true,
				workers_online: 2,
				standard_queue_workers: 2,
				workers_busy: 0,
				workers_idle: 2,
				standard_queues_covered: ["default", "long", "short"],
				scheduler_enabled: true,
				scheduler_active: true,
				last_inbox_process_run_at: "2026-12-24 17:59:00",
				last_watermark_advance_run_at: "2026-12-24 17:59:00",
			},
			fleet_health: { total_registered_branches: 2, active_branches: 1, inactive_branches: 1, total_devices: 1, enabled_devices: 1, disabled_devices: 0, devices_recent_comm: 1, devices_stale_comm: 0, branches_with_pending_sync: 0, branches_with_delivery_failures: 0, last_successful_sync_at: "2026-12-24 17:55:00" },
			inbox_summary: { Received: 1, Pending: 1, Processing: 0, Processed: 10, Retry: 0, Failed: 0, "Dead Letter": 0, Duplicate: 0 },
			branches: [{ branch_id: "BR01", is_active: true, enabled_device_count: 1, device_count: 1, online_device_count: 1, stale_or_offline_device_count: 0, pending_inbox_count: 1, failed_inbox_count: 0, last_successful_sync_at: "2026-12-24 17:55:00", latest_error: "<script>alert(1)</script>" }],
			devices: [],
			filter_options: { branches: ["BR01"], devices: [] },
		},
	});
	const cloudOverviewHtml = cm.$panel.html();
	const cloudWorkerHtml = cm.$worker_strip.html();
	const cloudHrActionBar = cm.$action_bar.html();

	// Switch to Inbox tab -> Empty state -> Paginated state
	cm.switch_tab("inbox");
	const inboxCall1 = calls.shift();
	inboxCall1.callback({ message: { status: "OK", timezone: "Asia/Kabul", total: 0, returned_count: 0, records: [] } });
	const cloudInboxEmptyHtml = cm.$panel.html();

	// Pagination next step
	cm.pagination.inbox.total = 50;
	cm.step_page(1);
	const inboxPage2Call = calls.shift();

	// Unauthorized action blocked client-side (HR Manager cannot call retry-inbox-failed or advance-watermarks)
	const callsBeforeUnauth = calls.length;
	cm.handle_operation("retry-inbox-failed", "", "");
	cm.handle_operation("advance-watermarks", "", "");
	const callsAfterUnauth = calls.length;

	// Authorized action requires confirmation: reject first (0 POSTs), then accept (1 POST)
	autoConfirm = false;
	cm.handle_operation("reprocess-unmapped", "", "");
	const postAfterCancel = calls.length;
	autoConfirm = true;
	cm.handle_operation("reprocess-unmapped", "", "");
	const cloudPostCall = calls.shift();

	// --- Test Local Branch Page ---
	const branchWrap = {};
	frappe.pages["branch-attendance-sync-monitor"].on_page_load(branchWrap);
	const bm = branchWrap.branch_attendance_monitor;
	const branchInitCall = calls.shift();
	const branchLoadingHtml = bm.$panel.html();

	// Branch Manager read-only overview (all mutating capabilities false)
	branchInitCall.callback({
		message: {
			status: "OK",
			timezone: "Asia/Kabul",
			reference_now: "2026-12-24 18:00:00",
			capabilities: {
				can_view: true,
				can_pull_device: false,
				can_refresh_device_status: false,
				can_test_cloud_connectivity: false,
				can_retry_outbox: false,
				can_trigger_branch_sync: false,
			},
			worker_health: {
				overall_status: "Active",
				tone: "green",
				status_label: "Workers Active (1 std / 3 total)",
				summary: "3 RQ worker(s) online (0 busy, 3 idle) · Scheduler active · Queues: default, long, short",
				redis_queue_ok: true,
				workers_online: 3,
				standard_queue_workers: 1,
				workers_busy: 0,
				workers_idle: 3,
				standard_queues_covered: ["default", "long", "short"],
				scheduler_enabled: true,
				scheduler_active: true,
				last_poll_run_at: "2026-12-24 17:58:00",
				last_delivery_run_at: "2026-12-24 17:59:00",
			},
			connection_status: { enabled: true, configured: true, branch: "Branch A", branch_id: "BR01", cloud_url: "https://hq.example.com", cloud_connectivity: "Healthy (Recent Sync)", delivery_mode: "Outbox", fallback_to_outbox_on_direct_failure: true, pending_outbox_count: 0, failed_delivery_count: 0, latest_sync_error: "" },
			outbox_summary: { Pending: 0, Processing: 0, Retry: 0, Delivered: 5, Failed: 0, "Dead Letter": 0 },
			devices: [{ name: "DEV-1", device_name: "K70 Front", serial_number: "SN1", enabled: true, connection_status: "Online", device_log_count: 100, device_log_capacity: 80000, capacity_percent: 0.1, capacity_warning: false, clock_drift_seconds: 2, clock_skew_warning: false, staged_punch_count: 5, total_punches_ingested: 5, last_error: "" }],
			filter_options: { devices: [{ name: "DEV-1", label: "K70 Front (SN1)" }] },
		},
	});
	const branchRoActionBar = bm.$action_bar.html();
	const branchRoOverviewHtml = bm.$panel.html();
	const branchWorkerHtml = bm.$worker_strip.html();

	// System Manager confirmation gate on pull-device
	bm.capabilities.can_pull_device = true;
	autoConfirm = false;
	bm.handle_operation("pull-device", "DEV-1");
	const branchPostAfterCancel = calls.length;
	autoConfirm = true;
	bm.handle_operation("pull-device", "DEV-1");
	const branchPostCall = calls.shift();

	// Switch to Outbox tab & verify API method + empty state
	bm.switch_tab("outbox");
	const obCall = calls.shift();
	obCall.callback({ message: { status: "OK", total: 0, returned_count: 0, records: [] } });
	const branchOutboxEmptyHtml = bm.$panel.html();

	return {
		consoleErrors,
		cloudInitMethod: cloudInitMethod.method,
		cloudLoadingHtml,
		cloudErrorHtml,
		cloudOverviewHasEscapedXss: cloudOverviewHtml.includes("&lt;script&gt;alert(1)&lt;/script&gt;") && !cloudOverviewHtml.includes("<script>"),
		cloudWorkerHtml,
		cloudHrActionBar,
		cloudInboxMethod: inboxCall1.method,
		cloudInboxEmptyHtml,
		cloudInboxPage2Offset: inboxPage2Call.args.offset,
		unauthBlocked: callsBeforeUnauth === callsAfterUnauth,
		cloudCancelBlockedPost: postAfterCancel === callsAfterUnauth,
		cloudPostMethod: cloudPostCall.method,
		cloudPostType: cloudPostCall.type,
		branchInitMethod: branchInitCall.method,
		branchLoadingHtml,
		branchRoActionBar,
		branchWorkerHtml,
		branchRoHidesPullBtn: !branchRoOverviewHtml.includes("data-op=\"pull-device\""),
		branchCancelBlockedPost: branchPostAfterCancel === 0,
		branchPostMethod: branchPostCall.method,
		branchPostType: branchPostCall.type,
		branchPostDevice: branchPostCall.args.device_name,
		branchOutboxMethod: obCall.method,
		branchOutboxEmptyHtml,
		confirmCount: confirms.length,
	};
}

const out = runPageTests(process.argv[1], process.argv[2]);
process.stdout.write(JSON.stringify(out));
"""
		proc = subprocess.run(
			[node_bin, "-e", harness, cloud_js, branch_js],
			capture_output=True,
			text=True,
			timeout=20,
		)
		self.assertEqual(proc.returncode, 0, f"Node harness failed: {proc.stderr}")
		res = json.loads(proc.stdout)

		# Zero JavaScript runtime / console errors
		self.assertEqual(res["consoleErrors"], [])

		# Cloud HQ Page assertions
		self.assertEqual(
			res["cloudInitMethod"],
			"jahan_kodak.biometric.cloud_dashboard_api.get_cloud_dashboard_overview",
		)
		self.assertIn("Loading", res["cloudLoadingHtml"])
		self.assertIn("Cloud Role Required", res["cloudErrorHtml"])
		self.assertTrue(res["cloudOverviewHasEscapedXss"])
		self.assertIn("Background Workers &amp; Scheduler", res["cloudWorkerHtml"])
		self.assertIn("Workers Active (2 std / 2 total)", res["cloudWorkerHtml"])
		self.assertEqual(res["cloudHrActionBar"], "")  # HR Manager does not see System Manager tick button
		self.assertEqual(
			res["cloudInboxMethod"],
			"jahan_kodak.biometric.cloud_dashboard_api.get_cloud_inbox_records",
		)
		self.assertIn("No Attendance Sync Inbox records", res["cloudInboxEmptyHtml"])
		self.assertEqual(res["cloudInboxPage2Offset"], 25)
		self.assertTrue(res["unauthBlocked"])
		self.assertTrue(res["cloudCancelBlockedPost"])
		self.assertEqual(
			res["cloudPostMethod"],
			"jahan_kodak.biometric.cloud_dashboard_api.reprocess_cloud_punch_logs",
		)
		self.assertEqual(res["cloudPostType"], "POST")

		# Local Branch Page assertions
		self.assertEqual(
			res["branchInitMethod"],
			"jahan_kodak.biometric.branch_dashboard_api.get_branch_dashboard_overview",
		)
		self.assertIn("Loading", res["branchLoadingHtml"])
		self.assertEqual(res["branchRoActionBar"], "")  # Read-only Branch Manager sees zero mutation buttons
		self.assertIn("Background Workers &amp; Scheduler", res["branchWorkerHtml"])
		self.assertIn("Workers Active (1 std / 3 total)", res["branchWorkerHtml"])
		self.assertTrue(res["branchRoHidesPullBtn"])
		self.assertTrue(res["branchCancelBlockedPost"])
		self.assertEqual(
			res["branchPostMethod"],
			"jahan_kodak.biometric.branch_dashboard_api.pull_branch_device_now",
		)
		self.assertEqual(res["branchPostType"], "POST")
		self.assertEqual(res["branchPostDevice"], "DEV-1")
		self.assertEqual(
			res["branchOutboxMethod"],
			"jahan_kodak.biometric.branch_dashboard_api.get_branch_outbox_records",
		)
		self.assertIn("No Local Branch Outbox records", res["branchOutboxEmptyHtml"])
		self.assertGreaterEqual(res["confirmCount"], 4)

	# ------------------------------------------------------------------
	# 13. Background Worker & Scheduler Health Telemetry (Branch & Cloud)
	# ------------------------------------------------------------------
	def test_worker_and_scheduler_health_telemetry_branch_and_cloud(self):
		class _FakeWorker:
			def __init__(self, state, queues):
				self._state = state
				self._queues = queues

			def get_state(self):
				return self._state

			def queue_names(self):
				return self._queues

		# 1. Local Branch: active workers + active scheduler -> Active (green), strips bench path prefixes
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
		)
		fake_workers = [
			_FakeWorker("busy", ["home-secret-path-frappe-bench:default", "home-secret-path-frappe-bench:short"]),
			_FakeWorker("idle", ["home-secret-path-frappe-bench:jk_sync_stage2"]),
		]
		with (
			patch("frappe.utils.background_jobs.get_workers", return_value=fake_workers),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			ov_ok = branch_dashboard_api.get_branch_dashboard_overview()
		wh_ok = ov_ok["worker_health"]
		self.assertEqual(wh_ok["overall_status"], "Active")
		self.assertEqual(wh_ok["tone"], "green")
		self.assertEqual(wh_ok["workers_online"], 2)
		self.assertEqual(wh_ok["standard_queue_workers"], 1)
		self.assertEqual(wh_ok["workers_busy"], 1)
		self.assertEqual(wh_ok["workers_idle"], 1)
		self.assertEqual(wh_ok["standard_queues_covered"], ["default", "short"])
		self.assertNotIn("home-secret-path", json.dumps(wh_ok))

		# 2. Local Branch: workers running, but scheduler disabled -> Degraded (amber)
		with (
			patch("frappe.utils.background_jobs.get_workers", return_value=fake_workers),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=True),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=True),
		):
			wh_deg = branch_dashboard_api.get_branch_dashboard_overview()["worker_health"]
		self.assertEqual(wh_deg["overall_status"], "Degraded")
		self.assertEqual(wh_deg["tone"], "amber")
		self.assertEqual(wh_deg["status_label"], "Scheduler Disabled")

		# 3. Local Branch: 0 standard workers when sync enabled -> Stopped (red)
		with (
			patch("frappe.utils.background_jobs.get_workers", return_value=[]),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			wh_stop = branch_dashboard_api.get_branch_dashboard_overview()["worker_health"]
		self.assertEqual(wh_stop["overall_status"], "Stopped")
		self.assertEqual(wh_stop["tone"], "red")
		self.assertEqual(wh_stop["workers_online"], 0)

		# 4. Cloud HQ: Redis Queue error degrades safely without crashing dashboard (Stopped / red)
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with (
			patch("frappe.utils.background_jobs.get_workers", side_effect=RuntimeError("redis://secret@127.0.0.1:11000 down")),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			wh_cloud_err = cloud_dashboard_api.get_cloud_dashboard_overview()["worker_health"]
		self.assertEqual(wh_cloud_err["overall_status"], "Stopped")
		self.assertEqual(wh_cloud_err["tone"], "red")
		self.assertFalse(wh_cloud_err["redis_queue_ok"])
		self.assertNotIn("secret", json.dumps(wh_cloud_err))

	# ------------------------------------------------------------------
	# 14. Live RQ Per-Queue Fallback, Ghost Filtering, 1-Min Schedule & IN/OUT Badges
	# ------------------------------------------------------------------
	def test_live_rq_queue_fallback_ghost_filter_and_in_out_dashboard_fields(self):
		class _LiveLikeWorker:
			def __init__(self, name, state, pid=None):
				self.name = name
				self._state = state
				self.pid = pid

			def get_state(self):
				return self._state

			def queue_names(self):
				# Real RQ workers often return [] here even when registered on default/short/long
				return []

		active_w = _LiveLikeWorker("live-worker-01", "idle", pid=12345)
		ghost_w1 = _LiveLikeWorker("ghost-worker-01", "?", pid=None)
		ghost_w2 = _LiveLikeWorker("ghost-worker-02", "?", pid=None)

		def _fake_get_workers(queue=None):
			if queue is None:
				return [active_w, ghost_w1, ghost_w2]
			if queue in ("default", "short", "long"):
				return [active_w]
			return []

		# A. Branch & Cloud both recognize live worker via per-queue registry & ignore ghosts
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
		)
		with (
			patch("frappe.utils.background_jobs.get_workers", side_effect=_fake_get_workers),
			patch("frappe.utils.background_jobs.get_queue", side_effect=lambda qn: qn),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			wh_br = branch_dashboard_api.get_branch_dashboard_overview()["worker_health"]
		self.assertEqual(wh_br["overall_status"], "Active")
		self.assertEqual(wh_br["tone"], "green")
		self.assertEqual(wh_br["workers_online"], 1)
		self.assertEqual(wh_br["standard_queue_workers"], 1)
		self.assertEqual(wh_br["standard_queues_covered"], ["default", "long", "short"])

		# Stopped message reflects 1-min schedule (not stale 2-min text)
		with (
			patch("frappe.utils.background_jobs.get_workers", return_value=[]),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			wh_zero = branch_dashboard_api.get_branch_dashboard_overview()["worker_health"]
		self.assertIn("1-min", wh_zero["summary"])
		self.assertNotIn("2-min", wh_zero["summary"])

		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with (
			patch("frappe.utils.background_jobs.get_workers", side_effect=_fake_get_workers),
			patch("frappe.utils.background_jobs.get_queue", side_effect=lambda qn: qn),
			patch("frappe.utils.scheduler.is_scheduler_disabled", return_value=False),
			patch("frappe.utils.scheduler.is_scheduler_inactive", return_value=False),
		):
			wh_cl = cloud_dashboard_api.get_cloud_dashboard_overview()["worker_health"]
		self.assertEqual(wh_cl["overall_status"], "Active")
		self.assertEqual(wh_cl["tone"], "green")
		self.assertEqual(wh_cl["workers_online"], 1)
		self.assertEqual(wh_cl["standard_queue_workers"], 1)

		# B. Branch Punch Stream exposes punch_state_label & inferred_log_type (IN / OUT)
		dev = self._create_device("IO1")
		pin = f"91{self._run_tag[:6]}"
		emp = self._create_employee(pin=pin, suffix="IO1")
		t_in = datetime(2026, 12, 23, 8, 5, 0)
		t_out = datetime(2026, 12, 23, 17, 5, 0)

		p_in = self._insert_punch_log(
			device=dev,
			pin=pin,
			punch_time=t_in,
			status=constants.PUNCH_STATUS_SYNCED,
			employee=emp.name,
		)
		frappe.db.set_value("Biometric Punch Log", p_in.name, {"punch_state_code": 0, "log_type": "IN"}, update_modified=False)

		p_out = self._insert_punch_log(
			device=dev,
			pin=pin,
			punch_time=t_out,
			status=constants.PUNCH_STATUS_SYNCED,
			employee=emp.name,
		)
		frappe.db.set_value("Biometric Punch Log", p_out.name, {"punch_state_code": 1, "log_type": "OUT"}, update_modified=False)

		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			branch=self.branch_a_name,
			branch_id=self.branch_a_id,
		)
		stream = branch_dashboard_api.get_branch_punch_stream(limit=25)
		by_uid = {r["punch_uid"]: r for r in stream["records"]}
		self.assertEqual(by_uid[p_in.punch_uid]["inferred_log_type"], "IN")
		self.assertEqual(by_uid[p_in.punch_uid]["punch_state_label"], "Check-In")
		self.assertEqual(by_uid[p_out.punch_uid]["inferred_log_type"], "OUT")
		self.assertEqual(by_uid[p_out.punch_uid]["punch_state_label"], "Check-Out")

		# C. Cloud Inbox exposes explicit log_type (IN / OUT)
		ib_in = self._insert_inbox(
			branch_id=self.branch_a_id,
			device=dev,
			device_serial=dev.serial_number,
			pin=pin,
			punch_time=t_in,
			status=constants.INBOX_STATUS_PROCESSED,
		)
		frappe.db.set_value("Attendance Sync Inbox", ib_in.name, "punch_log", p_in.name, update_modified=False)

		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		inbox_resp = cloud_dashboard_api.get_cloud_inbox_records(punch_uid=ib_in.event_id)
		self.assertEqual(len(inbox_resp["records"]), 1)
		self.assertEqual(inbox_resp["records"][0]["log_type"], "IN")
		self.assertEqual(inbox_resp["records"][0]["punch_state_code"], 0)


