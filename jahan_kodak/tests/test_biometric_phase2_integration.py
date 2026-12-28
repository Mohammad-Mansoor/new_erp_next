# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 2.4A integration tests for isolated biometric scheduler & Desk UI context API.

Executes strictly on ``development.localhost``. Uses simulated TCP wire servers
and fake adapters; physical ZKTeco K70 compatibility remains UNVERIFIED.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import constants, device_adapter, locks, scheduler, zk_pull
from jahan_kodak.tests.test_biometric_phase2_protocol import (
	SimulatedZKWireServer,
	_make_loopback_zk_importer,
	_pack_att_40b,
)


class TestBiometricPhase2Integration(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_devices: list[str] = []
		self._ref_now = datetime(2026, 12, 22, 10, 0, 0)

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
			"enable_gzip_compression": cfg.enable_gzip_compression,
			"batch_size": cfg.batch_size,
			"http_timeout_seconds": cfg.http_timeout_seconds,
			"max_retry_attempts": cfg.max_retry_attempts,
			"watermark_interval_minutes": cfg.watermark_interval_minutes,
			"default_debounce_minutes": cfg.default_debounce_minutes,
			"max_clock_skew_seconds": cfg.max_clock_skew_seconds,
			"pull_safety_overlap_minutes": cfg.pull_safety_overlap_minutes,
			"flash_capacity_warn_threshold": cfg.flash_capacity_warn_threshold,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
			"auto_advance_shift_last_sync": cfg.auto_advance_shift_last_sync,
			"hmac_replay_window_seconds": cfg.hmac_replay_window_seconds,
			"log_retention_days": cfg.log_retention_days,
		}
		self._orig_api_secret = cfg.get_password("api_secret", raise_exception=False)

		self.company = self._get_test_company()
		self.branch_name = self._create_branch(f"_JK_INT_BR_{self._run_tag}")
		self.branch_id = f"INT_BR_{self._run_tag}"
		self.other_branch_id = f"INT_BR_OTHER_{self._run_tag}"
		self.secret_marker = f"ULTRA_SECRET_{self._run_tag}"
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)

	def tearDown(self):
		frappe.set_user("Administrator")

		for dev_name in self._created_devices:
			scheduler.clear_device_poll_cooldown(dev_name)

		frappe.db.delete("Biometric Punch Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})
		frappe.db.delete("Attendance Sync Run Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})
		frappe.db.delete("Error Log", {"method": ("like", f"%K70-INT-{self._run_tag}%")})

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			elif dt == "User":
				frappe.db.delete("Has Role", {"parent": name, "parenttype": "User"})
			frappe.db.delete(dt, {"name": name})

		cfg = frappe.get_single("Attendance Sync Config")
		for field, val in self._orig_sync_cfg.items():
			cfg.set(field, val)
		if self._orig_api_secret is not None:
			cfg.api_secret = self._orig_api_secret
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

		frappe.set_user(self._orig_user)
		super().tearDown()

	def _track(self, doctype: str, name: str) -> str:
		self._created_docs.append((doctype, name))
		return name

	def _get_test_company(self) -> str:
		company = frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
		if company:
			return company
		any_company = frappe.db.get_value("Company", {}, "name")
		if any_company:
			return any_company
		raise RuntimeError("No Company exists on development.localhost.")

	def _create_branch(self, branch_name: str) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Branch",
				"branch": branch_name,
				"custom_company": self.company,
			}
		).insert(ignore_permissions=True)
		return self._track("Branch", doc.name)

	def _set_config(self, *, enabled: int, server_role: str) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		if server_role == constants.SERVER_ROLE_BRANCH:
			cfg.branch = self.branch_name
			cfg.branch_id = self.branch_id
			cfg.cloud_url = "https://cloud-hq.example.invalid"
			cfg.api_key = f"int_key_{self._run_tag}"
			cfg.api_secret = self.secret_marker
		else:
			cfg.branch = None
			cfg.branch_id = None
			cfg.cloud_url = None
			cfg.api_key = None
		cfg.delivery_mode = constants.DELIVERY_MODE_OUTBOX
		cfg.batch_size = 100
		cfg.http_timeout_seconds = 30
		cfg.max_retry_attempts = 10
		cfg.watermark_interval_minutes = 5
		cfg.default_debounce_minutes = 5
		cfg.max_clock_skew_seconds = 60
		cfg.pull_safety_overlap_minutes = 10
		cfg.flash_capacity_warn_threshold = 64000
		cfg.stale_device_alert_minutes = 120
		cfg.hmac_replay_window_seconds = 300
		cfg.log_retention_days = 90
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str, **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-INT-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"K70INTSN-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.10.230",
			"port": 4370,
			"comm_key": 0,
			"socket_timeout_seconds": 10,
			"poll_interval_minutes": 2,
			"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Biometric Device", doc.name)
		self._created_devices.append(doc.name)
		return doc

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"int_test_{self._run_tag.lower()}_{suffix}@example.invalid"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"IntUser{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		return self._track("User", user.name)

	def _create_shift_type(self, suffix: str = "INT") -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": f"_JK_INT_SHIFT_{self._run_tag}_{suffix}",
				"start_time": "08:00:00",
				"end_time": "17:00:00",
				"begin_check_in_before_shift_start_time": 120,
				"allow_check_out_after_shift_end_time": 120,
				"enable_auto_attendance": 1,
				"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
				"working_hours_calculation_based_on": "First Check-in and Last Check-out",
				"process_attendance_after": "2026-12-01",
			}
		).insert(ignore_permissions=True)
		self._track("Shift Type", doc.name)
		return doc

	def _create_employee(self, *, pin: str, default_shift: str | None = None, suffix: str = "A") -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"IntEmp{suffix}_{self._run_tag}",
				"employee_number": f"INTEMP-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1994-05-10",
				"date_of_joining": "2024-01-01",
				"company": self.company,
				"branch": self.branch_name,
				"status": "Active",
				"attendance_device_id": pin,
				"default_shift": default_shift,
			}
		).insert(ignore_permissions=True)
		self._track("Employee", doc.name)
		return doc

	# ------------------------------------------------------------------
	# 1. Fast-Exit Gates: Disabled Sync & Cloud (HQ) Never Poll LAN
	# ------------------------------------------------------------------
	def test_scheduler_fast_exit_when_disabled_or_cloud_hq(self):
		dev = self._create_device("GATE")

		# Case A: Attendance Sync disabled -> zero enqueues, worker skips
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_BRANCH)
		with patch.object(frappe, "enqueue") as mock_enqueue:
			res_dis = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=True)
		self.assertEqual(res_dis["status"], "Skipped")
		self.assertEqual(res_dis["reason"], "SYNC_DISABLED")
		mock_enqueue.assert_not_called()

		worker_dis = scheduler.run_scheduled_device_pull(dev.name, reference_now=self._ref_now)
		self.assertEqual(worker_dis["outcome_code"], "SYNC_DISABLED")

		# Case B: Cloud (HQ) role -> NEVER initiates local biometric LAN polling
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with patch.object(frappe, "enqueue") as mock_enqueue:
			res_cloud = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=True)
		self.assertEqual(res_cloud["status"], "Skipped")
		self.assertEqual(res_cloud["reason"], "NOT_LOCAL_BRANCH")
		mock_enqueue.assert_not_called()

		worker_cloud = scheduler.run_scheduled_device_pull(dev.name, reference_now=self._ref_now)
		self.assertEqual(worker_cloud["outcome_code"], "NOT_LOCAL_BRANCH")

	# ------------------------------------------------------------------
	# 2. Eligible Device Filtering & Deduplicated RQ Enqueue Contract
	# ------------------------------------------------------------------
	def test_scheduler_filters_disabled_and_other_branch_devices_and_deduplicates_enqueue(self):
		dev_ok = self._create_device("OK", enabled=1, socket_timeout_seconds=25, poll_interval_minutes=2)
		dev_disabled = self._create_device("DIS", enabled=0)
		dev_other = self._create_device("OTHER", enabled=1, branch_id=self.other_branch_id)

		with patch.object(frappe, "enqueue") as mock_enqueue:
			res = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=True)

		self.assertEqual(res["status"], "Success")
		enqueued_names = [item["device"] for item in res["enqueued"]]
		self.assertEqual(enqueued_names, [dev_ok.name])
		self.assertEqual(mock_enqueue.call_count, 1)

		args, kwargs = mock_enqueue.call_args
		self.assertEqual(args[0], "jahan_kodak.biometric.scheduler.run_scheduled_device_pull")
		self.assertEqual(kwargs["queue"], "short")
		self.assertTrue(kwargs["deduplicate"])
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(kwargs["timeout"], 85)  # 25 + 60
		self.assertEqual(kwargs["job_id"], locks.make_site_lock_key(f"scheduled_pull_job::{dev_ok.name}"))
		self.assertEqual(kwargs["device_name"], dev_ok.name)

		# Worker target also enforces device-disabled and branch-mismatch guards independently
		res_dis = scheduler.run_scheduled_device_pull(dev_disabled.name, reference_now=self._ref_now)
		self.assertEqual(res_dis["outcome_code"], "DEVICE_DISABLED")

		res_other = scheduler.run_scheduled_device_pull(dev_other.name, reference_now=self._ref_now)
		self.assertEqual(res_other["outcome_code"], "BRANCH_ID_MISMATCH")

	# ------------------------------------------------------------------
	# 3. Poll Interval Cooldown, Active Lock & Dispatch Lock Contention
	# ------------------------------------------------------------------
	def test_scheduler_respects_poll_interval_cooldown_and_locks(self):
		dev_5m = self._create_device("INT5M", poll_interval_minutes=5)
		dev_dbts = self._create_device("DBTS", poll_interval_minutes=5)
		frappe.db.set_value("Biometric Device", dev_dbts.name, "last_heartbeat_at", self._ref_now - timedelta(minutes=2))

		# Tick 1 at 10:00: dev_5m is DUE; dev_dbts has heartbeat 2m ago (< 5m) -> NOT_DUE_YET
		with patch.object(frappe, "enqueue") as mock_enqueue:
			res1 = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=True)
		self.assertEqual([x["device"] for x in res1["enqueued"]], [dev_5m.name])
		self.assertIn({"device": dev_dbts.name, "reason": "NOT_DUE_YET"}, res1["skipped"])
		self.assertEqual(mock_enqueue.call_count, 1)

		# Tick 2 at 10:02 (2m later): dev_5m still in Redis cooldown even without DB heartbeat
		with patch.object(frappe, "enqueue") as mock_enqueue:
			res2 = scheduler.scheduled_poll_lan_devices(
				reference_now=self._ref_now + timedelta(minutes=2), enqueue=True
			)
		self.assertEqual(res2["enqueued"], [])
		self.assertIn({"device": dev_5m.name, "reason": "COOLDOWN_ACTIVE"}, res2["skipped"])
		mock_enqueue.assert_not_called()

		# Tick 3 at 10:05 (5m later): dev_5m is DUE again, EXCEPT while device_pull lock is held -> ALREADY_RUNNING
		with locks.site_redis_lock(f"device_pull::{dev_5m.name}", timeout=30, blocking=False) as held:
			self.assertTrue(held)
			with patch.object(frappe, "enqueue") as mock_enqueue:
				res3 = scheduler.scheduled_poll_lan_devices(
					reference_now=self._ref_now + timedelta(minutes=5), enqueue=True
				)
		self.assertIn({"device": dev_5m.name, "reason": "ALREADY_RUNNING"}, res3["skipped"])
		self.assertEqual([x["device"] for x in res3["enqueued"]], [dev_dbts.name])

		# Tick 4 while global dispatch lock is held -> DISPATCH_LOCK_CONTENDED
		with locks.site_redis_lock(scheduler.DISPATCH_LOCK_NAME, timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res4 = scheduler.scheduled_poll_lan_devices(
				reference_now=self._ref_now + timedelta(minutes=10), enqueue=True
			)
		self.assertEqual(res4["status"], "Skipped")
		self.assertEqual(res4["reason"], "DISPATCH_LOCK_CONTENDED")

	# ------------------------------------------------------------------
	# 4. Per-Device Failure Isolation & Local Branch Staging Invariant
	# ------------------------------------------------------------------
	def test_scheduler_isolates_failing_device_and_preserves_local_branch_invariant(self):
		shift = self._create_shift_type("ISO")
		emp = self._create_employee(pin=f"61{self._run_tag[:4]}", default_shift=shift.name)
		dev_fail = self._create_device("A_FAIL", ip_address="192.168.10.231")
		dev_ok = self._create_device("B_OK", ip_address="192.168.10.232")

		orig_wm = self._ref_now - timedelta(hours=2)
		frappe.db.set_value("Biometric Device", dev_fail.name, "last_pulled_punch_time", orig_wm)

		before_checkins = frappe.db.count("Employee Checkin", {"employee": emp.name})
		before_attendance = frappe.db.count("Attendance", {"employee": emp.name})

		def _fake_adapter_factory(conn_config: device_adapter.DeviceConnectionConfig):
			if conn_config.ip_address == "192.168.10.231":
				return device_adapter.FakeBiometricDeviceAdapter(
					conn_config,
					identity=device_adapter.DeviceIdentity(serial_number=dev_fail.serial_number),
					fail_on_connect=device_adapter.DeviceNetworkError("Simulated LAN timeout for dev_fail"),
				)
			return device_adapter.FakeBiometricDeviceAdapter(
				conn_config,
				identity=device_adapter.DeviceIdentity(serial_number=dev_ok.serial_number, firmware_version="SIM-2.4A"),
				device_time=self._ref_now,
				records=[
					device_adapter.RawPunchRecord(emp.attendance_device_id, self._ref_now - timedelta(minutes=30), 0, 1, 1),
					device_adapter.RawPunchRecord(emp.attendance_device_id, self._ref_now - timedelta(minutes=5), 1, 1, 2),
				],
			)

		with patch.object(zk_pull, "_build_device_adapter", side_effect=_fake_adapter_factory):
			res = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=False)

		self.assertEqual(res["status"], "Success")
		self.assertEqual(len(res["executed"]), 2)
		by_dev = {item["device"]: item for item in res["executed"]}

		# Failing device stayed Offline with untouched watermark
		self.assertEqual(by_dev[dev_fail.name]["status"], "Failed")
		self.assertEqual(by_dev[dev_fail.name]["watermark_after"], constants.format_punch_time(orig_wm))
		self.assertEqual(frappe.db.get_value("Biometric Device", dev_fail.name, "connection_status"), "Offline")

		# Healthy sibling device succeeded cleanly and staged Pending logs only
		self.assertEqual(by_dev[dev_ok.name]["status"], "Success")
		self.assertEqual(by_dev[dev_ok.name]["records_new"], 2)
		self.assertEqual(frappe.db.get_value("Biometric Device", dev_ok.name, "connection_status"), "Online")
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev_ok.name, "status": "Pending"}), 2)

		# Local Branch MUST NEVER create Employee Checkin or Attendance
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), before_checkins)
		self.assertEqual(frappe.db.count("Attendance", {"employee": emp.name}), before_attendance)

		# Dispatch-level enqueue exception on device 1 must NOT prevent enqueueing device 2
		scheduler.clear_device_poll_cooldown(dev_fail.name)
		scheduler.clear_device_poll_cooldown(dev_ok.name)
		frappe.db.set_value("Biometric Device", dev_ok.name, {"last_heartbeat_at": None, "last_successful_pull_at": None})

		def _flaky_enqueue(*args, **kwargs):
			if kwargs.get("device_name") == dev_fail.name:
				raise RuntimeError("Simulated enqueue broker glitch")

		with patch.object(frappe, "enqueue", side_effect=_flaky_enqueue):
			res_partial = scheduler.scheduled_poll_lan_devices(
				reference_now=self._ref_now + timedelta(minutes=10), enqueue=True
			)
		self.assertEqual(res_partial["status"], "Partial")
		self.assertEqual(len(res_partial["errors"]), 1)
		self.assertEqual(res_partial["errors"][0]["device"], dev_fail.name)
		self.assertEqual([x["device"] for x in res_partial["enqueued"]], [dev_ok.name])

	# ------------------------------------------------------------------
	# 5. Full End-to-End Integration: Scheduler -> zk_pull -> PyZK -> Simulated TCP Wire
	# ------------------------------------------------------------------
	def test_end_to_end_scheduled_pull_over_simulated_zk_tcp_wire_server(self):
		dev = self._create_device("WIRE", poll_interval_minutes=2)
		att_buf = _pack_att_40b(
			[
				(i + 1, str(700 + i), 1, self._ref_now - timedelta(minutes=10 - i), i % 2)
				for i in range(5)
			]
		)

		with SimulatedZKWireServer(
			serial_number=dev.serial_number,
			records_count=5,
			att_buffer=att_buf,
			device_time=self._ref_now,
		) as srv:
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)
			):
				res1 = scheduler.scheduled_poll_lan_devices(reference_now=self._ref_now, enqueue=False)

			self.assertEqual(res1["status"], "Success")
			self.assertEqual(len(res1["executed"]), 1)
			out1 = res1["executed"][0]
			self.assertEqual(out1["status"], "Success")
			self.assertEqual(out1["records_fetched"], 5)
			self.assertEqual(out1["records_new"], 5)
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name, "status": "Pending"}), 5)

			# Second scheduled cycle after 3 minutes with unchanged record count uses Fix C idle fast-path
			# (no redundant buffer download, 1 read_sizes call, skips 4 static metadata queries)
			from zk import const as zk_const

			cmds_before_idle = len(srv.received_commands)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)
			):
				res2 = scheduler.scheduled_poll_lan_devices(
					reference_now=self._ref_now + timedelta(minutes=3), enqueue=False
				)
			out2 = res2["executed"][0]
			self.assertEqual(out2["status"], "Success")
			self.assertEqual(out2["outcome_code"], "PULL_IDLE_NO_NEW_RECORDS")
			self.assertEqual(out2["records_fetched"], 0)
			self.assertEqual(out2["records_new"], 0)
			self.assertFalse(out2["delivery_triggered"])
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 5)
			idle_cmds = srv.received_commands[cmds_before_idle:]
			self.assertEqual(idle_cmds.count(zk_const.CMD_GET_FREE_SIZES), 1)
			self.assertEqual(idle_cmds.count(1503), 0)  # Zero CMD_ATTLOG_RRQ buffer download on idle tick
			self.assertEqual(idle_cmds.count(zk_const.CMD_GET_VERSION), 0)  # Firmware already cached

			# Third cycle after 5 minutes with 1 new punch (Face verify_type=15, Check-Out punch=1):
			# count changes 5 -> 6, so full buffer downloads immediately & stages only the 1 new punch
			att_buf_6 = _pack_att_40b(
				[
					*(
						(i + 1, str(700 + i), 1, self._ref_now - timedelta(minutes=10 - i), i % 2)
						for i in range(5)
					),
					(6, "705", 15, self._ref_now + timedelta(minutes=4), 1),
				]
			)
			srv.records_count = 6
			srv.att_buffer = att_buf_6
			cmds_before_new = len(srv.received_commands)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)
			):
				res3 = scheduler.scheduled_poll_lan_devices(
					reference_now=self._ref_now + timedelta(minutes=5), enqueue=False
				)
			out3 = res3["executed"][0]
			self.assertEqual(out3["status"], "Success")
			self.assertEqual(out3["outcome_code"], "PULL_SUCCESS")
			self.assertEqual(out3["records_fetched"], 6)
			self.assertEqual(out3["records_new"], 1)
			self.assertEqual(out3["records_duplicate"], 5)
			self.assertTrue(out3["delivery_triggered"])
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 6)
			new_cmds = srv.received_commands[cmds_before_new:]
			self.assertEqual(new_cmds.count(zk_const.CMD_GET_FREE_SIZES), 1)  # Single read_sizes() reused!
			self.assertEqual(new_cmds.count(1503), 1)

			# Verify Face auth (verify_type_code=15) & Check-Out (punch_state_code=1) preserved verbatim
			uid_face = constants.compute_punch_uid(dev.serial_number, "705", self._ref_now + timedelta(minutes=4))
			face_log = frappe.get_doc("Biometric Punch Log", uid_face)
			self.assertEqual(face_log.verify_type_code, 15)
			self.assertEqual(face_log.punch_state_code, 1)

			# Fourth cycle 11 minutes after last full pull (past 10m safety sweep) forces full verification even if count unchanged
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)
			):
				res4 = scheduler.scheduled_poll_lan_devices(
					reference_now=self._ref_now + timedelta(minutes=16), enqueue=False
				)
			out4 = res4["executed"][0]
			self.assertEqual(out4["outcome_code"], "PULL_SUCCESS")
			self.assertEqual(out4["records_fetched"], 6)
			self.assertEqual(out4["records_new"], 0)
			# Watermark is 10:04 with 10m overlap -> cutoff 09:54 skips 09:50..09:53 (4) and dedups 09:54 + 10:04 (2)
			self.assertEqual(out4["records_skipped_before_cutoff"], 4)
			self.assertEqual(out4["records_duplicate"], 2)

	# ------------------------------------------------------------------
	# 6. Desk UI Context API: RBAC, Role Separation & Zero Credential Leakage
	# ------------------------------------------------------------------
	def test_ui_context_api_rbac_role_separation_and_zero_credential_leakage(self):
		sys_user = self._create_user_with_roles("sys", ["System Manager"])
		hr_user = self._create_user_with_roles("hr", ["HR Manager"])
		br_user = self._create_user_with_roles("br", ["Branch Manager"])

		# Guest must be rejected
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			scheduler.get_biometric_device_ui_context()

		# Local Branch enabled=1
		frappe.set_user("Administrator")
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)

		for user_email, exp_lan, exp_usb in (
			(sys_user, True, True),
			(hr_user, False, True),
			(br_user, False, False),
		):
			frappe.set_user(user_email)
			ctx = scheduler.get_biometric_device_ui_context()
			self.assertEqual(ctx["server_role"], constants.SERVER_ROLE_BRANCH)
			self.assertTrue(ctx["is_local_branch"])
			self.assertFalse(ctx["is_cloud_hq"])
			self.assertTrue(ctx["sync_enabled"])
			self.assertEqual(ctx["can_manage_lan"], exp_lan)
			self.assertEqual(ctx["can_import_usb"], exp_usb)
			self.assertIn("generic_zk_attlog", ctx["usb_profiles"])

			# Verify ZERO credential or URL leakage
			serialized = json.dumps(ctx)
			for forbidden_key in ("api_key", "api_secret", "cloud_url", "comm_key"):
				self.assertNotIn(forbidden_key, ctx)
			self.assertNotIn(self.secret_marker, serialized)
			self.assertNotIn(f"int_key_{self._run_tag}", serialized)

		# Cloud (HQ): LAN and branch USB actions are disabled even for System Manager & HR Manager
		frappe.set_user("Administrator")
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)

		for user_email in (sys_user, hr_user, br_user):
			frappe.set_user(user_email)
			ctx = scheduler.get_biometric_device_ui_context()
			self.assertTrue(ctx["is_cloud_hq"])
			self.assertFalse(ctx["is_local_branch"])
			self.assertFalse(ctx["can_manage_lan"])
			self.assertFalse(ctx["can_import_usb"])

	# ------------------------------------------------------------------
	# 7. Step 2.4B + Fix B: hooks.py 1-Minute Scheduler Registration & Preservation
	# ------------------------------------------------------------------
	def test_hooks_scheduler_registration_and_existing_hooks_preserved(self):
		from jahan_kodak import hooks

		cron = getattr(hooks, "scheduler_events", {}).get("cron", {})
		self.assertIn("* * * * *", cron)
		self.assertIn("jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices", cron["* * * * *"])
		resolved = frappe.get_attr("jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices")
		self.assertIs(resolved, scheduler.scheduled_poll_lan_devices)

		# Verify existing Jahan Kodak business hooks remain intact
		self.assertIn("POS Invoice", hooks.doc_events)
		self.assertIn("Sales Invoice", hooks.doc_events)
		self.assertIn("Purchase Receipt", hooks.doc_events)
		self.assertIn("CEO Dashboard Access", hooks.doc_events)
		self.assertIn("POS Closing Entry", hooks.override_doctype_class)
		self.assertIn(
			"erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry.get_pos_invoices",
			hooks.override_whitelisted_methods,
		)
		self.assertIn("jahan_kodak.branch_accounting.setup.setup_branch_accounting", hooks.after_migrate)

	# ------------------------------------------------------------------
	# 8. Step 2.4B: Hash-Pinned requirements-biometric.txt & Untouched pyproject.toml
	# ------------------------------------------------------------------
	def test_biometric_requirements_file_hash_pin_and_pyproject_untouched(self):
		from pathlib import Path

		app_pkg_dir = Path(frappe.get_app_path("jahan_kodak"))
		req_file = app_pkg_dir / "biometric" / "requirements-biometric.txt"
		pyproject_file = app_pkg_dir.parent / "pyproject.toml"

		self.assertTrue(req_file.is_file(), f"Missing {req_file}")
		req_text = req_file.read_text(encoding="utf-8")
		self.assertIn("pyzk==0.9", req_text)
		self.assertIn(
			"--hash=sha256:9dcf0d40e0473c752d04d0af389fdd71ce85a0a9609bb8aca562be9171248170",
			req_text,
		)
		self.assertIn("--no-deps", req_text)
		self.assertIn("--no-build-isolation", req_text)
		self.assertIn("--require-hashes", req_text)
		self.assertIn("future", req_text)

		pyproject_text = pyproject_file.read_text(encoding="utf-8")
		self.assertNotIn("pyzk", pyproject_text)
		self.assertNotIn("future", pyproject_text)

	# ------------------------------------------------------------------
	# 9. Fix B & Fix C: 1-Minute Jitter Grace, Immediate Delivery & Fast-Path Safety
	# ------------------------------------------------------------------
	def test_one_minute_jitter_grace_immediate_delivery_and_idle_fast_path_safeguards(self):
		dev = self._create_device("FAST1M", poll_interval_minutes=1)

		# 1. Cron jitter grace: pull completing at 10:00:04 must be DUE at 10:01:00 (56s elapsed >= 45s)
		#    while still protected from double-runs at 10:00:25 (21s elapsed < 45s)
		dev_row = {
			"name": dev.name,
			"poll_interval_minutes": 1,
			"last_heartbeat_at": datetime(2026, 12, 22, 10, 0, 4),
			"last_successful_pull_at": datetime(2026, 12, 22, 10, 0, 4),
		}
		due_early, reason_early = scheduler.is_device_due_for_poll(
			dev_row, reference_now=datetime(2026, 12, 22, 10, 0, 25)
		)
		self.assertFalse(due_early)
		self.assertEqual(reason_early, "NOT_DUE_YET")

		due_next_min, reason_next_min = scheduler.is_device_due_for_poll(
			dev_row, reference_now=datetime(2026, 12, 22, 10, 1, 0)
		)
		self.assertTrue(due_next_min)
		self.assertEqual(reason_next_min, "DUE")

		# Same protection for Redis attempt cooldown stamped at 10:00:02
		scheduler._record_attempt_timestamp(dev.name, datetime(2026, 12, 22, 10, 0, 2), 1)
		due_cd, reason_cd = scheduler.is_device_due_for_poll(
			{"name": dev.name, "poll_interval_minutes": 1},
			reference_now=datetime(2026, 12, 22, 10, 0, 30),
		)
		self.assertFalse(due_cd)
		self.assertEqual(reason_cd, "COOLDOWN_ACTIVE")

		due_cd_ok, reason_cd_ok = scheduler.is_device_due_for_poll(
			{"name": dev.name, "poll_interval_minutes": 1},
			reference_now=datetime(2026, 12, 22, 10, 1, 0),
		)
		self.assertTrue(due_cd_ok)
		self.assertEqual(reason_cd_ok, "DUE")
		scheduler.clear_device_poll_cooldown(dev.name)

		# 2. Immediate Local-to-Cloud delivery enqueue ONLY when records_new > 0
		punch_1 = device_adapter.RawPunchRecord("801", datetime(2026, 12, 22, 9, 59, 0), 0, 1, 1)

		def _make_adapter(records, *, records_cap=50000, records_count=None):
			cap = device_adapter.DeviceCapacity(
				users=10,
				users_cap=3000,
				records=len(records) if records_count is None else records_count,
				records_cap=records_cap,
				fingers=10,
				fingers_cap=3000,
			)
			return device_adapter.FakeBiometricDeviceAdapter(
				device_adapter.build_connection_config(dev),
				identity=device_adapter.DeviceIdentity(serial_number=dev.serial_number, firmware_version="Ver 6.60"),
				capacity=cap,
				device_time=self._ref_now,
				records=records,
			)

		first_adapter = _make_adapter([punch_1])
		with (
			patch.object(zk_pull, "_build_device_adapter", return_value=first_adapter),
			patch.object(frappe, "enqueue") as mock_enqueue,
		):
			res_new = scheduler.run_scheduled_device_pull(dev.name, reference_now=self._ref_now)
		self.assertEqual(res_new["records_new"], 1)
		self.assertTrue(res_new["delivery_triggered"])
		mock_enqueue.assert_called_once()
		self.assertEqual(
			mock_enqueue.call_args.args[0],
			"jahan_kodak.biometric.sync_scheduler.run_scheduled_branch_delivery",
		)
		self.assertEqual(mock_enqueue.call_args.kwargs["queue"], "short")
		self.assertTrue(mock_enqueue.call_args.kwargs["deduplicate"])
		self.assertTrue(mock_enqueue.call_args.kwargs["enqueue_after_commit"])

		# 3. Idle minute (unchanged count=1, within 10m): skips get_attendance_records AND does NOT enqueue delivery
		idle_adapter = _make_adapter([punch_1])
		with (
			patch.object(zk_pull, "_build_device_adapter", return_value=idle_adapter),
			patch.object(frappe, "enqueue") as mock_enqueue,
		):
			res_idle = scheduler.run_scheduled_device_pull(
				dev.name, reference_now=self._ref_now + timedelta(minutes=1)
			)
		self.assertEqual(res_idle["outcome_code"], "PULL_IDLE_NO_NEW_RECORDS")
		self.assertFalse(res_idle["delivery_triggered"])
		self.assertNotIn("get_attendance_records", idle_adapter.method_calls)
		mock_enqueue.assert_not_called()

		# 4. Manual pull_device_punches_now() ALWAYS forces a full buffer download even when count is unchanged
		manual_adapter = _make_adapter([punch_1])
		with (
			patch.object(zk_pull, "_build_device_adapter", return_value=manual_adapter),
			patch.object(frappe, "enqueue") as mock_enqueue,
		):
			res_manual = zk_pull.pull_device_punches_now(dev.name)
		self.assertEqual(res_manual["outcome_code"], "PULL_SUCCESS")
		self.assertIn("get_attendance_records", manual_adapter.method_calls)
		self.assertFalse(res_manual["delivery_triggered"])
		mock_enqueue.assert_not_called()

		# 5. Full flash capacity safeguard: if records == records_cap (100% full ring buffer), NEVER fast-path
		full_cap_adapter = _make_adapter([punch_1], records_cap=1, records_count=1)
		with (
			patch.object(zk_pull, "_build_device_adapter", return_value=full_cap_adapter),
			patch.object(frappe, "enqueue"),
		):
			res_full = scheduler.run_scheduled_device_pull(
				dev.name, reference_now=self._ref_now + timedelta(minutes=2)
			)
		self.assertEqual(res_full["outcome_code"], "PULL_SUCCESS")
		self.assertIn("get_attendance_records", full_cap_adapter.method_calls)


class TestBiometricDeviceDeskJS(FrappeTestCase):
	"""Focused DB-free JS regression tests for biometric_device.js refresh race handling."""

	def _run_biometric_device_js_harness(self, scenario_js: str) -> dict:
		import subprocess
		from pathlib import Path

		js_path = (
			Path(frappe.get_app_path("jahan_kodak"))
			/ "jahan_kodak"
			/ "doctype"
			/ "biometric_device"
			/ "biometric_device.js"
		)
		driver = f"""
const fs = require("node:fs");
const vm = require("node:vm");

const src = fs.readFileSync({json.dumps(str(js_path))}, "utf8");
const handlers = {{}};
const pendingCalls = [];

function createMockFrm(doc, isNew = false) {{
	const frm = {{
		doc: {{ ...doc }},
		_isNew: Boolean(isNew),
		intros: [],
		buttons: [],
		addCalls: 0,
		removeCalls: 0,
		clearCalls: 0,
		is_new() {{ return Boolean(this._isNew); }},
		set_intro(msg, color) {{
			if (msg == null) {{
				this.intros = [];
				return;
			}}
			this.intros.push({{ msg, color: color || null }});
		}},
		add_custom_button(label, fn, group) {{
			this.addCalls += 1;
			this.buttons.push({{ label, group: group || null }});
		}},
		remove_custom_button(label, group) {{
			this.removeCalls += 1;
			this.buttons = this.buttons.filter((b) => !(b.label === label && b.group === (group || null)));
		}},
		clear_custom_buttons() {{
			this.clearCalls += 1;
			this.buttons = [];
		}},
		reload_doc() {{}},
	}};
	return frm;
}}

const sandbox = {{
	__: (s, args) => {{
		if (!Array.isArray(args)) return String(s);
		return String(s).replace(/\\{{(\\d+)\\}}/g, (_, idx) => String(args[Number(idx)] ?? ""));
	}},
	cint: (v) => {{
		const n = parseInt(v, 10);
		return Number.isNaN(n) ? 0 : n;
	}},
	frappe: {{
		utils: {{
			escape_html: (v) => String(v ?? ""),
		}},
		ui: {{
			form: {{
				on(doctype, map) {{
					handlers[doctype] = map;
				}},
			}},
		}},
		call(opts) {{
			pendingCalls.push(opts);
		}},
		msgprint() {{}},
	}},
}};

vm.runInNewContext(src, sandbox, {{ filename: "biometric_device.js" }});
const refresh = handlers["Biometric Device"].refresh;
const result = (() => {{
{scenario_js}
}})();
process.stdout.write(JSON.stringify(result));
"""
		proc = subprocess.run(
			["node", "-e", driver],
			capture_output=True,
			text=True,
			check=False,
			timeout=15,
		)
		self.assertEqual(
			proc.returncode,
			0,
			f"Node harness failed (rc={proc.returncode}): stderr={proc.stderr}",
		)
		return json.loads(proc.stdout)

	def test_overlapping_async_refresh_callbacks_prevent_stale_and_duplicate_actions(self):
		scenario = """
const localSysCtx = {
	server_role: "Local Branch",
	is_local_branch: true,
	is_cloud_hq: false,
	sync_enabled: true,
	can_manage_lan: true,
	can_import_usb: true,
	is_hr_manager: false,
	usb_profiles: ["generic_zk_attlog"],
};
const cloudCtx = {
	server_role: "Cloud (HQ)",
	is_local_branch: false,
	is_cloud_hq: true,
	sync_enabled: true,
	can_manage_lan: false,
	can_import_usb: false,
	is_hr_manager: false,
	usb_profiles: ["generic_zk_attlog"],
};

// 1. Overlapping refresh #1 and #2 on same device, resolved IN ORDER (#1 stale, then #2 latest)
const frmInOrder = createMockFrm({ name: "DEV-001", connection_status: "Online" }, false);
refresh(frmInOrder);
refresh(frmInOrder);
const call1 = pendingCalls.shift();
const call2 = pendingCalls.shift();
call1.callback({ message: localSysCtx });
const afterStaleFirst = { buttons: [...frmInOrder.buttons], addCalls: frmInOrder.addCalls };
call2.callback({ message: localSysCtx });
const afterLatestSecond = { buttons: [...frmInOrder.buttons], addCalls: frmInOrder.addCalls };

// 2. Overlapping refresh #1 (Local Branch) and #2 (Cloud HQ), resolved OUT OF ORDER (#2 first, then stale #1 late)
const frmRoleRace = createMockFrm({ name: "DEV-001", connection_status: "Online" }, false);
refresh(frmRoleRace);
refresh(frmRoleRace);
const roleCall1 = pendingCalls.shift();
const roleCall2 = pendingCalls.shift();
roleCall2.callback({ message: cloudCtx });
const afterCloudWinner = { buttons: [...frmRoleRace.buttons], intros: [...frmRoleRace.intros] };
roleCall1.callback({ message: localSysCtx });
const afterStaleLocalLate = { buttons: [...frmRoleRace.buttons], intros: [...frmRoleRace.intros] };

// 3. Overlapping refresh #1 and #2 (both Local Branch), resolved OUT OF ORDER (#2 first, then stale #1 late)
const frmOutOfOrder = createMockFrm({ name: "DEV-001", connection_status: "Online" }, false);
refresh(frmOutOfOrder);
refresh(frmOutOfOrder);
const ooCall1 = pendingCalls.shift();
const ooCall2 = pendingCalls.shift();
ooCall2.callback({ message: localSysCtx });
const afterWinnerFirst = { buttons: [...frmOutOfOrder.buttons], addCalls: frmOutOfOrder.addCalls };
ooCall1.callback({ message: localSysCtx });
const afterStaleLate = { buttons: [...frmOutOfOrder.buttons], addCalls: frmOutOfOrder.addCalls };

return {
	calledMethods: [call1.method, call2.method, roleCall1.method, roleCall2.method],
	afterStaleFirst,
	afterLatestSecond,
	afterCloudWinner,
	afterStaleLocalLate,
	afterWinnerFirst,
	afterStaleLate,
};
"""
		res = self._run_biometric_device_js_harness(scenario)

		expected_sys_buttons = [
			{"label": "Test Connection", "group": "LAN Device"},
			{"label": "Pull Punches Now", "group": "LAN Device"},
			{"label": "Audit Enrolled Users", "group": "LAN Device"},
			{"label": "Import USB Attendance File", "group": "USB Fallback"},
		]

		# Existing API endpoint contract untouched
		self.assertEqual(
			set(res["calledMethods"]),
			{"jahan_kodak.biometric.scheduler.get_biometric_device_ui_context"},
		)

		# Case 1: Stale #1 ignored; latest #2 registers exact 4 unique actions once
		self.assertEqual(res["afterStaleFirst"]["buttons"], [])
		self.assertEqual(res["afterStaleFirst"]["addCalls"], 0)
		self.assertEqual(res["afterLatestSecond"]["buttons"], expected_sys_buttons)
		self.assertEqual(res["afterLatestSecond"]["addCalls"], 4)

		# Case 2: Out-of-order stale Local Branch callback cannot overwrite Cloud HQ or inject LAN buttons
		self.assertEqual(res["afterCloudWinner"]["buttons"], [])
		self.assertEqual(len(res["afterCloudWinner"]["intros"]), 1)
		self.assertIn("Cloud (HQ) mode:", res["afterCloudWinner"]["intros"][0]["msg"])
		self.assertEqual(res["afterStaleLocalLate"], res["afterCloudWinner"])

		# Case 3: Out-of-order stale Local Branch callback cannot duplicate already-registered buttons
		self.assertEqual(res["afterWinnerFirst"]["buttons"], expected_sys_buttons)
		self.assertEqual(res["afterWinnerFirst"]["addCalls"], 4)
		self.assertEqual(res["afterStaleLate"], res["afterWinnerFirst"])

	def test_repeated_refresh_unsaved_guard_doc_switch_and_role_visibility(self):
		scenario = """
const localSysCtx = {
	server_role: "Local Branch",
	is_local_branch: true,
	is_cloud_hq: false,
	sync_enabled: true,
	can_manage_lan: true,
	can_import_usb: true,
	is_hr_manager: false,
	usb_profiles: ["generic_zk_attlog"],
};
const localHrCtx = {
	server_role: "Local Branch",
	is_local_branch: true,
	is_cloud_hq: false,
	sync_enabled: true,
	can_manage_lan: false,
	can_import_usb: true,
	is_hr_manager: true,
	usb_profiles: ["generic_zk_attlog"],
};
const localBranchMgrCtx = {
	server_role: "Local Branch",
	is_local_branch: true,
	is_cloud_hq: false,
	sync_enabled: true,
	can_manage_lan: false,
	can_import_usb: false,
	is_hr_manager: false,
	usb_profiles: ["generic_zk_attlog"],
};

// 1. Sequential repeated refreshes without external clear_custom_buttons() must not duplicate buttons/banners
//    and must preserve any unrelated custom button on the form.
const frmRepeat = createMockFrm(
	{
		name: "DEV-002",
		connection_status: "Offline",
		last_error: "Timeout",
		device_log_count: 68000,
		device_log_capacity: 80000,
	},
	false
);
frmRepeat.add_custom_button("Unrelated Action", () => {}, "Other Group");
refresh(frmRepeat);
pendingCalls.shift().callback({ message: localSysCtx });
refresh(frmRepeat);
pendingCalls.shift().callback({ message: localSysCtx });
const afterRepeat = { buttons: [...frmRepeat.buttons], intros: [...frmRepeat.intros] };

// 2. Saved device refresh in-flight -> transition to New unsaved doc -> late callback must be ignored
const frmToNew = createMockFrm({ name: "DEV-003", connection_status: "Online" }, false);
refresh(frmToNew);
const savedInFlight = pendingCalls.shift();
frmToNew._isNew = true;
frmToNew.doc = { name: "new-biometric-device-1" };
refresh(frmToNew);
const callsAfterNewRefresh = pendingCalls.length;
savedInFlight.callback({ message: localSysCtx });
const afterTransitionToNew = {
	buttons: [...frmToNew.buttons],
	intros: [...frmToNew.intros],
	callsAfterNewRefresh,
};

// 3. Saved DEV-A refresh in-flight -> switch to DEV-B -> stale DEV-A callback rejected
const frmSwitch = createMockFrm({ name: "DEV-A", connection_status: "Online" }, false);
refresh(frmSwitch);
const callDevA = pendingCalls.shift();
frmSwitch.doc = { name: "DEV-B", connection_status: "Online" };
refresh(frmSwitch);
const callDevB = pendingCalls.shift();
callDevB.callback({ message: localHrCtx });
callDevA.callback({ message: localSysCtx });
const afterDocSwitch = { buttons: [...frmSwitch.buttons] };

// 4. Role visibility: HR Manager (USB only) and Branch Manager (read-only / 0 actions)
const frmHr = createMockFrm({ name: "DEV-HR", connection_status: "Online" }, false);
refresh(frmHr);
pendingCalls.shift().callback({ message: localHrCtx });

const frmBr = createMockFrm({ name: "DEV-BR", connection_status: "Online" }, false);
refresh(frmBr);
pendingCalls.shift().callback({ message: localBranchMgrCtx });

return {
	afterRepeat,
	afterTransitionToNew,
	afterDocSwitch,
	hrButtons: frmHr.buttons,
	branchMgrButtons: frmBr.buttons,
};
"""
		res = self._run_biometric_device_js_harness(scenario)

		# 1. No duplicate biometric buttons or status banners; unrelated custom button preserved
		self.assertEqual(
			res["afterRepeat"]["buttons"],
			[
				{"label": "Unrelated Action", "group": "Other Group"},
				{"label": "Test Connection", "group": "LAN Device"},
				{"label": "Pull Punches Now", "group": "LAN Device"},
				{"label": "Audit Enrolled Users", "group": "LAN Device"},
				{"label": "Import USB Attendance File", "group": "USB Fallback"},
			],
		)
		self.assertEqual(len(res["afterRepeat"]["intros"]), 2)
		self.assertIn("Device is Offline", res["afterRepeat"]["intros"][0]["msg"])
		self.assertIn("85%", res["afterRepeat"]["intros"][1]["msg"])

		# 2. Unsaved document emits no RPC and rejects late saved-doc callbacks
		self.assertEqual(res["afterTransitionToNew"]["callsAfterNewRefresh"], 0)
		self.assertEqual(res["afterTransitionToNew"]["buttons"], [])
		self.assertEqual(res["afterTransitionToNew"]["intros"], [])

		# 3. Stale DEV-A System Manager response cannot leak LAN buttons onto DEV-B HR view
		self.assertEqual(
			res["afterDocSwitch"]["buttons"],
			[{"label": "Import USB Attendance File", "group": "USB Fallback"}],
		)

		# 4. Role-based visibility intact
		self.assertEqual(
			res["hrButtons"],
			[{"label": "Import USB Attendance File", "group": "USB Fallback"}],
		)
		self.assertEqual(res["branchMgrButtons"], [])


