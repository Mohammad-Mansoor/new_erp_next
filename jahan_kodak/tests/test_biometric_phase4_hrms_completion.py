# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Phase 4 (Steps 4.1, 4.2 & 4.3) automated tests for Cloud HQ HRMS Attendance Completion.

Verification scope:
- Runs strictly on ``development.localhost`` (never accesses ``branch01.local``).
- Uses isolated synthetic Shift Types, Employees, Biometric Devices, and Inbox/Punch
  records, always passing explicit ``shift_types=[...]`` to HRMS Auto Attendance so
  unrelated business records on the site are never scanned or modified.
- Covers:
  - Step 4.1: Role/config isolation, multi-device ``MIN(W_cloud)``, backlog/conflict holds,
    strict monotonicity, linked-enabled-device gate, and real HRMS Auto Attendance delegation.
  - Step 4.2: Read-only exception diagnostics (late punches, skipped check-ins, existing
    Attendance conflicts, missing/invalid/ambiguous/off-shift check-ins, unresolved Inbox &
    Punch Logs, shared-shift non-biometric warnings, zero manual/mobile false positives,
    deduplication, pagination, Asia/Kabul timezone conversion), RBAC & POST authorization,
    and audited non-destructive recovery helpers (``refresh_unassigned_biometric_checkin_shifts``
    and ``requeue_skipped_biometric_checkins``).
  - Step 4.3: Option A scheduled Cloud watermark advancement inside
    ``sync_scheduler.scheduled_cloud_inbox_tick()``, independent Redis locks, stale-lock
    recovery, failure isolation, zero scheduled calls to HRMS ``process_auto_attendance()``,
    and unmodified ``hooks.py`` integrity.
"""

from __future__ import annotations

import json
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak import hooks as app_hooks
from jahan_kodak.biometric import (
	attendance_completion,
	constants,
	inbox,
	locks,
	sync_scheduler,
	watermark,
)


class TestBiometricPhase4HRMSCompletion(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		frappe.set_user("Administrator")
		self._run_tag = secrets.token_hex(4).upper()
		self._test_started_at = datetime.now() - timedelta(seconds=2)

		self._created_employees: list[str] = []
		self._created_shifts: list[str] = []
		self._created_devices: list[str] = []
		self._created_users: list[str] = []
		self._created_branches: list[str] = []
		self._created_cbm: list[str] = []
		self._created_inbox_ids: list[str] = []
		self._created_punch_uids: list[str] = []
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
			"default_debounce_minutes": cfg.default_debounce_minutes,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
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
		self._orig_api_secret = cfg.get_password("api_secret", raise_exception=False) if self._had_auth_secret else None

		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")
		if self._orig_geo:
			frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 0)

		self.company = (
			frappe.db.get_value("Company", {}, "name")
			or frappe.defaults.get_global_default("company")
		)
		self.assertTrue(bool(self.company), "Expected an existing Company on development.localhost")

		self.branch_id = f"P4BR_{self._run_tag}"
		self.branch_name = f"P4 Branch {self._run_tag}"
		self.api_key = f"p4_key_{self._run_tag}"
		self.api_secret = f"p4_sec_{secrets.token_hex(8)}"

		if not frappe.db.exists("Branch", self.branch_name):
			br_dict: dict[str, Any] = {"doctype": "Branch", "branch": self.branch_name}
			if frappe.get_meta("Branch").has_field("custom_company"):
				br_dict["custom_company"] = self.company
			br = frappe.get_doc(br_dict)
			br.insert(ignore_permissions=True)
			self._created_branches.append(br.name)

		cbm = frappe.get_doc(
			{
				"doctype": "Cloud Branch Master",
				"branch_id": self.branch_id,
				"branch_name": self.branch_name,
				"api_key": self.api_key,
				"api_secret": self.api_secret,
				"is_active": 1,
			}
		)
		cbm.insert(ignore_permissions=True)
		self._created_cbm.append(cbm.name)

		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_CLOUD,
			auto_advance_shift_last_sync=1,
			default_debounce_minutes=5,
		)
		frappe.db.commit()

	def tearDown(self):
		frappe.set_user("Administrator")
		try:
			frappe.db.rollback()
		except Exception:
			pass

		# 1. Cancel & delete Attendance + Checkin + Comments for synthetic employees
		if self._created_employees:
			att_names = frappe.get_all(
				"Attendance",
				filters={"employee": ["in", self._created_employees]},
				pluck="name",
			)
			for att_name in att_names:
				frappe.db.delete("Comment", {"reference_doctype": "Attendance", "reference_name": att_name})
				frappe.db.sql("DELETE FROM `tabAttendance` WHERE `name` = %s", (att_name,))

			ckin_names = frappe.get_all(
				"Employee Checkin",
				filters={"employee": ["in", self._created_employees]},
				pluck="name",
			)
			for ck_name in ckin_names:
				frappe.db.delete(
					"Comment", {"reference_doctype": "Employee Checkin", "reference_name": ck_name}
				)
			if ckin_names:
				frappe.db.delete("Employee Checkin", {"name": ["in", ckin_names]})

			frappe.db.delete("Shift Assignment", {"employee": ["in", self._created_employees]})

		# 2. Delete synthetic Inbox, Punch Logs, Devices, Shifts, Employees, Run Logs, Branches, Users
		device_serials = []
		if self._created_devices:
			device_serials = frappe.get_all(
				"Biometric Device",
				filters={"name": ["in", self._created_devices]},
				pluck="serial_number",
			)

		if self._created_inbox_ids:
			frappe.db.delete("Attendance Sync Inbox", {"name": ["in", self._created_inbox_ids]})
		if device_serials:
			frappe.db.delete("Attendance Sync Inbox", {"device_serial_number": ["in", device_serials]})
			frappe.db.delete("Biometric Punch Log", {"device_serial_number": ["in", device_serials]})
		frappe.db.delete("Attendance Sync Inbox", {"branch_id": self.branch_id})
		frappe.db.delete("Biometric Punch Log", {"branch_id": self.branch_id})
		if self._created_punch_uids:
			frappe.db.delete("Biometric Punch Log", {"name": ["in", self._created_punch_uids]})

		if self._created_run_logs:
			frappe.db.delete("Attendance Sync Run Log", {"name": ["in", self._created_run_logs]})
		frappe.db.sql(
			"""
			DELETE FROM `tabAttendance Sync Run Log`
			WHERE `branch_id` = %s
			   OR (`run_type` IN (%s, %s, %s) AND `creation` >= %s)
			""",
			(
				self.branch_id,
				attendance_completion.RUN_TYPE_SHIFT_WATERMARK_ADVANCE,
				inbox.RUN_TYPE_CLOUD_INBOX_PROCESS,
				watermark.RUN_TYPE_WATERMARK_SYNC,
				self._test_started_at,
			),
		)

		if self._created_devices:
			frappe.db.delete("Biometric Device Shift", {"parent": ["in", self._created_devices]})
			frappe.db.delete("Biometric Device", {"name": ["in", self._created_devices]})

		if self._created_shifts:
			frappe.db.delete("Shift Type", {"name": ["in", self._created_shifts]})

		if self._created_employees:
			frappe.db.delete("Employee", {"name": ["in", self._created_employees]})

		if self._created_cbm:
			frappe.db.delete("__Auth", {"doctype": "Cloud Branch Master", "name": ["in", self._created_cbm]})
			frappe.db.delete("Cloud Branch Master", {"name": ["in", self._created_cbm]})
		if self._created_branches:
			frappe.db.delete("Branch", {"name": ["in", self._created_branches]})

		for user_email in self._created_users:
			frappe.db.delete("Has Role", {"parent": user_email})
			frappe.db.delete("User", {"name": user_email})

		# Clean synthetic Error Logs created during simulated-failure tests
		frappe.db.sql(
			"""
			DELETE FROM `tabError Log`
			WHERE `creation` >= %s
			  AND (
				`method` LIKE %s
				OR `method` LIKE %s
				OR `method` LIKE %s
				OR `method` LIKE %s
				OR `method` LIKE %s
			  )
			""",
			(
				self._test_started_at,
				"Biometric Shift Watermark Advance Error%",
				"Biometric Cloud Auto Attendance Error%",
				"Biometric Shift Refresh Error%",
				"Biometric Checkin Requeue Error%",
				"Biometric Sync Scheduler Error%",
			),
		)

		# Restore Attendance Sync Config cleanly
		cfg = frappe.get_single("Attendance Sync Config")
		for k, v in self._orig_sync_cfg.items():
			setattr(cfg, k, v)
		cfg.save(ignore_permissions=True)
		if self._had_auth_secret and self._orig_api_secret is not None:
			from frappe.utils.password import set_encrypted_password

			set_encrypted_password("Attendance Sync Config", "Attendance Sync Config", self._orig_api_secret, "api_secret")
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
	# Isolated Synthetic Fixture Builders
	# ------------------------------------------------------------------
	def _set_config(self, **kwargs: Any) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		if kwargs.get("server_role") == constants.SERVER_ROLE_BRANCH and kwargs.get("enabled"):
			kwargs.setdefault("branch", self.branch_name)
			kwargs.setdefault("branch_id", self.branch_id)
			kwargs.setdefault("cloud_url", "https://cloud.example.local")
			kwargs.setdefault("api_key", self.api_key)
			kwargs.setdefault("api_secret", self.api_secret)
		for k, v in kwargs.items():
			setattr(cfg, k, v)
		cfg.save(ignore_permissions=True)
		frappe.db.commit()

	def _create_shift(
		self,
		suffix: str,
		*,
		start_time: str = "08:00:00",
		end_time: str = "17:00:00",
		enable_auto_attendance: int = 1,
		auto_update_last_sync: int = 0,
		process_attendance_after: str | date | None = "2026-12-20",
		last_sync_of_checkin: datetime | str | None = None,
		begin_before: int = 60,
		allow_after: int = 60,
		mark_auto_attendance_on_holidays: int = 1,
		working_hours_threshold_for_absent: float = 0.0,
		working_hours_threshold_for_half_day: float = 4.0,
	) -> Any:
		name = f"P4 Shift {suffix} {self._run_tag}"
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"__newname": name,
				"start_time": start_time,
				"end_time": end_time,
				"enable_auto_attendance": enable_auto_attendance,
				"auto_update_last_sync": auto_update_last_sync,
				"process_attendance_after": process_attendance_after,
				"last_sync_of_checkin": last_sync_of_checkin,
				"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
				"working_hours_calculation_based_on": "First Check-in and Last Check-out",
				"begin_check_in_before_shift_start_time": begin_before,
				"allow_check_out_after_shift_end_time": allow_after,
				"mark_auto_attendance_on_holidays": mark_auto_attendance_on_holidays,
				"working_hours_threshold_for_absent": working_hours_threshold_for_absent,
				"working_hours_threshold_for_half_day": working_hours_threshold_for_half_day,
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_shifts.append(doc.name)
		return doc

	def _create_device(
		self,
		suffix: str,
		*,
		enabled: int = 1,
		connection_status: str = "Online",
		last_sync_watermark: datetime | str | None = None,
		linked_shifts: list[str] | None = None,
		branch_id: str | None = None,
	) -> Any:
		sn = f"P4SN_{suffix}_{self._run_tag}"
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Device",
				"device_name": f"P4 Dev {suffix} {self._run_tag}",
				"device_model": "ZKTeco K40",
				"serial_number": sn,
				"branch": self.branch_name,
				"branch_id": branch_id or self.branch_id,
				"enabled": enabled,
				"ip_address": "192.168.55.101",
				"port": 4370,
				"comm_key": 0,
				"connection_status": connection_status,
				"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
				"linked_shifts": [{"shift_type": s} for s in (linked_shifts or [])],
			}
		)
		doc.insert(ignore_permissions=True)
		if last_sync_watermark is not None:
			frappe.db.set_value(
				"Biometric Device",
				doc.name,
				"last_sync_watermark",
				constants.normalize_punch_time(last_sync_watermark),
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
		date_of_joining: str = "2026-12-01",
	) -> Any:
		emp = frappe.get_doc(
			{
				"doctype": "Employee",
				"employee_number": f"P4EMP-{suffix}-{self._run_tag}",
				"first_name": f"P4Emp{suffix}",
				"last_name": self._run_tag,
				"gender": frappe.db.get_value("Gender", {}, "name") or "Male",
				"date_of_birth": "1995-01-15",
				"date_of_joining": date_of_joining,
				"company": self.company,
				"status": "Active",
				"branch": self.branch_name,
				"default_shift": default_shift,
				"attendance_device_id": pin,
			}
		)
		emp.insert(ignore_permissions=True)
		self._created_employees.append(emp.name)
		return emp

	def _insert_inbox_row(
		self,
		*,
		device_serial: str,
		device_name: str | None,
		pin: str,
		punch_time: datetime,
		status: str = constants.INBOX_STATUS_RECEIVED,
		branch_id: str | None = None,
	) -> Any:
		bid = branch_id or self.branch_id
		uid = constants.compute_punch_uid(device_serial, pin, punch_time)
		canon = inbox.build_canonical_event_dict(
			branch_id=bid,
			device_serial_number=device_serial,
			device_user_id=pin,
			punch_time=punch_time,
		)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Inbox",
				"event_id": uid,
				"branch_id": bid,
				"branch": self.branch_name if device_name else None,
				"device_serial_number": device_serial,
				"device": device_name,
				"delivery_mode": inbox.DELIVERY_MODE_INBOX_OUTBOX,
				"punch_time": punch_time,
				"status": status,
				"received_at": punch_time,
				"payload_hash": inbox.compute_event_payload_hash(canon),
				"payload_json": constants.canonical_json_bytes(canon).decode("utf-8"),
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_inbox_ids.append(doc.name)
		return doc

	def _insert_pending_punch_log(
		self,
		*,
		device: Any,
		pin: str,
		punch_time: datetime,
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
				"source_channel": "Branch Sync",
				"status": constants.PUNCH_STATUS_PENDING,
				"raw_payload": json.dumps({"pin": pin, "ts": constants.format_punch_time(punch_time)}),
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_punch_uids.append(doc.name)
		return doc

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"p4_{suffix.lower()}_{self._run_tag.lower()}@example.com"
		u = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"P4{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"roles": [{"role": r} for r in roles],
			}
		)
		u.insert(ignore_permissions=True)
		self._created_users.append(email)
		return email

	# ------------------------------------------------------------------
	# 1. Role Isolation, Disabled Config & auto_advance_shift_last_sync=0
	# ------------------------------------------------------------------
	def test_cloud_local_isolation_disabled_config_and_auto_advance_toggle(self):
		orig_wm = datetime(2026, 12, 20, 18, 0, 0)
		shift = self._create_shift("ISO", last_sync_of_checkin=orig_wm)
		self._create_device(
			"ISO1",
			last_sync_watermark=datetime(2026, 12, 22, 18, 5, 0),
			linked_shifts=[shift.name],
		)
		frappe.db.commit()

		ref_now = datetime(2026, 12, 22, 19, 0, 0)

		# A. Local Branch -> fast-exit with ZERO Redis lock calls & ZERO Shift Type / Attendance writes
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH, auto_advance_shift_last_sync=1)
		with patch.object(
			attendance_completion,
			"site_redis_lock",
			side_effect=AssertionError("Local Branch must never touch Phase 4 Redis locks"),
		):
			ev = attendance_completion.evaluate_shift_watermark(shift.name, reference_now=ref_now)
			self.assertEqual(ev.reason, "NOT_CLOUD_SERVER")
			self.assertFalse(ev.eligible)

			adv = attendance_completion.advance_shift_watermarks_on_cloud(
				shift_types=[shift.name], reference_now=ref_now
			)
			self.assertEqual(adv["status"], "Skipped")
			self.assertEqual(adv["reason"], "NOT_CLOUD_SERVER")

			aa = attendance_completion.run_cloud_auto_attendance(
				shift_types=[shift.name], reference_now=ref_now
			)
			self.assertEqual(aa["status"], "Skipped")
			self.assertEqual(aa["reason"], "NOT_CLOUD_SERVER")

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			orig_wm,
		)

		# B. Disabled Config -> fast-exit with ZERO Redis lock calls
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD, auto_advance_shift_last_sync=1)
		with patch.object(
			attendance_completion,
			"site_redis_lock",
			side_effect=AssertionError("Disabled config must never touch Phase 4 Redis locks"),
		):
			self.assertEqual(
				attendance_completion.evaluate_shift_watermark(shift.name, reference_now=ref_now).reason,
				"SYNC_DISABLED",
			)
			self.assertEqual(
				attendance_completion.advance_shift_watermarks_on_cloud(
					shift_types=[shift.name], reference_now=ref_now
				)["reason"],
				"SYNC_DISABLED",
			)
			self.assertEqual(
				attendance_completion.run_cloud_auto_attendance(
					shift_types=[shift.name], reference_now=ref_now
				)["reason"],
				"SYNC_DISABLED",
			)

		# C. Cloud HQ enabled, auto_advance_shift_last_sync = 0 -> watermark advance skips with zero Redis lock calls
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, auto_advance_shift_last_sync=0)
		with patch.object(
			attendance_completion,
			"site_redis_lock",
			side_effect=AssertionError("auto_advance_shift_last_sync=0 must fast-exit before Redis"),
		):
			self.assertEqual(
				attendance_completion.evaluate_shift_watermark(shift.name, reference_now=ref_now).reason,
				"AUTO_ADVANCE_DISABLED",
			)
			adv_off = attendance_completion.advance_shift_watermarks_on_cloud(
				shift_types=[shift.name], reference_now=ref_now
			)
			self.assertEqual(adv_off["status"], "Skipped")
			self.assertEqual(adv_off["reason"], "AUTO_ADVANCE_DISABLED")

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			orig_wm,
		)

	# ------------------------------------------------------------------
	# 2. Unlinked Shift, Missing Device Watermark, Multi-Device MIN(W_cloud), Offline & Stale Reporting
	# ------------------------------------------------------------------
	def test_missing_watermark_multi_device_min_and_offline_stale_reporting(self):
		ref_now = datetime(2026, 12, 24, 20, 0, 0)
		orig_wm = datetime(2026, 12, 21, 18, 0, 0)

		# Unlinked shift (only disabled device linked) must be skipped untouched
		unlinked_shift = self._create_shift("UNLINK", last_sync_of_checkin=orig_wm)
		self._create_device(
			"DIS",
			enabled=0,
			last_sync_watermark=datetime(2026, 12, 24, 18, 0, 0),
			linked_shifts=[unlinked_shift.name],
		)

		shift = self._create_shift("MULTI", last_sync_of_checkin=orig_wm)
		dev_a = self._create_device(
			"MA",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 24, 18, 10, 0),
			linked_shifts=[shift.name],
		)
		dev_b = self._create_device(
			"MB",
			connection_status="Never Connected",
			last_sync_watermark=None,
			linked_shifts=[shift.name],
		)
		dev_c = self._create_device(
			"MC",
			connection_status="Stale",
			last_sync_watermark=datetime(2026, 12, 23, 20, 0, 0),
			linked_shifts=[shift.name],
		)
		frappe.db.commit()

		# Step 1: Dev B has NULL watermark -> HELD (LINKED_DEVICE_MISSING_WATERMARK), shift frozen at orig_wm
		res1 = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[unlinked_shift.name, shift.name],
			reference_now=ref_now,
		)
		by_shift1 = {r["shift_type"]: r for r in res1["results"]}
		self.assertEqual(by_shift1[unlinked_shift.name]["reason"], "NO_LINKED_ENABLED_DEVICES")
		self.assertEqual(by_shift1[shift.name]["action"], "HELD")
		self.assertEqual(by_shift1[shift.name]["reason"], "LINKED_DEVICE_MISSING_WATERMARK")
		self.assertEqual(by_shift1[shift.name]["missing_watermark_devices"], [dev_b.name])
		self.assertEqual(by_shift1[shift.name]["stale_devices"], [dev_c.name])
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			orig_wm,
		)

		# Step 2: Dev B confirmed Dec 23 18:05 before going Offline -> advances strictly to MIN(W_cloud) = Dec 23 18:05
		# and transparently reports both Offline (dev_b) and Stale (dev_c) devices!
		frappe.db.set_value(
			"Biometric Device",
			dev_b.name,
			{
				"connection_status": "Offline",
				"last_sync_watermark": datetime(2026, 12, 23, 18, 5, 0),
			},
		)
		frappe.db.commit()

		res2 = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name],
			reference_now=ref_now,
		)
		self.assertEqual(res2["status"], "OK")
		self.assertEqual(res2["advanced"], 1)
		self.assertIsNotNone(res2["run_log"])
		r2 = res2["results"][0]
		self.assertEqual(r2["action"], "ADVANCED")
		self.assertEqual(r2["safe_watermark"], "2026-12-23 18:05:00")
		self.assertEqual(r2["offline_devices"], [dev_b.name])
		self.assertEqual(r2["stale_devices"], [dev_c.name])
		self.assertTrue(any("LINKED_OFFLINE_DEVICES" in w for w in r2["warnings"]))
		self.assertTrue(any("LINKED_STALE_DEVICES" in w for w in r2["warnings"]))
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 23, 18, 5, 0),
		)

		# Step 3: Repeating while Dev B stays Offline at Dec 23 18:05 is UNCHANGED (automatically frozen for Dec 24)
		res3 = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name],
			reference_now=ref_now,
		)
		self.assertEqual(res3["advanced"], 0)
		self.assertEqual(res3["unchanged"], 1)
		self.assertIsNone(res3["run_log"])

		# Step 4: Dev B & Dev C recover to Online at Dec 24 18:10 -> shift advances cleanly to Dec 24 18:10
		for dname in (dev_b.name, dev_c.name):
			frappe.db.set_value(
				"Biometric Device",
				dname,
				{"connection_status": "Online", "last_sync_watermark": datetime(2026, 12, 24, 18, 10, 0)},
			)
		frappe.db.commit()

		res4 = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name],
			reference_now=ref_now,
		)
		self.assertEqual(res4["advanced"], 1)
		self.assertEqual(res4["results"][0]["offline_devices"], [])
		self.assertEqual(res4["results"][0]["stale_devices"], [])
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 18, 10, 0),
		)
		_ = dev_a

	# ------------------------------------------------------------------
	# 3. Unprocessed Inbox, Pending Punch Log, Failed/Dead Letter & D1 Unregistered Backlog Protection
	# ------------------------------------------------------------------
	def test_unprocessed_inbox_pending_punch_failed_dead_letter_and_unregistered_backlog(self):
		ref_now = datetime(2026, 12, 24, 21, 0, 0)
		shift = self._create_shift("BKLOG", last_sync_of_checkin=datetime(2026, 12, 21, 18, 0, 0))
		dev = self._create_device(
			"BK1",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 24, 18, 30, 0),
			linked_shifts=[shift.name],
		)

		# A. Dead Letter Inbox row at Dec 22 09:00:00 -> NEVER ignored; caps watermark at Dec 22 08:59:59
		ib_dl = self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin="4101",
			punch_time=datetime(2026, 12, 22, 9, 0, 0),
			status=constants.INBOX_STATUS_DEAD_LETTER,
		)
		# Failed Inbox row later at Dec 22 14:00:00
		ib_fail = self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin="4102",
			punch_time=datetime(2026, 12, 22, 14, 0, 0),
			status=constants.INBOX_STATUS_FAILED,
		)
		frappe.db.commit()

		res_dl = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		r_dl = res_dl["results"][0]
		self.assertEqual(r_dl["action"], "ADVANCED")
		self.assertEqual(r_dl["reason"], "ADVANCED_CAPPED_BY_BACKLOG")
		self.assertTrue(r_dl["capped_by_backlog"])
		self.assertEqual(r_dl["failed_or_dead_letter_inbox_count"], 2)
		self.assertEqual(r_dl["oldest_unprocessed_punch_time"], "2026-12-22 09:00:00")
		self.assertEqual(r_dl["safe_watermark"], "2026-12-22 08:59:59")
		self.assertTrue(any("HELD_BY_FAILED_OR_DEAD_LETTER_INBOX" in w for w in r_dl["warnings"]))
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 22, 8, 59, 59),
		)

		# B. Resolve Dead Letter -> Failed row at Dec 22 14:00 still caps at Dec 22 13:59:59
		frappe.db.set_value("Attendance Sync Inbox", ib_dl.name, "status", constants.INBOX_STATUS_PROCESSED)
		frappe.db.commit()

		res_fail = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		self.assertEqual(res_fail["results"][0]["safe_watermark"], "2026-12-22 13:59:59")
		self.assertEqual(res_fail["results"][0]["failed_or_dead_letter_inbox_count"], 1)

		# C. Resolve Failed -> add Pending Biometric Punch Log at Dec 23 08:00:00 -> caps at Dec 23 07:59:59
		frappe.db.set_value("Attendance Sync Inbox", ib_fail.name, "status", constants.INBOX_STATUS_PROCESSED)
		pl_pend = self._insert_pending_punch_log(
			device=dev,
			pin="4103",
			punch_time=datetime(2026, 12, 23, 8, 0, 0),
		)
		frappe.db.commit()

		res_pl = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		self.assertEqual(res_pl["results"][0]["pending_punch_log_count"], 1)
		self.assertEqual(res_pl["results"][0]["safe_watermark"], "2026-12-23 07:59:59")

		# D. Resolve Pending Punch Log -> add D1 unregistered-device Inbox row on same branch at Dec 23 15:00:00
		frappe.db.set_value("Biometric Punch Log", pl_pend.name, "status", constants.PUNCH_STATUS_PROCESSED)
		ib_unreg = self._insert_inbox_row(
			device_serial=f"UNREG_K70_{self._run_tag}",
			device_name=None,
			pin="4104",
			punch_time=datetime(2026, 12, 23, 15, 0, 0),
			status=constants.INBOX_STATUS_RECEIVED,
			branch_id=self.branch_id,
		)
		frappe.db.commit()

		res_unreg = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		self.assertEqual(res_unreg["results"][0]["unregistered_branch_inbox_count"], 1)
		self.assertEqual(res_unreg["results"][0]["safe_watermark"], "2026-12-23 14:59:59")
		self.assertTrue(any("UNREGISTERED_BRANCH_DEVICE_BACKLOG" in w for w in res_unreg["results"][0]["warnings"]))

		# E. Late Dead Letter punch older than existing last_sync (Dec 21 09:00) -> HELD, NEVER moves backwards!
		ib_old_dl = self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin="4105",
			punch_time=datetime(2026, 12, 21, 9, 0, 0),
			status=constants.INBOX_STATUS_DEAD_LETTER,
		)
		frappe.db.commit()

		res_hold = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		self.assertEqual(res_hold["advanced"], 0)
		self.assertEqual(res_hold["held"], 1)
		self.assertEqual(res_hold["results"][0]["action"], "HELD")
		self.assertEqual(res_hold["results"][0]["reason"], "HELD_BY_UNPROCESSED_BACKLOG")
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 23, 14, 59, 59),
		)

		# F. Clear all remaining unresolved Inbox rows -> advances completely to full W_cloud (Dec 24 18:30:00)
		frappe.db.set_value("Attendance Sync Inbox", ib_unreg.name, "status", constants.INBOX_STATUS_PROCESSED)
		frappe.db.set_value("Attendance Sync Inbox", ib_old_dl.name, "status", constants.INBOX_STATUS_PROCESSED)
		frappe.db.commit()

		res_clear = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift.name], reference_now=ref_now
		)
		self.assertEqual(res_clear["advanced"], 1)
		self.assertEqual(res_clear["results"][0]["reason"], "ADVANCED")
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 18, 30, 0),
		)

	# ------------------------------------------------------------------
	# 4. Future Clock-Skew Cap, Monotonicity & HRMS auto_update_last_sync Conflict
	# ------------------------------------------------------------------
	def test_future_timestamp_cap_monotonicity_and_hrms_auto_update_conflict(self):
		ref_now = datetime(2026, 12, 24, 12, 0, 0)

		# A. Future device watermark (+8h ahead of Cloud time) capped strictly at reference_now
		shift_skew = self._create_shift("SKEW", last_sync_of_checkin=datetime(2026, 12, 23, 18, 0, 0))
		self._create_device(
			"SK1",
			last_sync_watermark=datetime(2026, 12, 24, 20, 0, 0),
			linked_shifts=[shift_skew.name],
		)

		# B. Existing Shift last_sync_of_checkin already ahead of device W_cloud -> frozen monotonically (never backwards)
		shift_mono = self._create_shift("MONO", last_sync_of_checkin=datetime(2026, 12, 24, 10, 0, 0))
		self._create_device(
			"MN1",
			last_sync_watermark=datetime(2026, 12, 23, 18, 0, 0),
			linked_shifts=[shift_mono.name],
		)

		# C. HRMS auto_update_last_sync == 1 -> CONFLICT, untouched (neither last_sync nor flag mutated)
		conflict_orig_wm = datetime(2026, 12, 22, 18, 0, 0)
		shift_conflict = self._create_shift(
			"CONF",
			auto_update_last_sync=1,
			last_sync_of_checkin=conflict_orig_wm,
		)
		self._create_device(
			"CF1",
			last_sync_watermark=datetime(2026, 12, 24, 11, 0, 0),
			linked_shifts=[shift_conflict.name],
		)
		frappe.db.commit()

		res = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift_skew.name, shift_mono.name, shift_conflict.name],
			reference_now=ref_now,
		)
		by_shift = {r["shift_type"]: r for r in res["results"]}

		self.assertEqual(by_shift[shift_skew.name]["action"], "ADVANCED")
		self.assertEqual(by_shift[shift_skew.name]["reason"], "ADVANCED_CAPPED_BY_NOW")
		self.assertTrue(by_shift[shift_skew.name]["capped_by_reference_now"])
		self.assertEqual(by_shift[shift_skew.name]["safe_watermark"], "2026-12-24 12:00:00")
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_skew.name, "last_sync_of_checkin")),
			ref_now,
		)

		self.assertEqual(by_shift[shift_mono.name]["action"], "HELD")
		self.assertEqual(by_shift[shift_mono.name]["reason"], "FROZEN_MONOTONIC_BELOW_EXISTING")
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_mono.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 10, 0, 0),
		)

		self.assertEqual(by_shift[shift_conflict.name]["action"], "CONFLICT")
		self.assertEqual(by_shift[shift_conflict.name]["reason"], "HRMS_AUTO_UPDATE_CONFLICT")
		self.assertTrue(by_shift[shift_conflict.name]["hrms_auto_update_conflict"])
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_conflict.name, "last_sync_of_checkin")),
			conflict_orig_wm,
		)
		self.assertEqual(frappe.db.get_value("Shift Type", shift_conflict.name, "auto_update_last_sync"), 1)
		self.assertIsNotNone(res["run_log"])

		# run_cloud_auto_attendance must also skip the conflicted shift without executing HRMS on it
		aa_conf = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift_conflict.name],
			reference_now=ref_now,
			advance_watermarks_first=False,
		)
		self.assertEqual(aa_conf["conflict_shifts"], 1)
		self.assertEqual(aa_conf["executed_shifts"], 0)
		self.assertEqual(aa_conf["results"][0]["reason"], "HRMS_AUTO_UPDATE_CONFLICT")

	# ------------------------------------------------------------------
	# 5. End-to-End HRMS Auto Attendance Delegation, Late Punch, Idempotency & Existing Attendance Preservation
	# ------------------------------------------------------------------
	def test_end_to_end_hrms_auto_attendance_late_punch_idempotency_and_existing_preservation(self):
		shift = self._create_shift(
			"E2E",
			start_time="08:00:00",
			end_time="17:00:00",
			enable_auto_attendance=1,
			auto_update_last_sync=0,
			process_attendance_after="2026-12-20",
			last_sync_of_checkin=None,
			begin_before=60,
			allow_after=60,
			mark_auto_attendance_on_holidays=1,
			working_hours_threshold_for_absent=0.0,
			working_hours_threshold_for_half_day=4.0,
		)
		dev = self._create_device(
			"E2E1",
			connection_status="Online",
			last_sync_watermark=None,
			linked_shifts=[shift.name],
		)
		emp1 = self._create_employee(pin=f"81{self._run_tag[:4]}", suffix="1", default_shift=shift.name)
		emp2 = self._create_employee(pin=f"82{self._run_tag[:4]}", suffix="2", default_shift=shift.name)

		# 5A. Ingest Dec 21 IN & OUT punches for emp1 via Inbox -> process_inbox_batch creates Employee Checkins
		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp1.attendance_device_id,
			punch_time=datetime(2026, 12, 21, 8, 5, 0),
		)
		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp1.attendance_device_id,
			punch_time=datetime(2026, 12, 21, 17, 5, 0),
		)
		frappe.db.commit()

		ib_res = inbox.process_inbox_batch(reference_now=datetime(2026, 12, 21, 18, 5, 0))
		self.assertEqual(ib_res["processed"], 2)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp1.name}), 2)

		# Branch confirms quiet period past shift_actual_end (18:00:00) -> W_cloud reaches 18:05:00
		wm_sync = watermark.apply_cloud_device_watermarks(
			self.branch_id,
			[
				{
					"serial_number": dev.serial_number,
					"connection_status": "Online",
					"confirmed_sync_watermark": "2026-12-21 18:05:00",
					"unsynced_punch_count": 0,
				}
			],
			reference_now=datetime(2026, 12, 21, 18, 6, 0),
		)
		self.assertEqual(wm_sync["updated"], 1)
		frappe.db.commit()

		# Run Phase 4 Cloud HQ Auto Attendance (advances Shift Type.last_sync_of_checkin & delegates to HRMS)
		aa1 = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name],
			reference_now=datetime(2026, 12, 21, 18, 10, 0),
			advance_watermarks_first=True,
		)
		self.assertEqual(aa1["status"], "OK")
		self.assertEqual(aa1["watermark_result"]["advanced"], 1)
		self.assertEqual(aa1["executed_shifts"], 1)
		self.assertEqual(aa1["results"][0]["checkins_handled"], 2)
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 21, 18, 5, 0),
		)

		att_dec21 = frappe.get_all(
			"Attendance",
			filters={"employee": emp1.name, "attendance_date": "2026-12-21", "docstatus": 1},
			fields=["name", "status", "working_hours", "shift"],
		)
		self.assertEqual(len(att_dec21), 1)
		self.assertEqual(att_dec21[0]["status"], "Present")
		self.assertEqual(att_dec21[0]["shift"], shift.name)
		self.assertAlmostEqual(float(att_dec21[0]["working_hours"]), 9.0, places=2)

		linked_ckins = frappe.get_all(
			"Employee Checkin",
			filters={"employee": emp1.name, "attendance": att_dec21[0]["name"]},
			pluck="name",
		)
		self.assertEqual(len(linked_ckins), 2)

		# 5B. Re-running is 100% idempotent (zero duplicate Attendance or Checkins)
		aa1_repeat = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name],
			reference_now=datetime(2026, 12, 21, 18, 15, 0),
			advance_watermarks_first=True,
		)
		self.assertEqual(aa1_repeat["watermark_result"]["advanced"], 0)
		self.assertEqual(aa1_repeat["results"][0]["checkins_handled"], 0)
		self.assertEqual(
			frappe.db.count("Attendance", {"employee": emp1.name, "attendance_date": "2026-12-21", "docstatus": 1}),
			1,
		)

		# 5C. Late-arriving historical punches for emp2 on Dec 20 (before established watermark Dec 21 18:05)
		# First cancel any auto-marked Dec 20 absent for emp2 if HRMS marked Dec 20 during 5A so we verify
		# clean late-punch eligibility when no attendance exists yet for Dec 20.
		pre_dec20 = frappe.get_all(
			"Attendance",
			filters={"employee": emp2.name, "attendance_date": "2026-12-20"},
			pluck="name",
		)
		for name in pre_dec20:
			frappe.db.sql("DELETE FROM `tabAttendance` WHERE `name` = %s", (name,))
		frappe.db.commit()

		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp2.attendance_device_id,
			punch_time=datetime(2026, 12, 20, 8, 10, 0),
		)
		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp2.attendance_device_id,
			punch_time=datetime(2026, 12, 20, 17, 10, 0),
		)
		frappe.db.commit()

		ib_late = inbox.process_inbox_batch(reference_now=datetime(2026, 12, 21, 18, 20, 0))
		self.assertEqual(ib_late["processed"], 2)
		self.assertEqual(ib_late["late_arrivals"], 2)

		# Watermark stays monotonically at Dec 21 18:05:00 while HRMS picks up the late Dec 20 check-ins!
		aa_late = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name],
			reference_now=datetime(2026, 12, 21, 18, 25, 0),
			advance_watermarks_first=True,
		)
		self.assertEqual(aa_late["status"], "OK")
		self.assertEqual(aa_late["results"][0]["checkins_handled"], 2)
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 21, 18, 5, 0),
		)
		att_emp2_dec20 = frappe.get_all(
			"Attendance",
			filters={"employee": emp2.name, "attendance_date": "2026-12-20", "docstatus": 1},
			fields=["name", "status", "working_hours"],
		)
		self.assertEqual(len(att_emp2_dec20), 1)
		self.assertEqual(att_emp2_dec20[0]["status"], "Present")
		self.assertAlmostEqual(float(att_emp2_dec20[0]["working_hours"]), 9.0, places=2)

		# 5D. Existing submitted Attendance (manual Work From Home on Dec 22) is NEVER overwritten or duplicated
		manual_att = frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": emp1.name,
				"attendance_date": "2026-12-22",
				"status": "Work From Home",
				"shift": shift.name,
			}
		)
		manual_att.insert(ignore_permissions=True)
		manual_att.submit()

		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp1.attendance_device_id,
			punch_time=datetime(2026, 12, 22, 8, 0, 0),
		)
		self._insert_inbox_row(
			device_serial=dev.serial_number,
			device_name=dev.name,
			pin=emp1.attendance_device_id,
			punch_time=datetime(2026, 12, 22, 17, 0, 0),
		)
		frappe.db.commit()

		self.assertEqual(inbox.process_inbox_batch(reference_now=datetime(2026, 12, 22, 18, 5, 0))["processed"], 2)
		watermark.apply_cloud_device_watermarks(
			self.branch_id,
			[
				{
					"serial_number": dev.serial_number,
					"connection_status": "Online",
					"confirmed_sync_watermark": "2026-12-22 18:05:00",
					"unsynced_punch_count": 0,
				}
			],
			reference_now=datetime(2026, 12, 22, 18, 6, 0),
		)
		frappe.db.commit()

		aa_preserve = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name],
			reference_now=datetime(2026, 12, 22, 18, 10, 0),
			advance_watermarks_first=True,
		)
		self.assertEqual(aa_preserve["status"], "OK")

		dec22_atts = frappe.get_all(
			"Attendance",
			filters={"employee": emp1.name, "attendance_date": "2026-12-22", "docstatus": 1},
			fields=["name", "status"],
		)
		self.assertEqual(len(dec22_atts), 1)
		self.assertEqual(dec22_atts[0]["name"], manual_att.name)
		self.assertEqual(dec22_atts[0]["status"], "Work From Home")

		# HRMS safely flagged the conflicting Dec 22 check-ins skip_auto_attendance=1 without overwriting manual_att
		dec22_ckins = frappe.get_all(
			"Employee Checkin",
			filters={"employee": emp1.name, "time": ["between", ["2026-12-22 00:00:00", "2026-12-22 23:59:59"]]},
			fields=["name", "attendance", "skip_auto_attendance"],
		)
		self.assertEqual(len(dec22_ckins), 2)
		for ck in dec22_ckins:
			self.assertFalse(ck["attendance"])
			self.assertEqual(ck["skip_auto_attendance"], 1)

	# ------------------------------------------------------------------
	# 6. Lock Contention, Per-Shift Failure Isolation/Recovery & Whitelisted API RBAC
	# ------------------------------------------------------------------
	def test_lock_contention_failure_isolation_recovery_and_api_rbac(self):
		ref_now = datetime(2026, 12, 24, 19, 0, 0)
		shift_a = self._create_shift("A_FAIL", last_sync_of_checkin=datetime(2026, 12, 22, 18, 0, 0))
		shift_b = self._create_shift("B_OK", last_sync_of_checkin=datetime(2026, 12, 22, 18, 0, 0))
		self._create_device(
			"FA",
			last_sync_watermark=datetime(2026, 12, 24, 18, 0, 0),
			linked_shifts=[shift_a.name],
		)
		self._create_device(
			"FB",
			last_sync_watermark=datetime(2026, 12, 24, 18, 0, 0),
			linked_shifts=[shift_b.name],
		)
		frappe.db.commit()

		# A. Distributed Redis lock contention skips cleanly on both locks
		with locks.site_redis_lock(attendance_completion.LOCK_CLOUD_SHIFT_WATERMARK, timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_lock = attendance_completion.advance_shift_watermarks_on_cloud(
				shift_types=[shift_a.name], reference_now=ref_now
			)
			self.assertEqual(res_lock["status"], "Skipped")
			self.assertEqual(res_lock["reason"], "LOCK_CONTENDED")

		with locks.site_redis_lock(attendance_completion.LOCK_CLOUD_HRMS_ATTENDANCE, timeout=30, blocking=False) as held_aa:
			self.assertTrue(held_aa)
			res_aa_lock = attendance_completion.run_cloud_auto_attendance(
				shift_types=[shift_a.name],
				reference_now=ref_now,
				advance_watermarks_first=False,
			)
			self.assertEqual(res_aa_lock["status"], "Skipped")
			self.assertEqual(res_aa_lock["reason"], "LOCK_CONTENDED")

		# B. Per-shift failure isolation & clean recovery on next run
		orig_eval = attendance_completion._evaluate_shift_row

		def _boom_on_shift_a(shift_row, *, reference_now, locking_read=True):
			if shift_row["name"] == shift_a.name:
				raise RuntimeError(f"Simulated shift failure api_secret={self.api_secret}")
			return orig_eval(shift_row, reference_now=reference_now, locking_read=locking_read)

		with patch.object(attendance_completion, "_evaluate_shift_row", side_effect=_boom_on_shift_a):
			res_partial = attendance_completion.advance_shift_watermarks_on_cloud(
				shift_types=[shift_a.name, shift_b.name],
				reference_now=ref_now,
			)

		self.assertEqual(res_partial["status"], "Partial")
		self.assertEqual(res_partial["advanced"], 1)
		self.assertEqual(res_partial["errors"], 1)
		by_sh = {r["shift_type"]: r for r in res_partial["results"]}
		self.assertEqual(by_sh[shift_a.name]["action"], "ERROR")
		self.assertNotIn(self.api_secret, by_sh[shift_a.name]["error_message"])
		self.assertEqual(by_sh[shift_b.name]["action"], "ADVANCED")
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_b.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 18, 0, 0),
		)
		# Shift A rolled back cleanly and recovers on retry
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_a.name, "last_sync_of_checkin")),
			datetime(2026, 12, 22, 18, 0, 0),
		)
		res_rec = attendance_completion.advance_shift_watermarks_on_cloud(
			shift_types=[shift_a.name, shift_b.name],
			reference_now=ref_now,
		)
		self.assertEqual(res_rec["status"], "OK")
		self.assertEqual(res_rec["advanced"], 1)
		self.assertEqual(res_rec["unchanged"], 1)
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_a.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 18, 0, 0),
		)

		# C. Whitelisted API RBAC & zero credential exposure
		hr_user = self._create_user_with_roles("HR", ["HR Manager"])
		br_user = self._create_user_with_roles("BR", ["Branch Manager"])
		sys_user = self._create_user_with_roles("SYS", ["System Manager"])
		frappe.db.commit()

		# Guest & Branch Manager rejected on all 3 endpoints
		for denied_user in ("Guest", br_user):
			frappe.set_user(denied_user)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.get_shift_watermark_diagnostics(shift_type=shift_a.name)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.trigger_shift_watermark_advance(shift_type=shift_a.name)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.trigger_cloud_auto_attendance(shift_type=shift_a.name)

		# HR Manager allowed diagnostics & Auto Attendance, denied System-Manager-only watermark trigger
		frappe.set_user(hr_user)
		diag_hr = attendance_completion.get_shift_watermark_diagnostics(shift_type=shift_a.name)
		self.assertEqual(diag_hr["status"], "OK")
		self.assertEqual(diag_hr["shift_count"], 1)
		diag_blob = json.dumps(diag_hr, default=str)
		self.assertNotIn(self.api_key, diag_blob)
		self.assertNotIn(self.api_secret, diag_blob)

		with self.assertRaises(frappe.PermissionError):
			attendance_completion.trigger_shift_watermark_advance(shift_type=shift_a.name)

		aa_hr = attendance_completion.trigger_cloud_auto_attendance(
			shift_type=shift_a.name,
			advance_watermarks_first=0,
		)
		self.assertEqual(aa_hr["status"], "OK")

		# System Manager allowed all 3 endpoints on Cloud HQ
		frappe.set_user(sys_user)
		wm_sys = attendance_completion.trigger_shift_watermark_advance(shift_type=shift_a.name)
		self.assertEqual(wm_sys["status"], "OK")

		# Local Branch rejected even for System Manager
		frappe.set_user("Administrator")
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.set_user(sys_user)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.get_shift_watermark_diagnostics(shift_type=shift_a.name)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.trigger_shift_watermark_advance(shift_type=shift_a.name)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.trigger_cloud_auto_attendance(shift_type=shift_a.name)

	# ------------------------------------------------------------------
	# 7. Linked-Device Enforcement for Explicitly Supplied Shift Types
	# ------------------------------------------------------------------
	def test_run_cloud_auto_attendance_enforces_linked_device_gate_for_explicit_shifts(self):
		from hrms.hr.doctype.shift_type.shift_type import ShiftType

		ref_now = datetime(2026, 12, 23, 19, 0, 0)
		target_wm = datetime(2026, 12, 23, 18, 5, 0)

		# 1. Linked shift (enabled device linked)
		linked_shift = self._create_shift(
			"EXP_LINKED",
			enable_auto_attendance=1,
			auto_update_last_sync=0,
			process_attendance_after="2026-12-23",
			last_sync_of_checkin=target_wm,
		)
		dev_enabled = self._create_device(
			"EXP_EN",
			enabled=1,
			connection_status="Online",
			last_sync_watermark=target_wm,
			linked_shifts=[linked_shift.name],
		)
		emp_linked = self._create_employee(
			pin=f"91{self._run_tag[:4]}",
			suffix="LNK",
			default_shift=linked_shift.name,
		)

		# 2. Completely unlinked shift (valid HRMS config & eligible check-ins, 0 linked devices)
		unlinked_shift = self._create_shift(
			"EXP_UNLINKED",
			enable_auto_attendance=1,
			auto_update_last_sync=0,
			process_attendance_after="2026-12-23",
			last_sync_of_checkin=target_wm,
		)
		emp_unlinked = self._create_employee(
			pin=f"92{self._run_tag[:4]}",
			suffix="UNL",
			default_shift=unlinked_shift.name,
		)

		# 3. Shift linked ONLY to a disabled device (must also be treated as NO_LINKED_ENABLED_DEVICES)
		disabled_dev_shift = self._create_shift(
			"EXP_DISDEV",
			enable_auto_attendance=1,
			auto_update_last_sync=0,
			process_attendance_after="2026-12-23",
			last_sync_of_checkin=target_wm,
		)
		self._create_device(
			"EXP_DIS",
			enabled=0,
			connection_status="Online",
			last_sync_watermark=target_wm,
			linked_shifts=[disabled_dev_shift.name],
		)

		# Create eligible check-ins for both emp_linked (via biometric Inbox) and emp_unlinked (direct/manual)
		self._insert_inbox_row(
			device_serial=dev_enabled.serial_number,
			device_name=dev_enabled.name,
			pin=emp_linked.attendance_device_id,
			punch_time=datetime(2026, 12, 23, 8, 5, 0),
		)
		self._insert_inbox_row(
			device_serial=dev_enabled.serial_number,
			device_name=dev_enabled.name,
			pin=emp_linked.attendance_device_id,
			punch_time=datetime(2026, 12, 23, 17, 5, 0),
		)
		frappe.db.commit()
		self.assertEqual(inbox.process_inbox_batch(reference_now=ref_now)["processed"], 2)

		for ts in (datetime(2026, 12, 23, 8, 10, 0), datetime(2026, 12, 23, 17, 10, 0)):
			ck = frappe.get_doc(
				{
					"doctype": "Employee Checkin",
					"employee": emp_unlinked.name,
					"time": ts,
				}
			)
			ck.insert(ignore_permissions=True)

		# Pre-existing manual Attendance on Dec 22 for emp_unlinked must remain untouched
		existing_att = frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": emp_unlinked.name,
				"attendance_date": "2026-12-22",
				"status": "Work From Home",
				"shift": unlinked_shift.name,
			}
		)
		existing_att.insert(ignore_permissions=True)
		existing_att.submit()
		frappe.db.commit()

		invoked_shifts: list[str] = []
		orig_process_aa = ShiftType.process_auto_attendance

		def _spy_process_auto_attendance(shift_self, is_manually_triggered=False):
			invoked_shifts.append(shift_self.name)
			return orig_process_aa(shift_self, is_manually_triggered=is_manually_triggered)

		# A. Explicitly supplied UNLINKED shift (and disabled-device shift) -> skipped; process_auto_attendance NEVER called
		with patch.object(ShiftType, "process_auto_attendance", autospec=True, side_effect=_spy_process_auto_attendance):
			res_unlinked = attendance_completion.run_cloud_auto_attendance(
				shift_types=[unlinked_shift.name, disabled_dev_shift.name],
				reference_now=ref_now,
				advance_watermarks_first=True,
			)

		self.assertEqual(res_unlinked["status"], "OK")
		self.assertEqual(res_unlinked["executed_shifts"], 0)
		self.assertEqual(res_unlinked["skipped_shifts"], 2)
		self.assertEqual(invoked_shifts, [])
		by_sh_u = {r["shift_type"]: r for r in res_unlinked["results"]}
		self.assertEqual(by_sh_u[unlinked_shift.name]["status"], "Skipped")
		self.assertEqual(by_sh_u[unlinked_shift.name]["reason"], "NO_LINKED_ENABLED_DEVICES")
		self.assertEqual(by_sh_u[disabled_dev_shift.name]["status"], "Skipped")
		self.assertEqual(by_sh_u[disabled_dev_shift.name]["reason"], "NO_LINKED_ENABLED_DEVICES")
		self.assertEqual(
			frappe.db.count("Attendance", {"employee": emp_unlinked.name, "attendance_date": "2026-12-23"}),
			0,
		)

		# B. Mixed explicitly supplied [linked_shift, unlinked_shift, disabled_dev_shift] -> ONLY linked_shift processed
		invoked_shifts.clear()
		with patch.object(ShiftType, "process_auto_attendance", autospec=True, side_effect=_spy_process_auto_attendance):
			res_mixed = attendance_completion.run_cloud_auto_attendance(
				shift_types=[linked_shift.name, unlinked_shift.name, disabled_dev_shift.name],
				reference_now=ref_now,
				advance_watermarks_first=True,
			)

		self.assertEqual(res_mixed["status"], "OK")
		self.assertEqual(res_mixed["executed_shifts"], 1)
		self.assertEqual(res_mixed["skipped_shifts"], 2)
		self.assertEqual(invoked_shifts, [linked_shift.name])
		by_sh_m = {r["shift_type"]: r for r in res_mixed["results"]}
		self.assertEqual(by_sh_m[linked_shift.name]["status"], "OK")
		self.assertEqual(by_sh_m[linked_shift.name]["reason"], "HRMS_AUTO_ATTENDANCE_EXECUTED")
		self.assertEqual(by_sh_m[linked_shift.name]["checkins_handled"], 2)
		self.assertEqual(by_sh_m[unlinked_shift.name]["status"], "Skipped")
		self.assertEqual(by_sh_m[unlinked_shift.name]["reason"], "NO_LINKED_ENABLED_DEVICES")
		self.assertEqual(by_sh_m[disabled_dev_shift.name]["status"], "Skipped")
		self.assertEqual(by_sh_m[disabled_dev_shift.name]["reason"], "NO_LINKED_ENABLED_DEVICES")

		# Linked employee got Present Attendance; unlinked employee still has 0 Dec 23 Attendance and untouched Dec 22 Attendance
		self.assertEqual(
			frappe.db.count("Attendance", {"employee": emp_linked.name, "attendance_date": "2026-12-23", "status": "Present", "docstatus": 1}),
			1,
		)
		self.assertEqual(
			frappe.db.count("Attendance", {"employee": emp_unlinked.name, "attendance_date": "2026-12-23"}),
			0,
		)
		self.assertEqual(
			frappe.db.get_value("Attendance", existing_att.name, ["status", "docstatus"], as_dict=True),
			{"status": "Work From Home", "docstatus": 1},
		)

		# C. Whitelisted trigger_cloud_auto_attendance enforces the exact same gate for explicit shifts
		invoked_shifts.clear()
		with patch.object(ShiftType, "process_auto_attendance", autospec=True, side_effect=_spy_process_auto_attendance):
			res_api = attendance_completion.trigger_cloud_auto_attendance(
				shift_type=[linked_shift.name, unlinked_shift.name],
				advance_watermarks_first=0,
			)
		self.assertEqual(res_api["executed_shifts"], 1)
		self.assertEqual(res_api["skipped_shifts"], 1)
		self.assertEqual(invoked_shifts, [linked_shift.name])

		# D. Local Branch & disabled config guards still prevent any process_auto_attendance invocation
		invoked_shifts.clear()
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		with patch.object(ShiftType, "process_auto_attendance", autospec=True, side_effect=_spy_process_auto_attendance):
			res_br = attendance_completion.run_cloud_auto_attendance(
				shift_types=[linked_shift.name],
				reference_now=ref_now,
			)
		self.assertEqual(res_br["reason"], "NOT_CLOUD_SERVER")
		self.assertEqual(invoked_shifts, [])

		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD)
		with patch.object(ShiftType, "process_auto_attendance", autospec=True, side_effect=_spy_process_auto_attendance):
			res_dis = attendance_completion.run_cloud_auto_attendance(
				shift_types=[linked_shift.name],
				reference_now=ref_now,
			)
		self.assertEqual(res_dis["reason"], "SYNC_DISABLED")
		self.assertEqual(invoked_shifts, [])

	# ------------------------------------------------------------------
	# Helper for Step 4.2 / 4.3 Synthetic Fixtures
	# ------------------------------------------------------------------
	def _create_shift_assignment(
		self,
		*,
		employee: str,
		shift_type: str,
		start_date: str = "2026-12-20",
		end_date: str | None = "2026-12-30",
		ignore_validate: bool = False,
	) -> Any:
		sa = frappe.get_doc(
			{
				"doctype": "Shift Assignment",
				"employee": employee,
				"shift_type": shift_type,
				"company": self.company,
				"start_date": start_date,
				"end_date": end_date,
				"status": "Active",
			}
		)
		if ignore_validate:
			sa.flags.ignore_validate = True
		sa.insert(ignore_permissions=True)
		if ignore_validate:
			sa.flags.ignore_validate = True
		sa.submit()
		return sa

	# ------------------------------------------------------------------
	# 8. Step 4.2 — Comprehensive Diagnostics, Dedup, Pagination, Asia/Kabul & Zero Manual False Positives
	# ------------------------------------------------------------------
	def test_step42_diagnostics_comprehensive_categories_dedup_pagination_and_no_manual_false_positives(self):
		from hrms.hr.doctype.employee_checkin.employee_checkin import add_comment_in_checkins

		# Base shift (linked to dev_main, clean watermark) + conflicting auto_update_last_sync shift + held shift
		shift_main = self._create_shift(
			"D42_MAIN",
			start_time="08:00:00",
			end_time="17:00:00",
			process_attendance_after="2026-12-20",
			last_sync_of_checkin=datetime(2026, 12, 23, 20, 0, 0),
		)
		shift_amb_a = self._create_shift(
			"D42_AMBA",
			start_time="08:00:00",
			end_time="14:00:00",
			allow_after=90,
		)
		shift_amb_b = self._create_shift(
			"D42_AMBB",
			start_time="15:00:00",
			end_time="21:00:00",
			begin_before=90,
		)
		shift_conflict_cfg = self._create_shift(
			"D42_CFGAUTO",
			auto_update_last_sync=1,
			last_sync_of_checkin=datetime(2026, 12, 22, 18, 0, 0),
		)
		shift_held = self._create_shift(
			"D42_HELD",
			auto_update_last_sync=0,
			last_sync_of_checkin=datetime(2026, 12, 22, 18, 0, 0),
		)

		dev_main = self._create_device(
			"D42M",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 23, 20, 0, 0),
			linked_shifts=[shift_main.name, shift_conflict_cfg.name],
		)
		dev_no_wm = self._create_device(
			"D42H",
			connection_status="Never Connected",
			last_sync_watermark=None,
			linked_shifts=[shift_held.name],
		)

		# Employees covering every diagnostic category + 1 non-biometric employee on shift_main
		emp_late = self._create_employee(pin=f"421{self._run_tag[:3]}", suffix="D42LATE", default_shift=shift_main.name)
		emp_conflict = self._create_employee(pin=f"422{self._run_tag[:3]}", suffix="D42CONF", default_shift=shift_main.name)
		emp_skip_ok = self._create_employee(pin=f"423{self._run_tag[:3]}", suffix="D42SKOK", default_shift=shift_main.name)
		emp_skip_man = self._create_employee(pin=f"424{self._run_tag[:3]}", suffix="D42SKMN", default_shift=shift_main.name)
		emp_missing_sh = self._create_employee(pin=f"425{self._run_tag[:3]}", suffix="D42MSH", default_shift=None)
		emp_offshift = self._create_employee(pin=f"426{self._run_tag[:3]}", suffix="D42OFF", default_shift=None)
		emp_ambig = self._create_employee(pin=f"427{self._run_tag[:3]}", suffix="D42AMB", default_shift=None)
		emp_invalid_sh = self._create_employee(pin=f"428{self._run_tag[:3]}", suffix="D42INV", default_shift=shift_main.name)
		emp_non_bio = self._create_employee(pin="", suffix="D42NOBIO", default_shift=shift_main.name)
		emp_manual = self._create_employee(pin="", suffix="D42MAN", default_shift=None)

		# Ingest punches for all biometric employees via real Cloud Inbox pipeline
		for emp_obj, punch_dt in (
			(emp_late, datetime(2026, 12, 22, 8, 10, 0)),
			(emp_conflict, datetime(2026, 12, 22, 8, 15, 0)),
			(emp_skip_ok, datetime(2026, 12, 22, 8, 20, 0)),
			(emp_skip_man, datetime(2026, 12, 22, 8, 25, 0)),
			(emp_missing_sh, datetime(2026, 12, 22, 8, 30, 0)),
			(emp_offshift, datetime(2026, 12, 22, 8, 35, 0)),
			(emp_ambig, datetime(2026, 12, 22, 14, 30, 0)),
			(emp_invalid_sh, datetime(2026, 12, 22, 8, 40, 0)),
		):
			self._insert_inbox_row(
				device_serial=dev_main.serial_number,
				device_name=dev_main.name,
				pin=emp_obj.attendance_device_id,
				punch_time=punch_dt,
			)
		frappe.db.commit()
		self.assertEqual(inbox.process_inbox_batch(reference_now=datetime(2026, 12, 24, 18, 0, 0))["processed"], 8)

		def _ck_for(emp_name: str) -> str:
			return frappe.db.get_value("Employee Checkin", {"employee": emp_name}, "name")

		ck_late = _ck_for(emp_late.name)
		ck_conflict = _ck_for(emp_conflict.name)
		ck_skip_ok = _ck_for(emp_skip_ok.name)
		ck_skip_man = _ck_for(emp_skip_man.name)
		ck_missing_sh = _ck_for(emp_missing_sh.name)
		ck_offshift = _ck_for(emp_offshift.name)
		ck_ambig = _ck_for(emp_ambig.name)
		ck_invalid_sh = _ck_for(emp_invalid_sh.name)

		# 1. Existing Attendance conflict (pre-run & with skip flag)
		att_conf = frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": emp_conflict.name,
				"attendance_date": "2026-12-22",
				"status": "Absent",
				"shift": shift_main.name,
			}
		)
		att_conf.insert(ignore_permissions=True)
		att_conf.submit()

		# 2. Skipped checkin eligible for requeue (HRMS duplicate comment, no active Attendance left)
		frappe.db.set_value("Employee Checkin", ck_skip_ok, "skip_auto_attendance", 1)
		add_comment_in_checkins(
			[ck_skip_ok],
			"Attendance already marked for employee on 2026-12-22",
		)

		# 3. Skipped checkin requiring manual investigation (manual skip, NO HRMS comment)
		frappe.db.set_value("Employee Checkin", ck_skip_man, "skip_auto_attendance", 1)

		# 4. Missing shift (checkin has no shift/offshift=1, then HR adds default_shift -> unambiguous match)
		frappe.db.set_value("Employee", emp_missing_sh.name, "default_shift", shift_main.name)

		# 5. Ambiguous shift (two overlapping shift windows cover 14:30:00)
		self._create_shift_assignment(employee=emp_ambig.name, shift_type=shift_amb_a.name, ignore_validate=True)
		self._create_shift_assignment(employee=emp_ambig.name, shift_type=shift_amb_b.name, ignore_validate=True)

		# 6. Invalid Shift Type reference
		frappe.db.set_value("Employee Checkin", ck_invalid_sh, "shift", f"NONEXISTENT_SHIFT_{self._run_tag}")

		# 7. Unresolved Inbox rows (Dead Letter + Pending Received + Insufficient Metadata)
		ib_dl = self._insert_inbox_row(
			device_serial=dev_main.serial_number,
			device_name=dev_main.name,
			pin="4291",
			punch_time=datetime(2026, 12, 23, 9, 0, 0),
			status=constants.INBOX_STATUS_DEAD_LETTER,
		)
		ib_rec = self._insert_inbox_row(
			device_serial=dev_main.serial_number,
			device_name=dev_main.name,
			pin="4292",
			punch_time=datetime(2026, 12, 23, 9, 5, 0),
			status=constants.INBOX_STATUS_RECEIVED,
		)
		ib_bad = self._insert_inbox_row(
			device_serial=dev_main.serial_number,
			device_name=dev_main.name,
			pin="4293",
			punch_time=datetime(2026, 12, 23, 9, 10, 0),
			status=constants.INBOX_STATUS_FAILED,
		)
		frappe.db.sql("UPDATE `tabAttendance Sync Inbox` SET `payload_json` = NULL WHERE `name` = %s", (ib_bad.name,))

		# 8. Unresolved Punch Log rows (Pending + Unmapped Employee + Error)
		pl_pend = self._insert_pending_punch_log(
			device=dev_main, pin="4294", punch_time=datetime(2026, 12, 23, 10, 0, 0)
		)
		pl_unmap = self._insert_pending_punch_log(
			device=dev_main, pin="4295", punch_time=datetime(2026, 12, 23, 10, 5, 0)
		)
		frappe.db.set_value("Biometric Punch Log", pl_unmap.name, "status", constants.PUNCH_STATUS_UNMAPPED)
		pl_err = self._insert_pending_punch_log(
			device=dev_main, pin="4296", punch_time=datetime(2026, 12, 23, 10, 10, 0)
		)
		frappe.db.set_value(
			"Biometric Punch Log",
			pl_err.name,
			{"status": constants.PUNCH_STATUS_ERROR, "error_message": "Simulated processing error"},
		)

		# 9. Manual/mobile Employee Checkins (NOT linked from Biometric Punch Log) — MUST produce ZERO false positives!
		ck_manual_off = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp_manual.name,
				"time": datetime(2026, 12, 22, 9, 0, 0),
				"skip_auto_attendance": 1,
			}
		)
		ck_manual_off.insert(ignore_permissions=True)
		ck_manual_conf = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp_conflict.name,
				"time": datetime(2026, 12, 22, 16, 45, 0),
				"skip_auto_attendance": 1,
			}
		)
		ck_manual_conf.insert(ignore_permissions=True)
		frappe.db.commit()

		# Execute read-only diagnostics with UTC-aware reference_now (15:30Z -> 20:00 Asia/Kabul!)
		res = attendance_completion.get_attendance_completion_exceptions(
			branch_id=self.branch_id,
			lookback_days=10,
			limit=200,
			offset=0,
			reference_now=datetime(2026, 12, 24, 15, 30, 0, tzinfo=timezone.utc),
		)
		self.assertEqual(res["status"], "OK")
		self.assertEqual(res["reference_now"], "2026-12-24 20:00:00")
		self.assertEqual(res["timezone"], "Asia/Kabul")

		# Deduplication check: every (entity_doctype, entity_name) must be unique
		keys = [(it["entity_doctype"], it["entity_name"]) for it in res["exceptions"]]
		self.assertEqual(len(keys), len(set(keys)), "Diagnostic entries must never be duplicated")

		by_key = {(it["entity_doctype"], it["entity_name"]): it for it in res["exceptions"]}

		# Assert every biometric diagnostic category
		self.assertEqual(by_key[("Employee Checkin", ck_late)]["category"], "LATE_BIOMETRIC_PUNCH_AWAITING_ATTENDANCE")
		self.assertEqual(by_key[("Employee Checkin", ck_late)]["severity"], "warning")

		self.assertEqual(by_key[("Employee Checkin", ck_conflict)]["category"], "EXISTING_ATTENDANCE_CONFLICT")
		self.assertEqual(by_key[("Employee Checkin", ck_conflict)]["severity"], "error")
		self.assertEqual(by_key[("Employee Checkin", ck_conflict)]["existing_attendance"]["name"], att_conf.name)

		self.assertEqual(by_key[("Employee Checkin", ck_skip_ok)]["category"], "SKIPPED_CHECKIN_ELIGIBLE_FOR_REQUEUE")
		self.assertTrue(by_key[("Employee Checkin", ck_skip_ok)]["auto_recoverable"])

		self.assertEqual(by_key[("Employee Checkin", ck_skip_man)]["category"], "SKIPPED_CHECKIN_MANUAL_INVESTIGATION")
		self.assertEqual(by_key[("Employee Checkin", ck_skip_man)]["severity"], "investigation")
		self.assertFalse(by_key[("Employee Checkin", ck_skip_man)]["auto_recoverable"])

		self.assertEqual(by_key[("Employee Checkin", ck_missing_sh)]["category"], "MISSING_SHIFT_TYPE")
		self.assertTrue(by_key[("Employee Checkin", ck_missing_sh)]["auto_recoverable"])
		self.assertEqual(by_key[("Employee Checkin", ck_missing_sh)]["shift_type"], shift_main.name)

		self.assertEqual(by_key[("Employee Checkin", ck_offshift)]["category"], "OFFSHIFT_UNASSIGNED_CHECKIN")
		self.assertEqual(by_key[("Employee Checkin", ck_offshift)]["severity"], "investigation")

		self.assertEqual(by_key[("Employee Checkin", ck_ambig)]["category"], "AMBIGUOUS_SHIFT_ASSIGNMENT")
		self.assertEqual(by_key[("Employee Checkin", ck_ambig)]["severity"], "investigation")

		self.assertEqual(by_key[("Employee Checkin", ck_invalid_sh)]["category"], "INVALID_SHIFT_TYPE")
		self.assertEqual(by_key[("Employee Checkin", ck_invalid_sh)]["severity"], "error")

		# Unresolved Inbox & Punch Log items
		self.assertEqual(by_key[("Attendance Sync Inbox", ib_dl.name)]["category"], "UNRESOLVED_INBOX_FAILED_OR_DEAD_LETTER")
		self.assertEqual(by_key[("Attendance Sync Inbox", ib_rec.name)]["category"], "UNRESOLVED_INBOX_PENDING_PIPELINE")
		self.assertEqual(by_key[("Attendance Sync Inbox", ib_bad.name)]["category"], "INSUFFICIENT_INBOX_METADATA")
		self.assertEqual(by_key[("Biometric Punch Log", pl_pend.name)]["category"], "PENDING_BIOMETRIC_PUNCH_LOG")
		self.assertEqual(by_key[("Biometric Punch Log", pl_unmap.name)]["category"], "UNMAPPED_BIOMETRIC_EMPLOYEE")
		self.assertEqual(by_key[("Biometric Punch Log", pl_err.name)]["category"], "BIOMETRIC_PUNCH_PROCESSING_ERROR")

		# Shift-level conflict, hold, and authoritative non-biometric employee advisory
		self.assertEqual(by_key[("Shift Type", shift_conflict_cfg.name)]["category"], "HRMS_AUTO_UPDATE_CONFLICT")
		self.assertEqual(by_key[("Shift Type", shift_held.name)]["category"], "SHIFT_WATERMARK_HELD")
		self.assertEqual(
			by_key[("Shift Type Advisory", shift_main.name)]["category"],
			"SHIFT_CONTAINS_NON_BIOMETRIC_EMPLOYEES",
		)
		self.assertEqual(by_key[("Shift Type Advisory", shift_main.name)]["severity"], "warning")

		# ZERO false positives for manual/mobile check-ins!
		self.assertNotIn(("Employee Checkin", ck_manual_off.name), by_key)
		self.assertNotIn(("Employee Checkin", ck_manual_conf.name), by_key)

		# Pagination test
		page1 = attendance_completion.get_attendance_completion_exceptions(
			branch_id=self.branch_id, lookback_days=10, limit=5, offset=0, reference_now=datetime(2026, 12, 24, 20, 0, 0)
		)
		page2 = attendance_completion.get_attendance_completion_exceptions(
			branch_id=self.branch_id, lookback_days=10, limit=5, offset=5, reference_now=datetime(2026, 12, 24, 20, 0, 0)
		)
		self.assertEqual(page1["returned_count"], 5)
		self.assertTrue(page1["has_more"])
		self.assertEqual(page2["returned_count"], 5)
		p1_keys = {(x["entity_doctype"], x["entity_name"]) for x in page1["exceptions"]}
		p2_keys = {(x["entity_doctype"], x["entity_name"]) for x in page2["exceptions"]}
		self.assertEqual(p1_keys & p2_keys, set())

		# Secret redaction & read-only Attendance preservation
		serialized = json.dumps(res)
		self.assertNotIn(self.api_secret, serialized)
		self.assertNotIn(self.api_key, serialized)
		self.assertEqual(
			frappe.db.get_value("Attendance", att_conf.name, ["status", "docstatus"], as_dict=True),
			{"status": "Absent", "docstatus": 1},
		)
		_ = (dev_no_wm, emp_non_bio)

	# ------------------------------------------------------------------
	# 9. Step 4.2 — Cloud/Local Isolation, RBAC & POST Authorization
	# ------------------------------------------------------------------
	def test_step42_isolation_rbac_and_post_authorization(self):
		# Verify POST-only HTTP method restriction on mutating recovery endpoints
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func.get(
				attendance_completion.refresh_unassigned_biometric_checkin_shifts
			),
			["POST"],
		)
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func.get(
				attendance_completion.requeue_skipped_biometric_checkins
			),
			["POST"],
		)
		self.assertIn(
			attendance_completion.get_attendance_completion_exceptions,
			frappe.whitelisted,
		)

		branch_mgr = self._create_user_with_roles("S42BM", ["Branch Manager"])
		hr_mgr = self._create_user_with_roles("S42HR", ["HR Manager"])
		sys_mgr = self._create_user_with_roles("S42SM", ["System Manager"])
		frappe.db.commit()

		# A. Guest & Branch Manager MUST be rejected across all Step 4.2 endpoints
		for user in ("Guest", branch_mgr):
			frappe.set_user(user)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.get_attendance_completion_exceptions(branch_id=self.branch_id)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.refresh_unassigned_biometric_checkin_shifts(branch_id=self.branch_id)
			with self.assertRaises(frappe.PermissionError):
				attendance_completion.requeue_skipped_biometric_checkins(checkin_names=["NONEXISTENT"])

		# B. HR Manager & System Manager are authorized on Cloud HQ
		for user in (hr_mgr, sys_mgr):
			frappe.set_user(user)
			diag = attendance_completion.get_attendance_completion_exceptions(branch_id=self.branch_id)
			self.assertEqual(diag["status"], "OK")
			ref_noop = attendance_completion.refresh_unassigned_biometric_checkin_shifts(branch_id=self.branch_id)
			self.assertEqual(ref_noop["status"], "OK")
			self.assertEqual(ref_noop["actor"], user)
			self.assertIsNone(ref_noop["run_log"])

		# C. Local Branch MUST reject all Step 4.2 endpoints
		frappe.set_user("Administrator")
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.get_attendance_completion_exceptions(branch_id=self.branch_id)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.refresh_unassigned_biometric_checkin_shifts(branch_id=self.branch_id)
		with self.assertRaises(frappe.PermissionError):
			attendance_completion.requeue_skipped_biometric_checkins(checkin_names=["NONEXISTENT"])

		# D. Disabled Cloud HQ rejects mutating recovery helpers (while read-only diagnostics still inspect safely)
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD)
		diag_dis = attendance_completion.get_attendance_completion_exceptions(branch_id=self.branch_id)
		self.assertEqual(diag_dis["status"], "OK")
		self.assertEqual(diag_dis["sync_enabled"], 0)
		with self.assertRaises(frappe.ValidationError):
			attendance_completion.refresh_unassigned_biometric_checkin_shifts(branch_id=self.branch_id)
		with self.assertRaises(frappe.ValidationError):
			attendance_completion.requeue_skipped_biometric_checkins(checkin_names=["NONEXISTENT"])

	# ------------------------------------------------------------------
	# 10. Step 4.2 — refresh_unassigned_biometric_checkin_shifts Recovery, Guards, Locking & Audit
	# ------------------------------------------------------------------
	def test_step42_refresh_unassigned_biometric_checkin_shifts_safe_recovery_guards_and_audit(self):
		shift_main = self._create_shift("R42_MAIN", start_time="08:00:00", end_time="17:00:00")
		shift_amb_a = self._create_shift("R42_AMBA", start_time="08:00:00", end_time="14:00:00", allow_after=90)
		shift_amb_b = self._create_shift("R42_AMBB", start_time="15:00:00", end_time="21:00:00", begin_before=90)

		dev = self._create_device(
			"R42D",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 23, 20, 0, 0),
			linked_shifts=[shift_main.name],
		)

		emp_recover1 = self._create_employee(pin=f"431{self._run_tag[:3]}", suffix="R42OK1", default_shift=None)
		emp_recover2 = self._create_employee(pin=f"432{self._run_tag[:3]}", suffix="R42OK2", default_shift=None)
		emp_ambig = self._create_employee(pin=f"433{self._run_tag[:3]}", suffix="R42AMB", default_shift=None)
		emp_nomatch = self._create_employee(pin=f"434{self._run_tag[:3]}", suffix="R42NOM", default_shift=None)
		emp_valid = self._create_employee(pin=f"435{self._run_tag[:3]}", suffix="R42VAL", default_shift=shift_main.name)

		for emp_obj, dt in (
			(emp_recover1, datetime(2026, 12, 23, 8, 5, 0)),
			(emp_recover2, datetime(2026, 12, 23, 8, 10, 0)),
			(emp_ambig, datetime(2026, 12, 23, 14, 30, 0)),
			(emp_nomatch, datetime(2026, 12, 23, 8, 15, 0)),
			(emp_valid, datetime(2026, 12, 23, 8, 20, 0)),
		):
			self._insert_inbox_row(
				device_serial=dev.serial_number,
				device_name=dev.name,
				pin=emp_obj.attendance_device_id,
				punch_time=dt,
			)
		frappe.db.commit()
		self.assertEqual(inbox.process_inbox_batch(reference_now=datetime(2026, 12, 24, 18, 0, 0))["processed"], 5)

		ck_rec1 = frappe.db.get_value("Employee Checkin", {"employee": emp_recover1.name}, "name")
		ck_rec2 = frappe.db.get_value("Employee Checkin", {"employee": emp_recover2.name}, "name")
		ck_ambig = frappe.db.get_value("Employee Checkin", {"employee": emp_ambig.name}, "name")
		ck_nomatch = frappe.db.get_value("Employee Checkin", {"employee": emp_nomatch.name}, "name")
		ck_valid = frappe.db.get_value("Employee Checkin", {"employee": emp_valid.name}, "name")

		# Manual/mobile unassigned checkin (NOT biometric origin)
		ck_manual = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp_recover1.name,
				"time": datetime(2026, 12, 23, 12, 0, 0),
			}
		)
		ck_manual.insert(ignore_permissions=True)

		# Confirm rec1 & rec2 started unassigned/offshift
		self.assertEqual(frappe.db.get_value("Employee Checkin", ck_rec1, "offshift"), 1)
		self.assertFalse(frappe.db.get_value("Employee Checkin", ck_rec1, "shift"))

		# HR now assigns unambiguous default_shift to emp_recover1 & emp_recover2, and overlapping assignments to emp_ambig
		frappe.db.set_value("Employee", emp_recover1.name, "default_shift", shift_main.name)
		frappe.db.set_value("Employee", emp_recover2.name, "default_shift", shift_main.name)
		self._create_shift_assignment(employee=emp_ambig.name, shift_type=shift_amb_a.name, ignore_validate=True)
		self._create_shift_assignment(employee=emp_ambig.name, shift_type=shift_amb_b.name, ignore_validate=True)
		frappe.db.commit()

		# A. Lock contention check
		with locks.site_redis_lock(attendance_completion.LOCK_CLOUD_SHIFT_REFRESH, timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_lock = attendance_completion.refresh_unassigned_biometric_checkin_shifts(
				checkin_names=[ck_rec1]
			)
			self.assertEqual(res_lock["status"], "Skipped")
			self.assertEqual(res_lock["reason"], "LOCK_CONTENDED")

		# B. Bounded processing (limit=1 recovers only 1 of the 2 unassigned biometric check-ins)
		hr_user = self._create_user_with_roles("R42HR", ["HR Manager"])
		frappe.db.commit()
		frappe.set_user(hr_user)

		res_lim1 = attendance_completion.refresh_unassigned_biometric_checkin_shifts(
			branch_id=self.branch_id,
			limit=1,
			note="HR bounded refresh pass 1",
		)
		self.assertEqual(res_lim1["status"], "OK")
		self.assertEqual(res_lim1["evaluated"], 1)
		self.assertEqual(res_lim1["refreshed"], 1)
		self.assertEqual(res_lim1["actor"], hr_user)
		self.assertIsNotNone(res_lim1["run_log"])

		# C. Explicit mixed batch: ck_rec1 (now valid), ck_rec2 (unassigned), ck_ambig, ck_nomatch, ck_valid, ck_manual
		res_mix = attendance_completion.refresh_unassigned_biometric_checkin_shifts(
			checkin_names=[ck_rec1, ck_rec2, ck_ambig, ck_nomatch, ck_valid, ck_manual.name],
			note="HR mixed refresh pass 2",
		)
		self.assertEqual(res_mix["status"], "OK")
		self.assertEqual(res_mix["refreshed"], 1)
		self.assertEqual(res_mix["skipped"], 5)
		by_ck = {r["employee_checkin"]: r for r in res_mix["results"]}
		self.assertEqual(by_ck[ck_rec1]["reason"], "ALREADY_HAS_VALID_SHIFT")
		self.assertEqual(by_ck[ck_rec2]["reason"], "SHIFT_REFRESHED_FROM_HRMS")
		self.assertEqual(by_ck[ck_ambig]["reason"], "AMBIGUOUS_SHIFT_ASSIGNMENT")
		self.assertEqual(by_ck[ck_nomatch]["reason"], "NO_MATCHING_SHIFT")
		self.assertEqual(by_ck[ck_valid]["reason"], "ALREADY_HAS_VALID_SHIFT")
		self.assertEqual(by_ck[ck_manual.name]["reason"], "NOT_BIOMETRIC_ORIGIN")

		# Verify recovered checkins got HRMS shift & bounds, while ambiguous & manual stayed untouched
		for recovered_ck in (ck_rec1, ck_rec2):
			row = frappe.db.get_value(
				"Employee Checkin", recovered_ck, ["shift", "offshift", "shift_start", "shift_actual_end"], as_dict=True
			)
			self.assertEqual(row["shift"], shift_main.name)
			self.assertEqual(row["offshift"], 0)
			self.assertIsNotNone(row["shift_start"])
			self.assertIsNotNone(row["shift_actual_end"])

		self.assertFalse(frappe.db.get_value("Employee Checkin", ck_ambig, "shift"))
		self.assertEqual(frappe.db.get_value("Employee Checkin", ck_ambig, "offshift"), 1)
		self.assertFalse(frappe.db.get_value("Employee Checkin", ck_manual.name, "shift"))
		self.assertEqual(frappe.db.get_value("Employee Checkin", ck_manual.name, "offshift"), 1)

		# Verify append-only audit entry in Biometric Punch Log.processing_history
		bpl_hist_raw = frappe.db.get_value("Biometric Punch Log", {"employee_checkin": ck_rec2}, "processing_history")
		bpl_hist = json.loads(bpl_hist_raw)
		refresh_events = [e for e in bpl_hist if e.get("event") == "SHIFT_REFRESHED_FROM_HRMS"]
		self.assertEqual(len(refresh_events), 1)
		self.assertEqual(refresh_events[0]["actor"], hr_user)
		self.assertIsNone(refresh_events[0]["before_state"]["shift"])
		self.assertEqual(refresh_events[0]["after_state"]["shift"], shift_main.name)
		self.assertEqual(refresh_events[0]["note"], "HR mixed refresh pass 2")

		# D. Idempotent repeat on already-recovered checkins -> 0 refreshed, NO Run Log created
		res_repeat = attendance_completion.refresh_unassigned_biometric_checkin_shifts(
			checkin_names=[ck_rec1, ck_rec2],
		)
		self.assertEqual(res_repeat["refreshed"], 0)
		self.assertEqual(res_repeat["skipped"], 2)
		self.assertIsNone(res_repeat["run_log"])

	# ------------------------------------------------------------------
	# 11. Step 4.2 — requeue_skipped_biometric_checkins Conflict Guard, Cause Check, Idempotency & Real HRMS E2E
	# ------------------------------------------------------------------
	def test_step42_requeue_skipped_biometric_checkins_conflict_cause_idempotency_and_e2e_hrms(self):
		from hrms.hr.doctype.employee_checkin.employee_checkin import add_comment_in_checkins

		ref_now = datetime(2026, 12, 24, 19, 0, 0)
		shift = self._create_shift(
			"RQ42",
			start_time="08:00:00",
			end_time="17:00:00",
			process_attendance_after="2026-12-23",
			last_sync_of_checkin=datetime(2026, 12, 23, 20, 0, 0),
		)
		dev = self._create_device(
			"RQ42D",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 23, 20, 0, 0),
			linked_shifts=[shift.name],
		)
		emp_dup = self._create_employee(pin=f"441{self._run_tag[:3]}", suffix="RQ42DUP", default_shift=shift.name)
		emp_man_skip = self._create_employee(pin=f"442{self._run_tag[:3]}", suffix="RQ42MAN", default_shift=shift.name)
		emp_other_skip = self._create_employee(pin=f"443{self._run_tag[:3]}", suffix="RQ42OTH", default_shift=shift.name)

		# Pre-existing submitted Absent Attendance on Dec 23 for emp_dup
		absent_att = frappe.get_doc(
			{
				"doctype": "Attendance",
				"employee": emp_dup.name,
				"attendance_date": "2026-12-23",
				"status": "Absent",
				"shift": shift.name,
			}
		)
		absent_att.insert(ignore_permissions=True)
		absent_att.submit()

		# Ingest 2 biometric punches for emp_dup + 1 for emp_man_skip + 1 for emp_other_skip
		for emp_obj, ts in (
			(emp_dup, datetime(2026, 12, 23, 8, 5, 0)),
			(emp_dup, datetime(2026, 12, 23, 17, 5, 0)),
			(emp_man_skip, datetime(2026, 12, 23, 8, 10, 0)),
			(emp_other_skip, datetime(2026, 12, 23, 8, 15, 0)),
		):
			self._insert_inbox_row(
				device_serial=dev.serial_number,
				device_name=dev.name,
				pin=emp_obj.attendance_device_id,
				punch_time=ts,
			)
		frappe.db.commit()
		self.assertEqual(inbox.process_inbox_batch(reference_now=ref_now)["processed"], 4)

		dup_cks = frappe.get_all(
			"Employee Checkin", filters={"employee": emp_dup.name}, pluck="name", order_by="time asc"
		)
		self.assertEqual(len(dup_cks), 2)
		ck_man_skip = frappe.db.get_value("Employee Checkin", {"employee": emp_man_skip.name}, "name")
		ck_other_skip = frappe.db.get_value("Employee Checkin", {"employee": emp_other_skip.name}, "name")

		# Set manual skip (no comment) on ck_man_skip and non-duplicate HRMS skip comment on ck_other_skip
		frappe.db.set_value("Employee Checkin", ck_man_skip, "skip_auto_attendance", 1)
		frappe.db.set_value("Employee Checkin", ck_other_skip, "skip_auto_attendance", 1)
		add_comment_in_checkins([ck_other_skip], "Employee was inactive on attendance date")

		# Manual/mobile skipped checkin
		ck_mobile = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp_man_skip.name,
				"time": datetime(2026, 12, 23, 12, 30, 0),
				"skip_auto_attendance": 1,
			}
		)
		ck_mobile.insert(ignore_permissions=True)
		frappe.db.commit()

		# Step 1: Run real HRMS Auto Attendance -> preserves Absent Attendance & sets skip_auto_attendance=1 + duplicate comment on dup_cks
		aa_initial = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name], reference_now=ref_now, advance_watermarks_first=False
		)
		self.assertEqual(aa_initial["executed_shifts"], 1)
		for ck in dup_cks:
			self.assertEqual(frappe.db.get_value("Employee Checkin", ck, "skip_auto_attendance"), 1)
			self.assertFalse(frappe.db.get_value("Employee Checkin", ck, "attendance"))

		# Step 2: Lock contention check on LOCK_CLOUD_REQUEUE_SKIPPED
		with locks.site_redis_lock(attendance_completion.LOCK_CLOUD_REQUEUE_SKIPPED, timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_lock = attendance_completion.requeue_skipped_biometric_checkins(checkin_names=dup_cks)
			self.assertEqual(res_lock["status"], "Skipped")
			self.assertEqual(res_lock["reason"], "LOCK_CONTENDED")

		# Step 3: While Absent Attendance STILL active -> MUST block (EXISTING_ATTENDANCE_CONFLICT) & leave Attendance untouched!
		# Also verify manual skip, non-duplicate HRMS skip, and manual/mobile checkin are refused!
		res_blocked = attendance_completion.requeue_skipped_biometric_checkins(
			checkin_names=[*dup_cks, ck_man_skip, ck_other_skip, ck_mobile.name],
			note="Attempt before HR cancels Absent",
		)
		self.assertEqual(res_blocked["requeued"], 0)
		self.assertEqual(res_blocked["blocked"], 4)
		self.assertEqual(res_blocked["skipped"], 1)
		self.assertIsNone(res_blocked["run_log"])
		by_res = {r["employee_checkin"]: r for r in res_blocked["results"]}
		for ck in dup_cks:
			self.assertEqual(by_res[ck]["status"], "Blocked")
			self.assertEqual(by_res[ck]["reason"], "EXISTING_ATTENDANCE_CONFLICT")
			self.assertEqual(by_res[ck]["existing_attendance"]["name"], absent_att.name)
			self.assertEqual(frappe.db.get_value("Employee Checkin", ck, "skip_auto_attendance"), 1)
		self.assertEqual(by_res[ck_man_skip]["reason"], "MANUAL_INTERVENTION_REQUIRED")
		self.assertEqual(by_res[ck_man_skip]["skip_cause"], "UNESTABLISHED_OR_MANUAL_SKIP")
		self.assertEqual(by_res[ck_other_skip]["reason"], "MANUAL_INTERVENTION_REQUIRED")
		self.assertEqual(by_res[ck_other_skip]["skip_cause"], "NON_DUPLICATE_HRMS_SKIP_REASON")
		self.assertEqual(by_res[ck_mobile.name]["reason"], "NOT_BIOMETRIC_ORIGIN")
		# Existing Absent Attendance completely untouched
		self.assertEqual(
			frappe.db.get_value("Attendance", absent_att.name, ["status", "docstatus"], as_dict=True),
			{"status": "Absent", "docstatus": 1},
		)

		# Step 4: HR explicitly cancels the conflicting Absent Attendance
		absent_doc = frappe.get_doc("Attendance", absent_att.name)
		absent_doc.cancel()
		frappe.db.commit()

		# Step 5: HR Manager requeues the two eligible biometric checkins
		hr_user = self._create_user_with_roles("RQ42HR", ["HR Manager"])
		frappe.db.commit()
		frappe.set_user(hr_user)

		res_ok = attendance_completion.requeue_skipped_biometric_checkins(
			checkin_names=dup_cks,
			note="Cancelled auto-Absent after USB late punches verified",
		)
		self.assertEqual(res_ok["status"], "OK")
		self.assertEqual(res_ok["requeued"], 2)
		self.assertEqual(res_ok["blocked"], 0)
		self.assertEqual(res_ok["actor"], hr_user)
		self.assertIsNotNone(res_ok["run_log"])

		for ck in dup_cks:
			self.assertEqual(frappe.db.get_value("Employee Checkin", ck, "skip_auto_attendance"), 0)
			hist = json.loads(frappe.db.get_value("Biometric Punch Log", {"employee_checkin": ck}, "processing_history"))
			req_ev = [e for e in hist if e.get("event") == "REQUEUED_FOR_AUTO_ATTENDANCE"]
			self.assertEqual(len(req_ev), 1)
			self.assertEqual(req_ev[0]["actor"], hr_user)
			self.assertEqual(req_ev[0]["skip_cause"], "HRMS_DUPLICATE_ATTENDANCE_SKIP")
			self.assertEqual(req_ev[0]["before_state"]["skip_auto_attendance"], 1)
			self.assertEqual(req_ev[0]["after_state"]["skip_auto_attendance"], 0)
			self.assertEqual(req_ev[0]["note"], "Cancelled auto-Absent after USB late punches verified")
			self.assertTrue(bool(req_ev[0].get("timestamp")))

		# Step 6: Idempotent repeated call -> ALREADY_NOT_SKIPPED, no Run Log, no duplicate history entry
		res_idem = attendance_completion.requeue_skipped_biometric_checkins(checkin_names=dup_cks)
		self.assertEqual(res_idem["requeued"], 0)
		self.assertEqual(res_idem["unchanged"], 2)
		self.assertIsNone(res_idem["run_log"])
		for r in res_idem["results"]:
			self.assertEqual(r["reason"], "ALREADY_NOT_SKIPPED")
		hist_after = json.loads(
			frappe.db.get_value("Biometric Punch Log", {"employee_checkin": dup_cks[0]}, "processing_history")
		)
		self.assertEqual(sum(1 for e in hist_after if e.get("event") == "REQUEUED_FOR_AUTO_ATTENDANCE"), 1)

		# Step 7: Real HRMS Auto Attendance now creates Present Attendance and links both checkins!
		frappe.set_user("Administrator")
		aa_final = attendance_completion.run_cloud_auto_attendance(
			shift_types=[shift.name], reference_now=ref_now, advance_watermarks_first=False
		)
		self.assertEqual(aa_final["executed_shifts"], 1)
		present_atts = frappe.get_all(
			"Attendance",
			filters={"employee": emp_dup.name, "attendance_date": "2026-12-23", "docstatus": 1},
			fields=["name", "status"],
		)
		self.assertEqual(len(present_atts), 1)
		self.assertEqual(present_atts[0]["status"], "Present")
		for ck in dup_cks:
			self.assertEqual(frappe.db.get_value("Employee Checkin", ck, "attendance"), present_atts[0]["name"])

	# ------------------------------------------------------------------
	# 12. Step 4.3 — Scheduled Cloud Tick Monotonic Watermark Advance & Zero HRMS Auto Attendance Calls
	# ------------------------------------------------------------------
	def test_step43_scheduled_cloud_tick_advances_watermark_monotonically_without_hrms_auto_attendance(self):
		from hrms.hr.doctype.shift_type.shift_type import ShiftType

		ref_now = datetime(2026, 12, 24, 20, 0, 0)
		orig_wm = datetime(2026, 12, 21, 18, 0, 0)

		shift_ok = self._create_shift("S43_OK", last_sync_of_checkin=orig_wm)
		shift_auto = self._create_shift("S43_AUTO", auto_update_last_sync=1, last_sync_of_checkin=orig_wm)
		shift_no_wm = self._create_shift("S43_NOWM", last_sync_of_checkin=orig_wm)

		dev_ok = self._create_device(
			"S43OK",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 22, 18, 0, 0),
			linked_shifts=[shift_ok.name],
		)
		self._create_device(
			"S43AU",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 23, 18, 0, 0),
			linked_shifts=[shift_auto.name],
		)
		self._create_device(
			"S43NW",
			connection_status="Never Connected",
			last_sync_watermark=None,
			linked_shifts=[shift_no_wm.name],
		)
		emp = self._create_employee(pin=f"451{self._run_tag[:3]}", suffix="S43E", default_shift=shift_ok.name)

		# Stage 1 inbox event at Dec 23 17:10 so Inbox job advances W_cloud to Dec 23 17:10, then shift_watermarks advances Shift Type!
		self._insert_inbox_row(
			device_serial=dev_ok.serial_number,
			device_name=dev_ok.name,
			pin=emp.attendance_device_id,
			punch_time=datetime(2026, 12, 23, 17, 10, 0),
		)
		frappe.db.commit()

		# CRITICAL: Spy on BOTH HRMS ShiftType.process_auto_attendance AND run_cloud_auto_attendance
		with (
			patch.object(
				ShiftType,
				"process_auto_attendance",
				side_effect=AssertionError("Scheduled Cloud tick MUST NEVER invoke ShiftType.process_auto_attendance"),
			),
			patch.object(
				attendance_completion,
				"run_cloud_auto_attendance",
				side_effect=AssertionError("Scheduled Cloud tick MUST NEVER invoke run_cloud_auto_attendance"),
			),
		):
			tick1 = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(tick1["inbox"]["processed"], 1)
			self.assertEqual(tick1["stale_devices"]["status"], "OK")
			wm1 = tick1["shift_watermarks"]
			self.assertIsNotNone(wm1)
			self.assertGreaterEqual(wm1["advanced"], 1)
			by_sh1 = {r["shift_type"]: r for r in wm1["results"]}
			self.assertEqual(by_sh1[shift_ok.name]["action"], "ADVANCED")
			self.assertEqual(by_sh1[shift_ok.name]["safe_watermark"], "2026-12-23 17:10:00")
			self.assertEqual(by_sh1[shift_auto.name]["action"], "CONFLICT")
			self.assertEqual(by_sh1[shift_auto.name]["reason"], "HRMS_AUTO_UPDATE_CONFLICT")
			self.assertEqual(by_sh1[shift_no_wm.name]["action"], "HELD")
			self.assertEqual(by_sh1[shift_no_wm.name]["reason"], "LINKED_DEVICE_MISSING_WATERMARK")

			# Shift ok advanced to 2026-12-23 17:10:00; conflict & missing-wm shifts stayed at orig_wm; 0 Attendance created
			self.assertEqual(
				constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_ok.name, "last_sync_of_checkin")),
				datetime(2026, 12, 23, 17, 10, 0),
			)
			self.assertEqual(
				constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_auto.name, "last_sync_of_checkin")),
				orig_wm,
			)
			self.assertEqual(
				constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_no_wm.name, "last_sync_of_checkin")),
				orig_wm,
			)
			self.assertEqual(frappe.db.count("Attendance", {"employee": emp.name}), 0)

			# Disable conflicting shift's auto_update_last_sync so repeated tick is pure no-op & creates no extra Run Log
			frappe.db.set_value("Shift Type", shift_auto.name, "enable_auto_attendance", 0)
			frappe.db.commit()

			# Repeated invocation is idempotent (0 advanced, no Run Log)
			tick2 = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(tick2["shift_watermarks"]["advanced"], 0)
			self.assertIsNone(tick2["shift_watermarks"]["run_log"])

			# Dead Letter Inbox row older than W_cloud holds shift_ok monotonically (NEVER moves backwards!)
			frappe.db.set_value("Biometric Device", dev_ok.name, "last_sync_watermark", datetime(2026, 12, 24, 18, 0, 0))
			self._insert_inbox_row(
				device_serial=dev_ok.serial_number,
				device_name=dev_ok.name,
				pin="4599",
				punch_time=datetime(2026, 12, 22, 9, 0, 0),
				status=constants.INBOX_STATUS_DEAD_LETTER,
			)
			frappe.db.commit()

			tick3 = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			by_sh3 = {r["shift_type"]: r for r in tick3["shift_watermarks"]["results"]}
			self.assertEqual(by_sh3[shift_ok.name]["action"], "HELD")
			self.assertEqual(by_sh3[shift_ok.name]["reason"], "HELD_BY_UNPROCESSED_BACKLOG")
			self.assertEqual(
				constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift_ok.name, "last_sync_of_checkin")),
				datetime(2026, 12, 23, 17, 10, 0),
			)

	# ------------------------------------------------------------------
	# 13. Step 4.3 — Scheduler Role Isolation, Disabled Config & auto_advance_shift_last_sync Toggle
	# ------------------------------------------------------------------
	def test_step43_scheduler_role_isolation_disabled_config_and_auto_advance_toggle(self):
		ref_now = datetime(2026, 12, 24, 20, 0, 0)
		orig_wm = datetime(2026, 12, 21, 18, 0, 0)
		shift = self._create_shift("S43_ISO", last_sync_of_checkin=orig_wm)
		self._create_device(
			"S43ISO",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 24, 18, 0, 0),
			linked_shifts=[shift.name],
		)
		frappe.db.commit()

		# A. Local Branch -> fast-exit with ZERO Redis lock calls & ZERO Shift Type changes
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH, auto_advance_shift_last_sync=1)
		with (
			patch.object(sync_scheduler, "site_redis_lock", side_effect=AssertionError("No Redis lock on Local Branch")),
			patch.object(attendance_completion, "site_redis_lock", side_effect=AssertionError("No Redis lock on Local Branch")),
		):
			t_br = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_br["status"], "Skipped")
			self.assertEqual(t_br["reason"], "NOT_CLOUD_SERVER")
			self.assertIsNone(t_br["shift_watermarks"])

			sub_br = sync_scheduler.run_scheduled_cloud_shift_watermark_advance(reference_now=ref_now)
			self.assertEqual(sub_br["status"], "Skipped")
			self.assertEqual(sub_br["reason"], "NOT_CLOUD_SERVER")

		# B. Disabled config -> fast-exit with ZERO Redis lock calls
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD, auto_advance_shift_last_sync=1)
		with (
			patch.object(sync_scheduler, "site_redis_lock", side_effect=AssertionError("No Redis lock when disabled")),
			patch.object(attendance_completion, "site_redis_lock", side_effect=AssertionError("No Redis lock when disabled")),
		):
			t_dis = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_dis["status"], "Skipped")
			self.assertEqual(t_dis["reason"], "SYNC_DISABLED")
			self.assertIsNone(t_dis["shift_watermarks"])

			sub_dis = sync_scheduler.run_scheduled_cloud_shift_watermark_advance(reference_now=ref_now)
			self.assertEqual(sub_dis["status"], "Skipped")
			self.assertEqual(sub_dis["reason"], "SYNC_DISABLED")

		# C. Cloud HQ enabled, auto_advance_shift_last_sync=0 -> inbox/stale run, shift_watermarks skips without touching LOCK_CLOUD_SHIFT_WATERMARK
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, auto_advance_shift_last_sync=0)
		with patch.object(
			attendance_completion,
			"site_redis_lock",
			side_effect=AssertionError("auto_advance_shift_last_sync=0 must fast-exit before watermark Redis lock"),
		):
			t_off = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_off["status"], "OK")
			self.assertEqual(t_off["inbox"]["status"], "OK")
			self.assertEqual(t_off["stale_devices"]["status"], "OK")
			self.assertEqual(t_off["shift_watermarks"]["status"], "Skipped")
			self.assertEqual(t_off["shift_watermarks"]["reason"], "AUTO_ADVANCE_DISABLED")

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			orig_wm,
		)

	# ------------------------------------------------------------------
	# 14. Step 4.3 — Independent Locks, Stale-Lock Recovery, Failure Isolation & hooks.py Integrity
	# ------------------------------------------------------------------
	def test_step43_independent_locks_stale_lock_recovery_failure_isolation_and_hooks_integrity(self):
		ref_now = datetime(2026, 12, 24, 20, 0, 0)
		shift = self._create_shift("S43_LCK", last_sync_of_checkin=datetime(2026, 12, 21, 18, 0, 0))
		dev = self._create_device(
			"S43LCK",
			connection_status="Online",
			last_sync_watermark=datetime(2026, 12, 22, 18, 0, 0),
			linked_shifts=[shift.name],
		)
		frappe.db.commit()

		# A. Independent lock 1: Holding LOCK_CLOUD_INBOX does NOT block shift_watermarks!
		with locks.site_redis_lock(sync_scheduler.LOCK_CLOUD_INBOX, timeout=30, blocking=False) as held_inb:
			self.assertTrue(held_inb)
			t_inb_held = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_inb_held["inbox"]["reason"], "LOCK_CONTENDED")
			self.assertEqual(t_inb_held["stale_devices"]["status"], "OK")
			self.assertEqual(t_inb_held["shift_watermarks"]["status"], "OK")
			self.assertEqual(t_inb_held["shift_watermarks"]["advanced"], 1)

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 22, 18, 0, 0),
		)

		# B. Independent lock 2 + Genuine Stale-Lock TTL Expiry & Token-Verified Release:
		#    1. Active lock holder causes ONLY shift_watermarks to return LOCK_CONTENDED (inbox/stale succeed).
		#    2. Once stale holder's 1s TTL expires in Redis, a fresh scheduled tick re-acquires and advances cleanly.
		#    3. When a second active holder takes the lock and the expired stale holder exits, the stale exit
		#       catches LockNotOwnedError safely and MUST NOT clobber the new owner's lock!
		import time as _time

		frappe.db.set_value("Biometric Device", dev.name, "last_sync_watermark", datetime(2026, 12, 23, 18, 0, 0))
		frappe.db.commit()

		with locks.site_redis_lock(sync_scheduler.LOCK_CLOUD_SHIFT_WATERMARK, timeout=1, blocking=False) as held_wm:
			self.assertTrue(held_wm)
			t_wm_held = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_wm_held["inbox"]["status"], "OK")
			self.assertEqual(t_wm_held["stale_devices"]["status"], "OK")
			self.assertEqual(t_wm_held["shift_watermarks"]["status"], "Skipped")
			self.assertEqual(t_wm_held["shift_watermarks"]["reason"], "LOCK_CONTENDED")

			# Let the 1-second TTL expire naturally while stale holder is still inside its context
			_time.sleep(1.15)

			# Fresh worker acquires the expired lock cleanly and advances the watermark
			t_wm_rec = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_wm_rec["shift_watermarks"]["status"], "OK")
			self.assertEqual(t_wm_rec["shift_watermarks"]["advanced"], 1)

			# Verify stale owner's exit will NOT clobber a new active owner's lock
			new_owner_cm = locks.site_redis_lock(sync_scheduler.LOCK_CLOUD_SHIFT_WATERMARK, timeout=30, blocking=False)
			new_owner_acquired = new_owner_cm.__enter__()
			self.assertTrue(new_owner_acquired)

		try:
			# Even after stale owner exited, new_owner STILL exclusively holds the lock!
			t_still_held = sync_scheduler.run_scheduled_cloud_shift_watermark_advance(reference_now=ref_now)
			self.assertEqual(t_still_held["status"], "Skipped")
			self.assertEqual(t_still_held["reason"], "LOCK_CONTENDED")
		finally:
			new_owner_cm.__exit__(None, None, None)

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 23, 18, 0, 0),
		)

		# C. Failure isolation 1: Inbox failure MUST NOT prevent shift_watermarks from executing!
		frappe.db.set_value("Biometric Device", dev.name, "last_sync_watermark", datetime(2026, 12, 24, 18, 0, 0))
		frappe.db.commit()

		with patch.object(sync_scheduler, "process_inbox_batch", side_effect=RuntimeError("Simulated Inbox Failure")):
			t_inb_err = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_inb_err["status"], "Partial")
			self.assertEqual(t_inb_err["inbox"]["status"], "Failed")
			self.assertEqual(t_inb_err["stale_devices"]["status"], "OK")
			self.assertEqual(t_inb_err["shift_watermarks"]["status"], "OK")
			self.assertEqual(t_inb_err["shift_watermarks"]["advanced"], 1)

		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			datetime(2026, 12, 24, 18, 0, 0),
		)

		# D. Failure isolation 2: Watermark advancement failure MUST NOT interrupt Inbox or stale_devices!
		with patch.object(
			sync_scheduler,
			"advance_shift_watermarks_on_cloud",
			side_effect=RuntimeError(f"Simulated WM Error api_secret={self.api_secret}"),
		):
			t_wm_err = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
			self.assertEqual(t_wm_err["status"], "Partial")
			self.assertEqual(t_wm_err["inbox"]["status"], "OK")
			self.assertEqual(t_wm_err["stale_devices"]["status"], "OK")
			self.assertEqual(t_wm_err["shift_watermarks"]["status"], "Failed")
			self.assertEqual(t_wm_err["shift_watermarks"]["reason"], "SHIFT_WATERMARK_JOB_ERROR")
			self.assertNotIn(self.api_secret, t_wm_err["shift_watermarks"]["error"])

		# E. hooks.py integrity: exact 4 unique biometric scheduler hooks, zero duplicates, zero auto-attendance scheduling
		cron_map = app_hooks.scheduler_events.get("cron", {})
		daily_list = app_hooks.scheduler_events.get("daily", [])
		all_bio_hooks = [
			fn
			for fn_list in [*cron_map.values(), daily_list]
			for fn in fn_list
			if "jahan_kodak.biometric." in fn
		]
		expected_hooks = [
			"jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices",
			"jahan_kodak.biometric.sync_scheduler.scheduled_branch_sync_tick",
			"jahan_kodak.biometric.sync_scheduler.scheduled_cloud_inbox_tick",
			"jahan_kodak.biometric.sync_scheduler.scheduled_log_retention",
		]
		self.assertEqual(len(all_bio_hooks), 4)
		self.assertEqual(len(set(all_bio_hooks)), 4)
		self.assertEqual(set(all_bio_hooks), set(expected_hooks))
		self.assertFalse(any("auto_attendance" in fn for fn in all_bio_hooks))
		self.assertFalse(any("attendance_completion" in fn for fn in all_bio_hooks))


