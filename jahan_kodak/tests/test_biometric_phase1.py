# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import gzip
import json
import secrets
import time
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
import frappe.client
import pymysql
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import auth, constants, locks, processor


class TestBiometricPhase1(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_redis_keys: list[str] = []
		self._committed_in_test = False

		# Snapshot Attendance Sync Config and HR Settings before mutating in tests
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
		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")

		self.company = self._get_or_create_test_company()
		self.branch_name = self._create_test_branch(f"_JK_BIO_BR_{self._run_tag}")
		self.branch_id = f"BIO_BR_{self._run_tag}"
		self.other_branch_id = f"BIO_BR_OTHER_{self._run_tag}"
		self.api_key = f"key_{self._run_tag}"
		self.api_secret = f"super_secret_{self._run_tag}_xyz"

		self._create_cloud_branch_master(self.branch_id, self.api_key, self.api_secret, is_active=1)
		self._create_cloud_branch_master(
			self.other_branch_id, f"key_other_{self._run_tag}", f"secret_other_{self._run_tag}", is_active=1
		)
		self._set_cloud_config(enabled=1, debounce_minutes=5, replay_window=300)

	def tearDown(self):
		frappe.set_user("Administrator")

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			elif dt == "User":
				frappe.db.delete("Has Role", {"parent": name, "parenttype": "User"})
			frappe.db.delete(dt, {"name": name})

		for key in self._created_redis_keys:
			frappe.cache.delete(key)

		# Restore Attendance Sync Config
		cfg = frappe.get_single("Attendance Sync Config")
		for field, val in self._orig_sync_cfg.items():
			cfg.set(field, val)
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", self._orig_geo or 0)
		if self._committed_in_test:
			frappe.db.commit()
		frappe.set_user(self._orig_user)
		super().tearDown()

	def _track(self, doctype: str, name: str) -> str:
		self._created_docs.append((doctype, name))
		return name

	def _get_or_create_test_company(self) -> str:
		existing = frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
		if existing:
			return existing
		any_company = frappe.db.get_value("Company", {}, "name")
		if any_company:
			return any_company
		raise RuntimeError("No Company exists on test site.")

	def _create_test_branch(self, branch_name: str) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Branch",
				"branch": branch_name,
				"custom_company": self.company,
			}
		).insert(ignore_permissions=True)
		return self._track("Branch", doc.name)

	def _create_cloud_branch_master(
		self, branch_id: str, api_key: str, api_secret: str, is_active: int = 1
	) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Cloud Branch Master",
				"branch_id": branch_id,
				"api_key": api_key,
				"api_secret": api_secret,
				"is_active": is_active,
			}
		).insert(ignore_permissions=True)
		return self._track("Cloud Branch Master", doc.name)

	def _set_cloud_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_CLOUD,
		debounce_minutes: int = 5,
		replay_window: int = 300,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.default_debounce_minutes = debounce_minutes
		cfg.hmac_replay_window_seconds = replay_window
		cfg.batch_size = 100
		cfg.http_timeout_seconds = 30
		cfg.max_retry_attempts = 10
		cfg.watermark_interval_minutes = 5
		cfg.max_clock_skew_seconds = 60
		cfg.pull_safety_overlap_minutes = 10
		cfg.flash_capacity_warn_threshold = 64000
		cfg.stale_device_alert_minutes = 120
		cfg.log_retention_days = 90
		cfg.flags.ignore_validate = server_role != constants.SERVER_ROLE_CLOUD
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K40-{self._run_tag}-{suffix}",
			"device_model": "ZKTeco K40",
			"serial_number": f"SN-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.10.201",
			"port": 4370,
			"comm_key": 0,
			"socket_timeout_seconds": 30,
			"poll_interval_minutes": 2,
			"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Biometric Device", doc.name)
		return doc

	def _create_shift_type(self, suffix: str = "ALT", **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Shift Type",
			"name": f"_JK_BIO_SHIFT_{self._run_tag}_{suffix}",
			"start_time": "08:00:00",
			"end_time": "17:00:00",
			"begin_check_in_before_shift_start_time": 120,
			"allow_check_out_after_shift_end_time": 120,
			"enable_auto_attendance": 1,
			"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
			"working_hours_calculation_based_on": "First Check-in and Last Check-out",
			"process_attendance_after": "2026-12-01",
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Shift Type", doc.name)
		return doc

	def _create_employee(
		self,
		*,
		pin: str | None = None,
		status: str = "Active",
		default_shift: str | None = None,
		suffix: str = "A",
	) -> frappe.model.document.Document:
		data = {
			"doctype": "Employee",
			"first_name": f"BioTest{suffix}_{self._run_tag}",
			"employee_number": f"EMP-{self._run_tag}-{suffix}",
			"gender": "Male",
			"date_of_birth": "1995-01-15",
			"date_of_joining": "2025-01-01",
			"company": self.company,
			"branch": self.branch_name,
			"status": "Active",
		}
		if pin is not None:
			data["attendance_device_id"] = pin
		if default_shift:
			data["default_shift"] = default_shift
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Employee", doc.name)
		if status != "Active":
			updates = {"status": status}
			if status == "Left":
				updates["relieving_date"] = "2026-06-01"
			frappe.db.set_value("Employee", doc.name, updates)
			doc.reload()
		return doc

	# ------------------------------------------------------------------
	# 1. DocType Schema, Validation, Immutability & Append-Only History
	# ------------------------------------------------------------------
	def test_biometric_device_strict_ip_and_field_validation(self):
		# Reject shell injection attempt in IP address (pyzk security mitigation)
		with self.assertRaises(frappe.ValidationError):
			self._create_device("BADIP1", ip_address="192.168.1.201; rm -rf /")

		# Reject hostnames / non-IP strings
		with self.assertRaises(frappe.ValidationError):
			self._create_device("BADIP2", ip_address="zkteco-k40.local")

		# Reject invalid port and inverted PIN range
		with self.assertRaises(frappe.ValidationError):
			self._create_device("BADPORT", port=70000)

		with self.assertRaises(frappe.ValidationError):
			self._create_device("BADPIN", pin_range_start=2000, pin_range_end=1000)

		# Valid IPv4 and linked shifts succeed; duplicate shift rejected
		shift = self._create_shift_type("DEV")
		dev = self._create_device(
			"GOOD",
			ip_address=" 192.168.10.205 ",
			pin_range_start=1000,
			pin_range_end=1999,
			linked_shifts=[{"shift_type": shift.name}],
		)
		self.assertEqual(dev.ip_address, "192.168.10.205")

		dev.append("linked_shifts", {"shift_type": shift.name})
		with self.assertRaises(frappe.ValidationError):
			dev.save(ignore_permissions=True)

	def test_attendance_sync_config_bounds_validation(self):
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.server_role = constants.SERVER_ROLE_CLOUD
		cfg.hmac_replay_window_seconds = 5  # below minimum 30s
		with self.assertRaises(frappe.ValidationError):
			cfg.save(ignore_permissions=True)

		cfg.hmac_replay_window_seconds = 300
		cfg.server_role = constants.SERVER_ROLE_BRANCH
		cfg.enabled = 1
		cfg.cloud_url = "ftp://invalid.example.com"
		with self.assertRaises(frappe.ValidationError):
			cfg.save(ignore_permissions=True)

	def test_punch_log_immutability_and_append_only_processing_history(self):
		dev = self._create_device("IMM")
		pin = f"91{self._run_tag[:4]}"
		punch_time = datetime(2026, 12, 20, 8, 5, 0)
		uid = constants.compute_punch_uid(dev.serial_number, pin, punch_time)

		initial_hist = constants.append_processing_history(
			None, {"actor": "Administrator", "to_status": "Pending", "outcome_code": "INIT"}
		)
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": uid,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": punch_time,
				"punch_state_code": 0,
				"verify_type_code": 1,
				"source_channel": "Branch Sync",
				"status": "Pending",
				"raw_payload": '{"raw":1}',
				"processing_history": initial_hist,
			}
		).insert(ignore_permissions=True)
		self._track("Biometric Punch Log", doc.name)

		# Mutating original punch_time must fail
		doc.punch_time = datetime(2026, 12, 20, 9, 0, 0)
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		doc.reload()

		# Mutating raw_payload must fail
		doc.raw_payload = '{"raw":2}'
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		doc.reload()

		# Mutating source_channel must fail
		doc.source_channel = "USB Import"
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		doc.reload()

		# Overwriting / deleting prior processing_history entry must fail
		doc.processing_history = json.dumps([{"actor": "Tampered", "outcome_code": "FAKE"}])
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)
		doc.reload()

		# Appending a new entry while keeping prior entry verbatim must succeed
		doc.processing_history = constants.append_processing_history(
			doc.processing_history, {"actor": "Administrator", "to_status": "Unmapped Employee"}
		)
		doc.status = "Unmapped Employee"
		doc.save(ignore_permissions=True)
		self.assertEqual(len(json.loads(doc.processing_history)), 2)

	# ------------------------------------------------------------------
	# 2. Site-Scoped Redis Locks & Fenced DB Lease Recovery
	# ------------------------------------------------------------------
	def test_site_scoped_redis_lock_and_db_lease_recovery(self):
		lock_name = f"test_lock_{self._run_tag}"
		full_key = locks.make_site_lock_key(lock_name)
		self.assertIn("attendance_sync::lock::", full_key)

		with locks.site_redis_lock(lock_name, timeout=30, blocking=False) as acquired1:
			self.assertTrue(acquired1)
			with locks.site_redis_lock(lock_name, timeout=30, blocking=False) as acquired2:
				self.assertFalse(acquired2)

		# Lock must be released cleanly after exiting context
		with locks.site_redis_lock(lock_name, timeout=30, blocking=False) as acquired3:
			self.assertTrue(acquired3)

		# DB lease claim, fenced completion, and expired-lease reclaim
		dev = self._create_device("LEASE")
		now = datetime(2026, 12, 20, 10, 0, 0)
		ev1 = f"BIO-LEASE1-{self._run_tag}"
		ev2 = f"BIO-LEASE2-{self._run_tag}"

		for ev, status, expires in (
			(ev1, "Pending", None),
			(ev2, "Sending", now - timedelta(minutes=5)),  # expired lease
		):
			doc = frappe.get_doc(
				{
					"doctype": "Attendance Sync Outbox",
					"event_id": ev,
					"branch_id": self.branch_id,
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"punch_time": now,
					"status": status,
					"locked_by": "crashed-worker" if expires else None,
					"claim_token": "oldtok" if expires else None,
					"lease_expires_at": expires,
					"payload_hash": "a" * 64,
				}
			).insert(ignore_permissions=True)
			self._track("Attendance Sync Outbox", doc.name)

		reclaimed = locks.reclaim_expired_leases(
			"Attendance Sync Outbox", locked_status="Sending", reset_status="Retry", now_dt=now
		)
		self.assertGreaterEqual(reclaimed, 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", ev2, "status"), "Retry")

		claim_token, claimed = locks.claim_batch_with_lease(
			"Attendance Sync Outbox",
			eligible_statuses=("Pending", "Retry"),
			locked_status="Sending",
			worker_id="worker-1",
			lease_seconds=120,
			limit=10,
			now_dt=now,
		)
		self.assertIn(ev1, claimed)
		self.assertIn(ev2, claimed)

		# Stale claim token must be rejected by fenced update
		self.assertFalse(
			locks.complete_leased_row(
				"Attendance Sync Outbox",
				name=ev1,
				claim_token="wrong-token",
				expected_locked_status="Sending",
				new_status="Synced",
				now_dt=now,
			)
		)
		# Valid claim token succeeds
		self.assertTrue(
			locks.complete_leased_row(
				"Attendance Sync Outbox",
				name=ev1,
				claim_token=claim_token,
				expected_locked_status="Sending",
				new_status="Synced",
				now_dt=now,
			)
		)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", ev1, "status"), "Synced")

	# ------------------------------------------------------------------
	# 3. HMAC-SHA256 Signing, Pre-Decompression Verification & Replay
	# ------------------------------------------------------------------
	def test_hmac_signing_gzip_and_uncompressed_roundtrip_and_replay(self):
		endpoint = "/api/method/jahan_kodak.biometric.api.receive_attendance_batch"
		payload = {"branch_id": self.branch_id, "events": [{"punch_uid": "BIO-123"}]}
		now_ts = int(time.time())

		for use_gzip in (True, False):
			signed = auth.sign_request(
				method="POST",
				endpoint=endpoint,
				branch_id=self.branch_id,
				api_key=self.api_key,
				api_secret=self.api_secret,
				payload=payload,
				use_gzip=use_gzip,
				timestamp=now_ts,
			)
			self._created_redis_keys.append(
				frappe.cache.make_key(f"attendance_sync::nonce::{self.branch_id}::{signed.nonce}")
			)
			verified = auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
			self.assertEqual(verified.branch_id, self.branch_id)
			self.assertEqual(verified.payload, payload)

			# Exact same request replayed must be rejected with REPLAY_DETECTED
			with self.assertRaises(auth.AttendanceAuthError) as ctx:
				auth.verify_request(
					method="POST",
					endpoint=endpoint,
					headers=signed.headers,
					raw_body=signed.raw_body,
					now_ts=now_ts,
				)
			self.assertEqual(ctx.exception.http_status, 401)
			self.assertEqual(ctx.exception.error_code, "REPLAY_DETECTED")

	def test_hmac_security_boundaries_pre_decompression_and_ownership(self):
		endpoint = "/api/method/jahan_kodak.biometric.api.receive_attendance_batch"
		now_ts = int(time.time())
		payload = {"branch_id": self.branch_id, "events": []}

		signed = auth.sign_request(
			method="POST",
			endpoint=endpoint,
			branch_id=self.branch_id,
			api_key=self.api_key,
			api_secret=self.api_secret,
			payload=payload,
			use_gzip=True,
			timestamp=now_ts,
		)

		# 1. Corrupt body bytes must fail INVALID_SIGNATURE BEFORE gzip decompression
		tampered_body = b"not-even-valid-gzip-bytes"
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=tampered_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.error_code, "INVALID_SIGNATURE")

		# 2. Wrong endpoint fails signature check (prevents cross-endpoint replay)
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint="/api/method/jahan_kodak.biometric.api.report_device_watermark",
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.error_code, "INVALID_SIGNATURE")

		# 3. Stale timestamp outside replay window rejected
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts + 900,
			)
		self.assertEqual(ctx.exception.error_code, "TIMESTAMP_OUT_OF_RANGE")

		# 4. Wrong API key rejected
		bad_key_headers = dict(signed.headers)
		bad_key_headers[constants.HEADER_API_KEY] = "wrong_key"
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=bad_key_headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.error_code, "INVALID_API_KEY")

		# 5. Disabled Cloud Branch Master rejected with 403 BRANCH_DISABLED
		frappe.db.set_value("Cloud Branch Master", self.branch_id, "is_active", 0)
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.http_status, 403)
		self.assertEqual(ctx.exception.error_code, "BRANCH_DISABLED")
		frappe.db.set_value("Cloud Branch Master", self.branch_id, "is_active", 1)

		# 6. Zip bomb rejected with 413 DECOMPRESSED_PAYLOAD_TOO_LARGE
		with patch.object(auth, "MAX_DECOMPRESSED_BODY_BYTES", 64):
			bomb_signed = auth.sign_request(
				method="POST",
				endpoint=endpoint,
				branch_id=self.branch_id,
				api_key=self.api_key,
				api_secret=self.api_secret,
				payload={"branch_id": self.branch_id, "pad": "A" * 500},
				use_gzip=True,
				timestamp=now_ts,
			)
			self._created_redis_keys.append(
				frappe.cache.make_key(f"attendance_sync::nonce::{self.branch_id}::{bomb_signed.nonce}")
			)
			with self.assertRaises(auth.AttendanceAuthError) as ctx:
				auth.verify_request(
					method="POST",
					endpoint=endpoint,
					headers=bomb_signed.headers,
					raw_body=bomb_signed.raw_body,
					now_ts=now_ts,
				)
			self.assertEqual(ctx.exception.http_status, 413)
			self.assertEqual(ctx.exception.error_code, "DECOMPRESSED_PAYLOAD_TOO_LARGE")

		# 7. Cross-branch ownership rejection
		dev = self._create_device("OWN", branch_id=self.other_branch_id)
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.validate_branch_ownership(self.branch_id, payload_branch_id=self.other_branch_id)
		self.assertEqual(ctx.exception.error_code, "BRANCH_MISMATCH")

		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.validate_branch_ownership(
				self.branch_id,
				payload_branch_id=self.branch_id,
				device_serial_number=dev.serial_number,
			)
		self.assertEqual(ctx.exception.error_code, "DEVICE_BRANCH_MISMATCH")

		# 8. Secret redaction
		redacted = constants.redact_sensitive_text(
			f"Failed with api_secret={self.api_secret} X-Attendance-Signature: abcdef12345"
		)
		self.assertNotIn(self.api_secret, redacted)
		self.assertNotIn("abcdef12345", redacted)

	# ------------------------------------------------------------------
	# 4. Cloud Processor: Atomic TX, Crash Reconciliation, Debounce, Guards
	# ------------------------------------------------------------------
	def test_local_branch_role_blocked_from_creating_checkins(self):
		self._set_cloud_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		with self.assertRaises(frappe.PermissionError):
			processor.process_punch_on_cloud(
				{
					"device_serial_number": "SN-ANY",
					"branch_id": self.branch_id,
					"device_user_id": "1001",
					"punch_time": "2026-12-20 08:00:00",
				}
			)

	def test_cloud_processing_happy_path_idempotency_and_debounce(self):
		shift = self._create_shift_type("MAIN")
		dev = self._create_device("MAIN", linked_shifts=[{"shift_type": shift.name}])
		pin = f"10{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="MAIN")

		t1 = datetime(2026, 12, 20, 8, 0, 0)
		res1 = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t1,
				"punch_state_code": 0,
				"verify_type_code": 1,
			}
		)
		self._track("Biometric Punch Log", res1.punch_uid)
		if res1.employee_checkin:
			self._track("Employee Checkin", res1.employee_checkin)

		self.assertEqual(res1.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res1.outcome_code, "CHECKIN_CREATED")
		self.assertEqual(res1.employee, emp.name)
		self.assertTrue(frappe.db.exists("Employee Checkin", res1.employee_checkin))

		# Replay exact same punch -> idempotent ALREADY_PROCESSED, zero extra check-in
		res1_replay = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t1,
				"punch_state_code": 0,
				"verify_type_code": 1,
			}
		)
		self.assertEqual(res1_replay.outcome_code, "ALREADY_PROCESSED")
		self.assertEqual(res1_replay.employee_checkin, res1.employee_checkin)

		# Rapid double-tap 30s later -> Duplicate Suppressed (within 5m debounce)
		t2 = datetime(2026, 12, 20, 8, 0, 30)
		res2 = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t2,
				"punch_state_code": 0,
				"verify_type_code": 1,
			}
		)
		self._track("Biometric Punch Log", res2.punch_uid)
		self.assertEqual(res2.status, constants.PUNCH_STATUS_DUPLICATE)
		self.assertEqual(res2.outcome_code, "DEBOUNCE_SUPPRESSED")
		self.assertIsNone(res2.employee_checkin)

		# Punch 6 minutes later -> allowed, creates 2nd Employee Checkin
		t3 = datetime(2026, 12, 20, 8, 6, 0)
		res3 = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t3,
				"punch_state_code": 1,
				"verify_type_code": 1,
			}
		)
		self._track("Biometric Punch Log", res3.punch_uid)
		if res3.employee_checkin:
			self._track("Employee Checkin", res3.employee_checkin)
		self.assertEqual(res3.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res3.outcome_code, "CHECKIN_CREATED")

		total_checkins = frappe.db.count("Employee Checkin", {"employee": emp.name})
		self.assertEqual(total_checkins, 2)

	def test_crash_rollback_and_existing_checkin_reconciliation(self):
		shift = self._create_shift_type("CRASH")
		dev = self._create_device("CRASH", linked_shifts=[{"shift_type": shift.name}])
		pin = f"20{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="CRASH")

		# Scenario A: Simulate crash inside _update_punch_log_and_audit AFTER Employee Checkin insert
		t_crash = datetime(2026, 12, 20, 9, 0, 0)
		with patch.object(processor, "_update_punch_log_and_audit", side_effect=RuntimeError("Simulated crash")):
			with self.assertRaises(RuntimeError):
				processor.process_punch_on_cloud(
					{
						"device": dev.name,
						"device_serial_number": dev.serial_number,
						"branch": self.branch_name,
						"branch_id": self.branch_id,
						"device_user_id": pin,
						"punch_time": t_crash,
					}
				)
		# Savepoint must have rolled back BOTH Employee Checkin and Biometric Punch Log
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name, "time": t_crash}), 0)
		uid_crash = constants.compute_punch_uid(dev.serial_number, pin, t_crash)
		self.assertFalse(frappe.db.exists("Biometric Punch Log", uid_crash))

		# Scenario B: Existing Employee Checkin already persisted prior to crash -> must reconcile without creating duplicate
		t_rec = datetime(2026, 12, 20, 10, 0, 0)
		pre_existing = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp.name,
				"time": t_rec,
				"device_id": dev.serial_number,
			}
		).insert(ignore_permissions=True)
		self._track("Employee Checkin", pre_existing.name)

		res_rec = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t_rec,
			}
		)
		self._track("Biometric Punch Log", res_rec.punch_uid)

		self.assertEqual(res_rec.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res_rec.outcome_code, "RECONCILED_EXISTING_CHECKIN")
		self.assertTrue(res_rec.reconciled_existing)
		self.assertEqual(res_rec.employee_checkin, pre_existing.name)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name, "time": t_rec}), 1)

		# Scenario C: True concurrent insert race (pre-check misses, HRMS insert raises ValidationError,
		# inner savepoint rolls back and processor reconciles cleanly to the winning Employee Checkin)
		t_race = datetime(2026, 12, 20, 11, 0, 0)
		winner = frappe.get_doc(
			{
				"doctype": "Employee Checkin",
				"employee": emp.name,
				"time": t_race,
				"log_type": "OUT",
				"device_id": dev.serial_number,
			}
		).insert(ignore_permissions=True)
		self._track("Employee Checkin", winner.name)

		real_find = processor._find_reconcilable_checkin
		call_state = {"calls": 0}

		def _miss_first_then_find(**kwargs):
			call_state["calls"] += 1
			if call_state["calls"] == 1:
				return None
			return real_find(**kwargs)

		with (
			patch.object(processor, "_find_reconcilable_checkin", side_effect=_miss_first_then_find),
			patch.object(processor, "_find_debounce_conflict", return_value=None),
		):
			res_race = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin,
					"punch_time": t_race,
				}
			)
		self._track("Biometric Punch Log", res_race.punch_uid)
		self.assertEqual(call_state["calls"], 2)
		self.assertEqual(res_race.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res_race.outcome_code, "RECONCILED_EXISTING_CHECKIN")
		self.assertTrue(res_race.reconciled_existing)
		self.assertEqual(res_race.employee_checkin, winner.name)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name, "time": t_race}), 1)

	def test_unmapped_employee_preservation_and_auditable_reprocessing(self):
		shift = self._create_shift_type("UNMAP")
		dev = self._create_device("UNMAP", linked_shifts=[{"shift_type": shift.name}])
		pin = f"30{self._run_tag[:4]}"
		t_punch = datetime(2026, 12, 20, 8, 15, 0)

		# 1. Punch arrives before HR maps Employee.attendance_device_id
		res1 = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t_punch,
				"raw_payload": '{"k40":"raw_original"}',
			}
		)
		self._track("Biometric Punch Log", res1.punch_uid)
		self.assertEqual(res1.status, constants.PUNCH_STATUS_UNMAPPED)
		self.assertIsNone(res1.employee_checkin)

		# 2. HR maps the Employee and runs reprocess_biometric_punches
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="MAPPED")
		summary = processor.reprocess_biometric_punches(
			punch_uids=[res1.punch_uid], reprocess_note="Mapped new hire PIN"
		)
		self.assertEqual(summary["total"], 1)
		self.assertEqual(summary["processed"], 1)

		punch_doc = frappe.get_doc("Biometric Punch Log", res1.punch_uid)
		self._track("Employee Checkin", punch_doc.employee_checkin)
		self.assertEqual(punch_doc.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(punch_doc.employee, emp.name)
		self.assertEqual(punch_doc.reprocess_count, 1)
		self.assertEqual(punch_doc.raw_payload, '{"k40":"raw_original"}')
		self.assertEqual(constants.format_punch_time(punch_doc.punch_time), "2026-12-20 08:15:00")

		history = json.loads(punch_doc.processing_history)
		# Entry 0: STAGED_ON_CLOUD, Entry 1: UNMAPPED_EMPLOYEE, Entry 2: CHECKIN_CREATED (reprocess)
		self.assertEqual(len(history), 3)
		self.assertEqual(history[1]["outcome_code"], "UNMAPPED_EMPLOYEE")
		self.assertEqual(history[2]["outcome_code"], "CHECKIN_CREATED")
		self.assertTrue(history[2]["is_reprocess"])

		# 3. Guest must be rejected by server-side RBAC on reprocess API
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			processor.reprocess_biometric_punches(punch_uids=[res1.punch_uid])
		frappe.set_user("Administrator")

	def test_left_and_inactive_employees_flagged_not_checked_in(self):
		dev = self._create_device("INACT")
		pin_left = f"40{self._run_tag[:4]}"
		pin_inact = f"41{self._run_tag[:4]}"
		emp_left = self._create_employee(pin=pin_left, status="Left", suffix="LEFT")
		emp_inact = self._create_employee(pin=pin_inact, status="Inactive", suffix="INACT")

		res_left = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin_left,
				"punch_time": datetime(2026, 12, 20, 8, 0, 0),
			}
		)
		self._track("Biometric Punch Log", res_left.punch_uid)
		self.assertEqual(res_left.status, constants.PUNCH_STATUS_INACTIVE)
		self.assertEqual(res_left.outcome_code, "EMPLOYEE_STATUS_LEFT")
		self.assertEqual(res_left.employee, emp_left.name)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp_left.name}), 0)

		res_inact = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin_inact,
				"punch_time": datetime(2026, 12, 20, 8, 1, 0),
			}
		)
		self._track("Biometric Punch Log", res_inact.punch_uid)
		self.assertEqual(res_inact.status, constants.PUNCH_STATUS_INACTIVE)
		self.assertEqual(res_inact.outcome_code, "EMPLOYEE_STATUS_INACTIVE")
		self.assertEqual(res_inact.employee, emp_inact.name)

	def test_strict_log_type_shift_guard_and_geolocation_compatibility(self):
		strict_shift = self._create_shift_type(
			"STRICT",
			determine_check_in_and_check_out=constants.STRICT_LOG_TYPE_SHIFT_MODE,
		)
		dev = self._create_device(
			"STRICT",
			punch_direction_mode=constants.DIRECTION_MODE_AUTO,
			linked_shifts=[{"shift_type": strict_shift.name}],
		)
		pin = f"50{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=strict_shift.name, suffix="STRICT")

		# Unmappable punch_state_code=99 on strict Log Type shift must fail clearly (guarding HRMS v15.60.4 bug)
		res_bad_state = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 20, 8, 5, 0),
				"punch_state_code": 99,
			}
		)
		self._track("Biometric Punch Log", res_bad_state.punch_uid)
		self.assertEqual(res_bad_state.status, constants.PUNCH_STATUS_ERROR)
		self.assertEqual(res_bad_state.outcome_code, "SHIFT_REQUIRES_LOG_TYPE")

		# Valid punch_state_code=0 resolves to IN even in Auto mode when shift demands strict Log Type
		res_ok_state = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 20, 8, 10, 0),
				"punch_state_code": 0,
			}
		)
		self._track("Biometric Punch Log", res_ok_state.punch_uid)
		if res_ok_state.employee_checkin:
			self._track("Employee Checkin", res_ok_state.employee_checkin)
		self.assertEqual(res_ok_state.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res_ok_state.log_type, "IN")

		# Enable HR Settings.allow_geolocation_tracking: device without coords errors cleanly; with coords succeeds
		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 1)
		res_no_geo = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 20, 17, 0, 0),
				"punch_state_code": 1,
			}
		)
		self._track("Biometric Punch Log", res_no_geo.punch_uid)
		self.assertEqual(res_no_geo.status, constants.PUNCH_STATUS_ERROR)
		self.assertEqual(res_no_geo.outcome_code, "MISSING_DEVICE_GEOLOCATION")

		frappe.db.set_value("Biometric Device", dev.name, {"latitude": 34.5553, "longitude": 69.2075})
		res_with_geo = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 20, 17, 10, 0),
				"punch_state_code": 1,
			}
		)
		self._track("Biometric Punch Log", res_with_geo.punch_uid)
		if res_with_geo.employee_checkin:
			self._track("Employee Checkin", res_with_geo.employee_checkin)
		self.assertEqual(res_with_geo.status, constants.PUNCH_STATUS_PROCESSED)
		ck = frappe.get_doc("Employee Checkin", res_with_geo.employee_checkin)
		self.assertAlmostEqual(ck.latitude, 34.5553, places=4)
		self.assertAlmostEqual(ck.longitude, 69.2075, places=4)

	def _create_test_user(self, roles: list[str], suffix: str) -> str:
		email = f"bio_{suffix.lower()}_{self._run_tag.lower()}@example.com"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Bio{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		self._track("User", user.name)
		return user.name

	# ------------------------------------------------------------------
	# 5. Hardening Tests: Server-Side Permissions, Direction Modes, Leases,
	#    Auth Edge Cases, Suspended Employees & Real REPEATABLE READ Concurrency
	# ------------------------------------------------------------------
	def test_server_side_doctype_permissions_and_reprocess_rbac(self):
		shift = self._create_shift_type("PERM")
		dev = self._create_device(
			"PERM",
			ip_address="192.168.50.10",
			port=4370,
			comm_key=123456,
			force_udp=1,
			linked_shifts=[{"shift_type": shift.name}],
		)
		pin = f"60{self._run_tag[:4]}"
		t_punch = datetime(2026, 12, 20, 8, 25, 0)
		res_unmapped = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": t_punch,
			}
		)
		self._track("Biometric Punch Log", res_unmapped.punch_uid)

		# Store credentials on Attendance Sync Config to test exposure protection
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.api_key = "sensitive_branch_api_key"
		cfg.api_secret = "sensitive_branch_api_secret"
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

		hr_user = self._create_test_user(["HR Manager"], "HRM")
		bm_user = self._create_test_user(["Branch Manager"], "BM")
		sys_user = self._create_test_user(["System Manager"], "SYSM")

		# 1. HR Manager cannot read Attendance Sync Config via Frappe permission layer or REST client API
		frappe.set_user(hr_user)
		self.assertFalse(frappe.has_permission("Attendance Sync Config", "read", user=hr_user))
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get("Attendance Sync Config", "Attendance Sync Config")

		# 2. HR Manager reading Biometric Device via REST client API has permlevel 1 values redacted to None/0
		hr_dev_payload = frappe.client.get("Biometric Device", dev.name)
		self.assertIsNone(hr_dev_payload.get("ip_address"))
		self.assertEqual(hr_dev_payload.get("port"), 0)
		self.assertEqual(hr_dev_payload.get("comm_key"), 0)
		self.assertEqual(hr_dev_payload.get("force_udp"), 0)

		# HR Manager can update permlevel 0 field (debounce_minutes), but cannot mutate permlevel 1 fields
		hr_dev_doc = frappe.get_doc("Biometric Device", dev.name)
		hr_dev_doc.debounce_minutes = 7
		hr_dev_doc.comm_key = 999999
		hr_dev_doc.ip_address = "10.0.0.99"
		hr_dev_doc.save()
		frappe.set_user("Administrator")
		refreshed = frappe.get_doc("Biometric Device", dev.name)
		self.assertEqual(refreshed.debounce_minutes, 7)
		self.assertEqual(refreshed.comm_key, 123456)
		self.assertEqual(refreshed.ip_address, "192.168.50.10")

		# 3. HR Manager has NO write permission on Biometric Punch Log (cannot directly edit status)
		frappe.set_user(hr_user)
		self.assertFalse(frappe.has_permission("Biometric Punch Log", "write", user=hr_user))
		hr_punch_doc = frappe.get_doc("Biometric Punch Log", res_unmapped.punch_uid)
		hr_punch_doc.status = "Processed"
		with self.assertRaises(frappe.PermissionError):
			hr_punch_doc.save()

		# 4. HR Manager CAN invoke the audited reprocess_biometric_punches endpoint
		frappe.set_user("Administrator")
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="HRREPROC")
		frappe.set_user(hr_user)
		reproc_summary = processor.reprocess_biometric_punches(
			punch_uids=[res_unmapped.punch_uid], reprocess_note="HR Manager audited reprocess"
		)
		self.assertEqual(reproc_summary["processed"], 1)
		frappe.set_user("Administrator")
		reproc_doc = frappe.get_doc("Biometric Punch Log", res_unmapped.punch_uid)
		self._track("Employee Checkin", reproc_doc.employee_checkin)
		self.assertEqual(reproc_doc.last_reprocessed_by, hr_user)
		self.assertEqual(reproc_doc.employee, emp.name)

		# 5. Branch Manager cannot read Attendance Sync Config, cannot read device permlevel 1 fields,
		#    cannot write Biometric Punch Log, and is rejected by reprocess_biometric_punches
		frappe.set_user(bm_user)
		self.assertFalse(frappe.has_permission("Attendance Sync Config", "read", user=bm_user))
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get("Attendance Sync Config", "Attendance Sync Config")

		bm_dev_payload = frappe.client.get("Biometric Device", dev.name)
		self.assertIsNone(bm_dev_payload.get("ip_address"))
		self.assertEqual(bm_dev_payload.get("port"), 0)
		self.assertEqual(bm_dev_payload.get("comm_key"), 0)
		self.assertEqual(bm_dev_payload.get("force_udp"), 0)

		self.assertFalse(frappe.has_permission("Biometric Punch Log", "write", user=bm_user))
		with self.assertRaises(frappe.PermissionError):
			processor.reprocess_biometric_punches(punch_uids=[res_unmapped.punch_uid])

		# 6. System Manager CAN read Attendance Sync Config credentials and Biometric Device permlevel 1 fields
		frappe.set_user(sys_user)
		sys_cfg_payload = frappe.client.get("Attendance Sync Config", "Attendance Sync Config")
		self.assertEqual(sys_cfg_payload.get("api_key"), "sensitive_branch_api_key")
		sys_dev_payload = frappe.client.get("Biometric Device", dev.name)
		self.assertEqual(sys_dev_payload.get("ip_address"), "192.168.50.10")
		self.assertEqual(sys_dev_payload.get("comm_key"), 123456)
		frappe.set_user("Administrator")

	def test_device_direction_modes_and_debounce_override(self):
		shift = self._create_shift_type("DIRS")
		pin = f"65{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="DIRS")

		# Global default_debounce_minutes = 5, device override = 2
		dev_map = self._create_device(
			"MAP",
			punch_direction_mode=constants.DIRECTION_MODE_MAP_STATE,
			debounce_minutes=2,
			linked_shifts=[{"shift_type": shift.name}],
		)
		dev_in = self._create_device(
			"FIN",
			punch_direction_mode=constants.DIRECTION_MODE_FORCE_IN,
			debounce_minutes=2,
			linked_shifts=[{"shift_type": shift.name}],
		)
		dev_out = self._create_device(
			"FOUT",
			punch_direction_mode=constants.DIRECTION_MODE_FORCE_OUT,
			debounce_minutes=2,
			linked_shifts=[{"shift_type": shift.name}],
		)

		# Map Device Punch State: 0->IN, 1->OUT, 2->OUT, 3->IN
		for idx, (state_code, expected_lt) in enumerate(((0, "IN"), (1, "OUT"), (2, "OUT"), (3, "IN"))):
			res = processor.process_punch_on_cloud(
				{
					"device": dev_map.name,
					"device_serial_number": dev_map.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin,
					"punch_time": datetime(2026, 12, 21, 8, idx * 10, 0),
					"punch_state_code": state_code,
				}
			)
			self._track("Biometric Punch Log", res.punch_uid)
			if res.employee_checkin:
				self._track("Employee Checkin", res.employee_checkin)
			self.assertEqual(res.status, constants.PUNCH_STATUS_PROCESSED)
			self.assertEqual(res.log_type, expected_lt)

		# Per-device debounce override (2m instead of global 5m):
		# +90s after 08:30:00 -> suppressed; +150s (2m30s) -> allowed (would have been suppressed under 5m!)
		res_sup = processor.process_punch_on_cloud(
			{
				"device": dev_map.name,
				"device_serial_number": dev_map.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 21, 8, 31, 30),
				"punch_state_code": 0,
			}
		)
		self._track("Biometric Punch Log", res_sup.punch_uid)
		self.assertEqual(res_sup.status, constants.PUNCH_STATUS_DUPLICATE)

		res_allow = processor.process_punch_on_cloud(
			{
				"device": dev_map.name,
				"device_serial_number": dev_map.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 21, 8, 32, 30),
				"punch_state_code": 0,
			}
		)
		self._track("Biometric Punch Log", res_allow.punch_uid)
		if res_allow.employee_checkin:
			self._track("Employee Checkin", res_allow.employee_checkin)
		self.assertEqual(res_allow.status, constants.PUNCH_STATUS_PROCESSED)

		# Force IN (even when punch_state_code=1) and Force OUT (even when punch_state_code=0)
		res_fin = processor.process_punch_on_cloud(
			{
				"device": dev_in.name,
				"device_serial_number": dev_in.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 21, 10, 0, 0),
				"punch_state_code": 1,
			}
		)
		self._track("Biometric Punch Log", res_fin.punch_uid)
		if res_fin.employee_checkin:
			self._track("Employee Checkin", res_fin.employee_checkin)
		self.assertEqual(res_fin.log_type, "IN")

		res_fout = processor.process_punch_on_cloud(
			{
				"device": dev_out.name,
				"device_serial_number": dev_out.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 21, 11, 0, 0),
				"punch_state_code": 0,
			}
		)
		self._track("Biometric Punch Log", res_fout.punch_uid)
		if res_fout.employee_checkin:
			self._track("Employee Checkin", res_fout.employee_checkin)
		self.assertEqual(res_fout.log_type, "OUT")
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 7)

	def test_inbox_lease_lifecycle_and_unsupported_doctype_rejection(self):
		dev = self._create_device("INBLEASE")
		now = datetime(2026, 12, 21, 12, 0, 0)
		ev1 = f"BIO-INB1-{self._run_tag}"
		ev2 = f"BIO-INB2-{self._run_tag}"

		for ev, status, expires in (
			(ev1, "Received", None),
			(ev2, "Processing", now - timedelta(minutes=4)),
		):
			doc = frappe.get_doc(
				{
					"doctype": "Attendance Sync Inbox",
					"event_id": ev,
					"branch_id": self.branch_id,
					"branch": self.branch_name,
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"delivery_mode": "Local Queue Sync",
					"punch_time": now,
					"received_at": now,
					"status": status,
					"locked_by": "dead-cloud-worker" if expires else None,
					"claim_token": "expired_tok" if expires else None,
					"lease_expires_at": expires,
					"payload_hash": "b" * 64,
				}
			).insert(ignore_permissions=True)
			self._track("Attendance Sync Inbox", doc.name)

		reclaimed = locks.reclaim_expired_leases(
			"Attendance Sync Inbox", locked_status="Processing", reset_status="Retry", now_dt=now
		)
		self.assertGreaterEqual(reclaimed, 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", ev2, "status"), "Retry")

		token, claimed = locks.claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=("Received", "Retry"),
			locked_status="Processing",
			worker_id="cloud-worker-1",
			lease_seconds=120,
			limit=10,
			now_dt=now,
		)
		self.assertIn(ev1, claimed)
		self.assertIn(ev2, claimed)

		# Stale token cannot complete; valid token succeeds
		self.assertFalse(
			locks.complete_leased_row(
				"Attendance Sync Inbox",
				name=ev1,
				claim_token="stale_token",
				expected_locked_status="Processing",
				new_status="Processed",
				now_dt=now,
			)
		)
		self.assertTrue(
			locks.complete_leased_row(
				"Attendance Sync Inbox",
				name=ev1,
				claim_token=token,
				expected_locked_status="Processing",
				new_status="Processed",
				extra_fields={"punch_outcome": "CHECKIN_CREATED", "processed_at": now},
				now_dt=now,
			)
		)
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", ev1, "status"), "Processed")

		# Unsupported DocTypes must be rejected by all lease helpers
		with self.assertRaises(ValueError):
			locks.reclaim_expired_leases("Employee", locked_status="Sending")
		with self.assertRaises(ValueError):
			locks.claim_batch_with_lease(
				"Branch Sync Outbox",
				eligible_statuses=("Pending",),
				locked_status="Sending",
				worker_id="w1",
			)
		with self.assertRaises(ValueError):
			locks.complete_leased_row(
				"Branch Sync Inbox",
				name="X",
				claim_token="tok",
				expected_locked_status="Processing",
				new_status="Processed",
			)

	def test_auth_disabled_config_local_role_and_oversized_compressed_body(self):
		endpoint = "/api/method/jahan_kodak.biometric.api.receive_attendance_batch"
		now_ts = int(time.time())
		signed = auth.sign_request(
			method="POST",
			endpoint=endpoint,
			branch_id=self.branch_id,
			api_key=self.api_key,
			api_secret=self.api_secret,
			payload={"branch_id": self.branch_id, "events": []},
			use_gzip=True,
			timestamp=now_ts,
		)

		# 1. Disabled Attendance Sync Config -> 403 ATTENDANCE_SYNC_DISABLED
		self._set_cloud_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD)
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.http_status, 403)
		self.assertEqual(ctx.exception.error_code, "ATTENDANCE_SYNC_DISABLED")

		# 2. Local Branch server role -> 403 NOT_CLOUD_SERVER
		self._set_cloud_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		with self.assertRaises(auth.AttendanceAuthError) as ctx:
			auth.verify_request(
				method="POST",
				endpoint=endpoint,
				headers=signed.headers,
				raw_body=signed.raw_body,
				now_ts=now_ts,
			)
		self.assertEqual(ctx.exception.http_status, 403)
		self.assertEqual(ctx.exception.error_code, "NOT_CLOUD_SERVER")

		# 3. Oversized compressed body -> 413 PAYLOAD_TOO_LARGE before signature/decompression
		self._set_cloud_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with patch.object(auth, "MAX_COMPRESSED_BODY_BYTES", 16):
			with self.assertRaises(auth.AttendanceAuthError) as ctx:
				auth.verify_request(
					method="POST",
					endpoint=endpoint,
					headers=signed.headers,
					raw_body=b"X" * 32,
					now_ts=now_ts,
				)
			self.assertEqual(ctx.exception.http_status, 413)
			self.assertEqual(ctx.exception.error_code, "PAYLOAD_TOO_LARGE")

	def test_suspended_employee_flagged_not_checked_in(self):
		dev = self._create_device("SUSP")
		pin_susp = f"42{self._run_tag[:4]}"
		emp_susp = self._create_employee(pin=pin_susp, status="Suspended", suffix="SUSP")

		res_susp = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin_susp,
				"punch_time": datetime(2026, 12, 20, 8, 2, 0),
			}
		)
		self._track("Biometric Punch Log", res_susp.punch_uid)
		self.assertEqual(res_susp.status, constants.PUNCH_STATUS_INACTIVE)
		self.assertEqual(res_susp.outcome_code, "EMPLOYEE_STATUS_SUSPENDED")
		self.assertEqual(res_susp.employee, emp_susp.name)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp_susp.name}), 0)

	def test_repeatable_read_cross_connection_reconciliation_and_debounce(self):
		"""Prove using two live MariaDB connections under REPEATABLE READ that LOCK IN SHARE MODE
		sees Employee Checkins committed by a competing transaction after our snapshot started."""
		self._committed_in_test = True
		shift = self._create_shift_type("RRCONC")
		dev = self._create_device("RRCONC", linked_shifts=[{"shift_type": shift.name}])
		pin = f"70{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="RRCONC")
		frappe.db.commit()

		t_exact = datetime(2026, 12, 22, 8, 0, 0)
		t_base = datetime(2026, 12, 22, 9, 0, 0)
		t_double_tap = datetime(2026, 12, 22, 9, 0, 20)

		ck_exact_name = f"EMP-CKIN-RR1-{self._run_tag}"
		ck_base_name = f"EMP-CKIN-RR2-{self._run_tag}"

		# Open Connection 1's REPEATABLE READ snapshot BEFORE Connection 2 commits
		initial_plain = frappe.db.sql(
			"SELECT `name` FROM `tabEmployee Checkin` WHERE `employee` = %s",
			(emp.name,),
		)
		self.assertEqual(len(initial_plain), 0)

		# Connection 2 simulates a competing Cloud worker inserting & committing two Employee Checkins
		conn2 = pymysql.connect(
			host=frappe.conf.db_host or "127.0.0.1",
			port=int(frappe.conf.db_port or 3306),
			user=frappe.conf.db_name,
			password=frappe.conf.db_password,
			database=frappe.conf.db_name,
			autocommit=False,
		)
		try:
			now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
			with conn2.cursor() as cur:
				for ck_name, ck_time in ((ck_exact_name, t_exact), (ck_base_name, t_base)):
					cur.execute(
						"""
						INSERT INTO `tabEmployee Checkin`
						(`name`, `creation`, `modified`, `modified_by`, `owner`, `docstatus`, `idx`,
						 `employee`, `employee_name`, `time`, `device_id`, `skip_auto_attendance`, `offshift`)
						VALUES (%s, %s, %s, 'Administrator', 'Administrator', 0, 0, %s, %s, %s, %s, 0, 0)
						""",
						(
							ck_name,
							now_str,
							now_str,
							emp.name,
							emp.employee_name,
							ck_time,
							dev.serial_number,
						),
					)
			conn2.commit()
			self._track("Employee Checkin", ck_exact_name)
			self._track("Employee Checkin", ck_base_name)

			# Prove Connection 1's MVCC consistent-read snapshot is genuinely stale (plain SELECT sees 0!)
			stale_plain = frappe.db.sql(
				"SELECT `name` FROM `tabEmployee Checkin` WHERE `employee` = %s",
				(emp.name,),
			)
			self.assertEqual(len(stale_plain), 0)

			# 1. Exact-second punch on Connection 1 MUST still see ck_exact_name via LOCK IN SHARE MODE and reconcile
			res_rec = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin,
					"punch_time": t_exact,
				}
			)
			self._track("Biometric Punch Log", res_rec.punch_uid)
			self.assertEqual(res_rec.status, constants.PUNCH_STATUS_PROCESSED)
			self.assertEqual(res_rec.outcome_code, "RECONCILED_EXISTING_CHECKIN")
			self.assertTrue(res_rec.reconciled_existing)
			self.assertEqual(res_rec.employee_checkin, ck_exact_name)

			# 2. Double-tap punch 20s after ck_base_name MUST see ck_base_name via LOCK IN SHARE MODE and suppress
			res_deb = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin,
					"punch_time": t_double_tap,
				}
			)
			self._track("Biometric Punch Log", res_deb.punch_uid)
			self.assertEqual(res_deb.status, constants.PUNCH_STATUS_DUPLICATE)
			self.assertEqual(res_deb.outcome_code, "DEBOUNCE_SUPPRESSED")
			self.assertIsNone(res_deb.employee_checkin)

			# Total check-ins committed for emp must remain exactly 2 (zero duplicates!)
			current_count = frappe.db.sql(
				"SELECT COUNT(*) FROM `tabEmployee Checkin` WHERE `employee` = %s LOCK IN SHARE MODE",
				(emp.name,),
			)[0][0]
			self.assertEqual(current_count, 2)
		finally:
			conn2.close()

	# ------------------------------------------------------------------
	# 6. Fix A: Guaranteed Explicit IN/OUT Log Type & Multi-Auth Support
	# ------------------------------------------------------------------
	def test_map_device_punch_state_all_codes_fallback_and_multi_auth_verify_types(self):
		shift = self._create_shift_type("FIXA_MAP")
		strict_shift = self._create_shift_type(
			"FIXA_STRICT",
			determine_check_in_and_check_out=constants.STRICT_LOG_TYPE_SHIFT_MODE,
		)
		dev = self._create_device(
			"FIXA_MAP",
			punch_direction_mode=constants.DIRECTION_MODE_MAP_STATE,
			debounce_minutes=1,
			linked_shifts=[{"shift_type": shift.name}],
		)
		pin = f"81{self._run_tag[:4]}"
		emp = self._create_employee(pin=pin, default_shift=shift.name, suffix="FIXAMAP")

		# 1. Verify ALL 6 K70 screen states (0..5) AND multi-biometric verify_type_codes
		#    (0=Password, 1=Fingerprint, 2=Card, 3=Pwd+FP, 4=Card+FP, 15=Face, 25=Palm)
		cases = (
			(0, 1, "IN"),   # Check-In via Fingerprint
			(1, 2, "OUT"),  # Check-Out via RF Card
			(2, 15, "OUT"), # Break-Out via Face
			(3, 0, "IN"),   # Break-In via Password
			(4, 4, "IN"),   # Overtime-In via Card+Fingerprint
			(5, 25, "OUT"), # Overtime-Out via Palm / extended auth
		)
		for idx, (state_code, verify_code, expected_lt) in enumerate(cases):
			ts = datetime(2026, 12, 23, 8, idx * 5, 0)
			res = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin,
					"punch_time": ts,
					"punch_state_code": state_code,
					"verify_type_code": verify_code,
				}
			)
			self._track("Biometric Punch Log", res.punch_uid)
			if res.employee_checkin:
				self._track("Employee Checkin", res.employee_checkin)
			self.assertEqual(res.status, constants.PUNCH_STATUS_PROCESSED)
			self.assertEqual(res.log_type, expected_lt)
			ck_lt = frappe.db.get_value("Employee Checkin", res.employee_checkin, "log_type")
			self.assertEqual(ck_lt, expected_lt)
			pl_row = frappe.db.get_value(
				"Biometric Punch Log",
				res.punch_uid,
				["log_type", "punch_state_code", "verify_type_code"],
				as_dict=True,
			)
			self.assertEqual(pl_row["log_type"], expected_lt)
			self.assertEqual(pl_row["punch_state_code"], state_code)
			self.assertEqual(pl_row["verify_type_code"], verify_code)

		# 2. Unmapped punch_state_code=255 on a non-strict shift falls back to alternating IN/OUT (never blank!)
		#    Last check-in above was OUT at 08:25 -> next alternating must be IN!
		res_fb = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 23, 9, 0, 0),
				"punch_state_code": 255,
				"verify_type_code": 15,
			}
		)
		self._track("Biometric Punch Log", res_fb.punch_uid)
		if res_fb.employee_checkin:
			self._track("Employee Checkin", res_fb.employee_checkin)
		self.assertEqual(res_fb.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res_fb.log_type, "IN")
		self.assertEqual(frappe.db.get_value("Employee Checkin", res_fb.employee_checkin, "log_type"), "IN")

		# 3. Unmapped punch_state_code=255 on a STRICT shift MUST still fail with SHIFT_REQUIRES_LOG_TYPE
		pin_strict = f"82{self._run_tag[:4]}"
		self._create_employee(pin=pin_strict, default_shift=strict_shift.name, suffix="FIXASTR")
		res_strict_err = processor.process_punch_on_cloud(
			{
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin_strict,
				"punch_time": datetime(2026, 12, 23, 8, 5, 0),
				"punch_state_code": 255,
				"verify_type_code": 1,
			}
		)
		self._track("Biometric Punch Log", res_strict_err.punch_uid)
		self.assertEqual(res_strict_err.status, constants.PUNCH_STATUS_ERROR)
		self.assertEqual(res_strict_err.outcome_code, "SHIFT_REQUIRES_LOG_TYPE")

		# 4. Unregistered D1 device (device=None) defaults to Map Device Punch State -> explicit OUT for state=1
		unreg_sn = f"SN-UNREG-{self._run_tag}"
		res_unreg = processor.process_punch_on_cloud(
			{
				"device_serial_number": unreg_sn,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": pin,
				"punch_time": datetime(2026, 12, 23, 17, 0, 0),
				"punch_state_code": 1,
				"verify_type_code": 2,
			}
		)
		self._track("Biometric Punch Log", res_unreg.punch_uid)
		if res_unreg.employee_checkin:
			self._track("Employee Checkin", res_unreg.employee_checkin)
		self.assertEqual(res_unreg.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(res_unreg.log_type, "OUT")
		self.assertEqual(frappe.db.get_value("Employee Checkin", res_unreg.employee_checkin, "log_type"), "OUT")

	def test_auto_mode_always_populates_explicit_alternating_log_type_in_and_off_shift(self):
		shift = self._create_shift_type("FIXA_AUTO")
		dev = self._create_device(
			"FIXA_AUTO",
			punch_direction_mode=constants.DIRECTION_MODE_AUTO,
			debounce_minutes=1,
			linked_shifts=[{"shift_type": shift.name}],
		)
		pin_shift = f"83{self._run_tag[:4]}"
		pin_off = f"84{self._run_tag[:4]}"
		self._create_employee(pin=pin_shift, default_shift=shift.name, suffix="AUTO_S")
		self._create_employee(pin=pin_off, default_shift=None, suffix="AUTO_O")

		# In-shift punches under Auto mode: 1st -> IN, 2nd -> OUT, 3rd -> IN (never empty!)
		expected_seq = (
			(datetime(2026, 12, 24, 8, 5, 0), "IN"),
			(datetime(2026, 12, 24, 12, 30, 0), "OUT"),
			(datetime(2026, 12, 24, 13, 30, 0), "IN"),
			(datetime(2026, 12, 24, 17, 10, 0), "OUT"),
		)
		for ts, exp_lt in expected_seq:
			res = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin_shift,
					"punch_time": ts,
					"punch_state_code": 0,
					"verify_type_code": 1,
				}
			)
			self._track("Biometric Punch Log", res.punch_uid)
			if res.employee_checkin:
				self._track("Employee Checkin", res.employee_checkin)
			self.assertEqual(res.status, constants.PUNCH_STATUS_PROCESSED)
			self.assertEqual(res.log_type, exp_lt)
			self.assertEqual(frappe.db.get_value("Employee Checkin", res.employee_checkin, "log_type"), exp_lt)

		# Off-shift / unassigned employee under Auto mode: same-day calendar alternation IN -> OUT
		for ts, exp_lt in (
			(datetime(2026, 12, 24, 9, 0, 0), "IN"),
			(datetime(2026, 12, 24, 16, 0, 0), "OUT"),
		):
			res = processor.process_punch_on_cloud(
				{
					"device": dev.name,
					"device_serial_number": dev.serial_number,
					"branch": self.branch_name,
					"branch_id": self.branch_id,
					"device_user_id": pin_off,
					"punch_time": ts,
					"punch_state_code": 0,
					"verify_type_code": 15,
				}
			)
			self._track("Biometric Punch Log", res.punch_uid)
			if res.employee_checkin:
				self._track("Employee Checkin", res.employee_checkin)
			self.assertEqual(res.status, constants.PUNCH_STATUS_PROCESSED)
			self.assertEqual(res.log_type, exp_lt)
			self.assertEqual(frappe.db.get_value("Employee Checkin", res.employee_checkin, "log_type"), exp_lt)

