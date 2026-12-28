# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 2.2A mocked test suite for ZKTeco K70 hardware-independent LAN pull & staging.

All tests execute strictly on ``development.localhost`` using deterministic in-memory
adapters and mocks. ZERO real network connections or physical device probes occur.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import constants, device_adapter, locks, zk_pull


class TestBiometricPhase2ZKPull(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_redis_keys: list[str] = []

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
		self.branch_name = self._create_branch(f"_JK_K70_BR_{self._run_tag}")
		self.branch_id = f"K70_BR_{self._run_tag}"
		self.other_branch_id = f"K70_BR_OTHER_{self._run_tag}"

		self._set_branch_config(enabled=1)

	def tearDown(self):
		frappe.set_user("Administrator")

		# Clean up any staged punches / run logs produced under our run tag
		frappe.db.delete("Biometric Punch Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})
		frappe.db.delete("Attendance Sync Run Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			elif dt == "User":
				frappe.db.delete("Has Role", {"parent": name, "parenttype": "User"})
			frappe.db.delete(dt, {"name": name})

		for key in self._created_redis_keys:
			frappe.cache.delete(key)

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

	def _set_branch_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_BRANCH,
		branch_id: str | None = None,
		overlap_minutes: int = 10,
		max_clock_skew_seconds: int = 60,
		flash_capacity_warn_threshold: int = 64000,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = self.branch_name if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.branch_id = (branch_id or self.branch_id) if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.cloud_url = "https://cloud-hq.example.invalid" if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.api_key = f"k70_test_key_{self._run_tag}" if server_role == constants.SERVER_ROLE_BRANCH else None
		if server_role == constants.SERVER_ROLE_BRANCH:
			cfg.api_secret = f"k70_test_secret_{self._run_tag}"
		cfg.delivery_mode = constants.DELIVERY_MODE_OUTBOX
		cfg.batch_size = 100
		cfg.http_timeout_seconds = 30
		cfg.max_retry_attempts = 10
		cfg.watermark_interval_minutes = 5
		cfg.default_debounce_minutes = 5
		cfg.max_clock_skew_seconds = max_clock_skew_seconds
		cfg.pull_safety_overlap_minutes = overlap_minutes
		cfg.flash_capacity_warn_threshold = flash_capacity_warn_threshold
		cfg.stale_device_alert_minutes = 120
		cfg.hmac_replay_window_seconds = 300
		cfg.log_retention_days = 90
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"K70SN-{self._run_tag}-{suffix}",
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

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"k70_test_{self._run_tag.lower()}_{suffix}@example.invalid"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"K70User{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		self._track("User", user.name)
		return user.name

	def _create_employee(
		self,
		*,
		pin: str,
		status: str = "Active",
		default_shift: str | None = None,
		suffix: str = "A",
	) -> frappe.model.document.Document:
		data = {
			"doctype": "Employee",
			"first_name": f"K70Emp{suffix}_{self._run_tag}",
			"employee_number": f"K70EMP-{self._run_tag}-{suffix}",
			"gender": "Male",
			"date_of_birth": "1994-05-10",
			"date_of_joining": "2024-01-01",
			"company": self.company,
			"branch": self.branch_name,
			"status": status,
			"attendance_device_id": pin,
			"default_shift": default_shift,
		}
		if status == "Left":
			data["relieving_date"] = "2026-12-01"
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Employee", doc.name)
		return doc

	def _create_shift_type(self, suffix: str = "ALT") -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": f"_JK_K70_SHIFT_{self._run_tag}_{suffix}",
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

	def _make_fake_adapter(
		self,
		device: frappe.model.document.Document,
		*,
		serial_number: str | None = None,
		records: list[device_adapter.RawPunchRecord] | None = None,
		users: list[device_adapter.EnrolledDeviceUser] | None = None,
		capacity: device_adapter.DeviceCapacity | None = None,
		device_time: datetime | None = None,
		**failure_kwargs,
	) -> device_adapter.FakeBiometricDeviceAdapter:
		conn_config = device_adapter.build_connection_config(device)
		reported_sn = device.serial_number if serial_number is None else serial_number
		return device_adapter.FakeBiometricDeviceAdapter(
			conn_config,
			identity=device_adapter.DeviceIdentity(
				serial_number=reported_sn,
				firmware_version="UNVERIFIED-K70-SIM-6.60",
				platform="SIMULATED_K70_TFT",
				device_name="ZKTeco K70",
			),
			capacity=capacity,
			device_time=device_time or datetime(2026, 12, 22, 10, 0, 0),
			records=records or [],
			users=users or [],
			**failure_kwargs,
		)

	# ------------------------------------------------------------------
	# 1. Explicit RFC1918 IPv4 Validation
	# ------------------------------------------------------------------
	def test_rfc1918_ipv4_validation_rejects_non_rfc1918_and_blocks_pull(self):
		# Valid RFC1918 IPv4 addresses across all three ranges
		for valid_ip in ("10.0.0.1", "10.255.255.254", "172.16.0.1", "172.31.255.254", "192.168.0.1", "192.168.10.201"):
			self.assertEqual(device_adapter.validate_rfc1918_ipv4(valid_ip), valid_ip)

		# Explicitly forbidden non-RFC1918 addresses
		unsafe_ips = (
			"",
			"   ",
			"k70.local",
			"192.168.1.201; id",
			"127.0.0.1",
			"127.0.1.1",
			"169.254.169.254",  # Link-local / cloud metadata
			"100.64.0.1",  # CGNAT (RFC6598)
			"0.0.0.0",
			"224.0.0.1",  # Multicast
			"255.255.255.255",
			"8.8.8.8",  # Public internet
			"1.1.1.1",
			"172.15.255.255",  # Just below 172.16.0.0/12
			"172.32.0.1",  # Just above 172.31.255.255
			"192.169.0.1",
			"::1",  # IPv6 loopback
			"fe80::1",  # IPv6 link-local
			"fc00::1",  # IPv6 ULA
		)
		for bad_ip in unsafe_ips:
			with self.assertRaises(device_adapter.DeviceAddressSecurityError, msg=f"Should reject {bad_ip!r}"):
				device_adapter.validate_rfc1918_ipv4(bad_ip)

		# End-to-end pull guard: even if a non-RFC1918 IP exists on Biometric Device,
		# pull_device_punches must reject BEFORE connecting and without touching watermark.
		for idx, bad_ip in enumerate(("127.0.0.1", "169.254.169.254", "8.8.8.8", "100.64.1.10", "::1")):
			dev = self._create_device(f"BADIP{idx}", ip_address=bad_ip)
			frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", datetime(2026, 12, 22, 8, 0, 0))
			sentinel_adapter = device_adapter.FakeBiometricDeviceAdapter(
				device_adapter.DeviceConnectionConfig(ip_address="192.168.10.201")
			)

			result = zk_pull.pull_device_punches(
				dev.name,
				adapter=sentinel_adapter,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
			)
			self.assertEqual(result.status, "Failed")
			self.assertEqual(result.outcome_code, "INVALID_LAN_ADDRESS")
			self.assertEqual(sentinel_adapter.method_calls, [])
			self.assertEqual(result.watermark_after, "2026-12-22 08:00:00")
			self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Offline")

	# ------------------------------------------------------------------
	# 2. Serial Number Mismatch & Missing Serial Number Abort Ingestion
	# ------------------------------------------------------------------
	def test_serial_number_mismatch_and_missing_serial_abort_ingestion(self):
		dev = self._create_device("SNCHK")
		initial_wm = datetime(2026, 12, 22, 8, 0, 0)
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", initial_wm)

		sample_punches = [
			device_adapter.RawPunchRecord("101", datetime(2026, 12, 22, 9, 0, 0), punch_state_code=0, verify_type_code=1),
		]

		# Case A: Mismatched serial number
		mismatch_adapter = self._make_fake_adapter(
			dev,
			serial_number=f"WRONG-SN-{self._run_tag}",
			records=sample_punches,
		)
		res_mismatch = zk_pull.pull_device_punches(
			dev.name,
			adapter=mismatch_adapter,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
		)
		self.assertEqual(res_mismatch.status, "Failed")
		self.assertEqual(res_mismatch.outcome_code, "SERIAL_NUMBER_MISMATCH")
		self.assertEqual(res_mismatch.records_new, 0)
		self.assertEqual(res_mismatch.watermark_after, "2026-12-22 08:00:00")
		self.assertNotIn("get_attendance_records", mismatch_adapter.method_calls)
		self.assertIn("disconnect", mismatch_adapter.method_calls)
		self.assertEqual(
			frappe.db.count("Biometric Punch Log", {"device": dev.name}),
			0,
		)

		# Case B: Missing / blank serial number
		missing_adapter = self._make_fake_adapter(
			dev,
			serial_number="   ",
			records=sample_punches,
		)
		res_missing = zk_pull.pull_device_punches(
			dev.name,
			adapter=missing_adapter,
			reference_now=datetime(2026, 12, 22, 10, 5, 0),
		)
		self.assertEqual(res_missing.status, "Failed")
		self.assertEqual(res_missing.outcome_code, "SERIAL_NUMBER_MISSING")
		self.assertEqual(res_missing.records_new, 0)
		self.assertEqual(res_missing.watermark_after, "2026-12-22 08:00:00")
		self.assertNotIn("get_attendance_records", missing_adapter.method_calls)
		self.assertIn("disconnect", missing_adapter.method_calls)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 0)

	# ------------------------------------------------------------------
	# 3. Timezone-Safe Normalization (Asia/Kabul) & Read-Only Drift Check
	# ------------------------------------------------------------------
	def test_timezone_asia_kabul_conversion_and_readonly_clock_drift(self):
		# Same instant: 08:30:00 in Asia/Kabul (UTC+04:30) == 04:00:00 UTC == 08:00:00 Asia/Dubai (UTC+04:00)
		kabul_wall = datetime(2026, 12, 22, 8, 30, 0)
		aware_kabul = device_adapter.localize_device_wall_time(kabul_wall, device_timezone="Asia/Kabul")
		self.assertEqual(aware_kabul.isoformat(), "2026-12-22T08:30:00+04:30")

		self.assertEqual(
			device_adapter.device_time_to_site_naive(
				kabul_wall, device_timezone="Asia/Kabul", site_timezone="Asia/Kabul"
			),
			datetime(2026, 12, 22, 8, 30, 0),
		)
		self.assertEqual(
			device_adapter.device_time_to_site_naive(
				kabul_wall, device_timezone="Asia/Kabul", site_timezone="UTC"
			),
			datetime(2026, 12, 22, 4, 0, 0),
		)
		self.assertEqual(
			device_adapter.device_time_to_site_naive(
				kabul_wall, device_timezone="Asia/Kabul", site_timezone="Asia/Dubai"
			),
			datetime(2026, 12, 22, 8, 0, 0),
		)

		# Drift across differing site timezone must equal 0s (not +16200s!)
		self.assertEqual(
			device_adapter.compute_clock_drift_seconds(
				datetime(2026, 12, 22, 8, 30, 0),
				reference_now=datetime(2026, 12, 22, 4, 0, 0),
				device_timezone="Asia/Kabul",
				site_timezone="UTC",
			),
			0,
		)
		# Genuine +180s drift
		self.assertEqual(
			device_adapter.compute_clock_drift_seconds(
				datetime(2026, 12, 22, 10, 3, 0),
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
				device_timezone="Asia/Kabul",
				site_timezone="Asia/Kabul",
			),
			180,
		)

		# Pull with +180s drift logs read-only CLOCK_DRIFT_DETECTED warning and NEVER mutates device clock
		dev = self._create_device("DRIFT", auto_sync_device_clock=1)
		fake = self._make_fake_adapter(
			dev,
			device_time=datetime(2026, 12, 22, 10, 3, 0),
			records=[
				device_adapter.RawPunchRecord("201", datetime(2026, 12, 22, 9, 0, 0), punch_state_code=0, verify_type_code=1),
			],
		)
		res = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			device_timezone="Asia/Kabul",
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.clock_drift_seconds, 180)
		self.assertTrue(any("CLOCK_DRIFT_DETECTED" in w for w in res.warnings))
		# Strictly read-only call set
		self.assertTrue(set(fake.method_calls).isdisjoint(device_adapter.FORBIDDEN_DEVICE_MUTATION_METHODS))

	# ------------------------------------------------------------------
	# 4. Incremental Retrieval, Deterministic UID, and Duplicate Pull Idempotency
	# ------------------------------------------------------------------
	def test_incremental_pull_deterministic_uid_and_duplicate_idempotency(self):
		dev = self._create_device("INCR", initial_sync_from_date="2026-12-22")

		records_pull_1 = [
			# Before initial_sync_from_date -> skipped
			device_adapter.RawPunchRecord("101", datetime(2026, 12, 21, 23, 59, 0), 0, 1, 1),
			# Valid punches on 2026-12-22
			device_adapter.RawPunchRecord("101", datetime(2026, 12, 22, 8, 0, 0), 0, 1, 2),
			device_adapter.RawPunchRecord("102", datetime(2026, 12, 22, 8, 15, 0), 0, 1, 3),
			# Exact in-batch duplicate of PIN 102 at 08:15:00
			device_adapter.RawPunchRecord("102", datetime(2026, 12, 22, 8, 15, 0), 0, 1, 4),
		]
		fake_1 = self._make_fake_adapter(dev, records=records_pull_1, device_time=datetime(2026, 12, 22, 9, 0, 0))
		res_1 = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake_1,
			reference_now=datetime(2026, 12, 22, 9, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_1.status, "Success")
		self.assertEqual(res_1.records_fetched, 4)
		self.assertEqual(res_1.records_skipped_before_cutoff, 1)
		self.assertEqual(res_1.records_new, 2)
		self.assertEqual(res_1.records_duplicate, 1)
		self.assertEqual(res_1.watermark_after, "2026-12-22 08:15:00")

		# Verify deterministic punch_uid matches Phase 1 compute_punch_uid()
		expected_uid_101 = constants.compute_punch_uid(dev.serial_number, "101", datetime(2026, 12, 22, 8, 0, 0))
		expected_uid_102 = constants.compute_punch_uid(dev.serial_number, "102", datetime(2026, 12, 22, 8, 15, 0))
		self.assertTrue(frappe.db.exists("Biometric Punch Log", expected_uid_101))
		self.assertTrue(frappe.db.exists("Biometric Punch Log", expected_uid_102))

		log_doc = frappe.get_doc("Biometric Punch Log", expected_uid_101)
		self.assertEqual(log_doc.status, constants.PUNCH_STATUS_PENDING)
		self.assertEqual(log_doc.source_channel, "LAN Pull")
		self.assertEqual(log_doc.device_serial_number, dev.serial_number)
		payload = json.loads(log_doc.raw_payload)
		self.assertEqual(payload["device_wall_time"], "2026-12-22T08:00:00+04:30")
		history = json.loads(log_doc.processing_history)
		self.assertEqual(len(history), 1)
		self.assertEqual(history[0]["event"], "STAGED_FROM_LAN_PULL")

		# Pull 2: re-returns old + overlap + 1 brand-new punch -> only 1 new staged, zero duplicates
		records_pull_2 = records_pull_1 + [
			device_adapter.RawPunchRecord("101", datetime(2026, 12, 22, 9, 30, 0), 1, 1, 5),
		]
		fake_2 = self._make_fake_adapter(dev, records=records_pull_2, device_time=datetime(2026, 12, 22, 9, 35, 0))
		res_2 = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake_2,
			reference_now=datetime(2026, 12, 22, 9, 35, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_2.status, "Success")
		# Cutoff is 08:15 - 10m = 08:05 -> Dec 21 and 08:00 skipped before cutoff; 08:15 (x2) deduped; 09:30 new
		self.assertEqual(res_2.records_skipped_before_cutoff, 2)
		self.assertEqual(res_2.records_new, 1)
		self.assertEqual(res_2.records_duplicate, 2)
		self.assertEqual(res_2.watermark_after, "2026-12-22 09:30:00")
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 3)
		self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "total_punches_ingested"), 3)

	def test_batched_dedup_across_chunk_boundary(self):
		"""Verify batched dedup handles > DEDUP_CHUNK_SIZE candidate UIDs cleanly."""
		dev = self._create_device("BATCH")
		base = datetime(2026, 12, 22, 8, 0, 0)
		records = [
			device_adapter.RawPunchRecord(str(1000 + i), base + timedelta(seconds=i), 0, 1, i)
			for i in range(12)
		]
		with patch.object(zk_pull, "DEDUP_CHUNK_SIZE", 5):
			res1 = zk_pull.pull_device_punches(
				dev.name,
				adapter=self._make_fake_adapter(dev, records=records, device_time=datetime(2026, 12, 22, 9, 0, 0)),
				reference_now=datetime(2026, 12, 22, 9, 0, 0),
				site_timezone="Asia/Kabul",
			)
			self.assertEqual(res1.records_new, 12)

			res2 = zk_pull.pull_device_punches(
				dev.name,
				adapter=self._make_fake_adapter(dev, records=records, device_time=datetime(2026, 12, 22, 9, 1, 0)),
				reference_now=datetime(2026, 12, 22, 9, 1, 0),
				site_timezone="Asia/Kabul",
			)
			self.assertEqual(res2.records_new, 0)
			self.assertEqual(res2.records_duplicate, 12)
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 12)

	# ------------------------------------------------------------------
	# 5. Strict Local Branch Staging Invariant & Role Guards
	# ------------------------------------------------------------------
	def test_local_branch_never_creates_employee_checkin_and_enforces_role_guards(self):
		shift = self._create_shift_type("LB")
		emp = self._create_employee(pin=f"77{self._run_tag[:4]}", status="Active", default_shift=shift.name)
		dev = self._create_device("LBISO")

		before_checkins = frappe.db.count("Employee Checkin", {"employee": emp.name})
		before_attendance = frappe.db.count("Attendance", {"employee": emp.name})

		fake = self._make_fake_adapter(
			dev,
			records=[
				device_adapter.RawPunchRecord(emp.attendance_device_id, datetime(2026, 12, 22, 8, 5, 0), 0, 1, 1),
				device_adapter.RawPunchRecord(emp.attendance_device_id, datetime(2026, 12, 22, 17, 5, 0), 1, 1, 2),
			],
			device_time=datetime(2026, 12, 22, 17, 10, 0),
		)
		res = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=datetime(2026, 12, 22, 17, 10, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.records_new, 2)

		# Local Branch MUST NEVER create Employee Checkin or Attendance
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), before_checkins)
		self.assertEqual(frappe.db.count("Attendance", {"employee": emp.name}), before_attendance)

		# Branch ID mismatch on device must be rejected
		wrong_branch_dev = self._create_device("WRBR", branch_id=self.other_branch_id)
		with self.assertRaises(frappe.PermissionError):
			zk_pull.pull_device_punches(
				wrong_branch_dev.name,
				adapter=self._make_fake_adapter(wrong_branch_dev),
			)

		# Disabled Attendance Sync Config must block pulls
		self._set_branch_config(enabled=0)
		with self.assertRaises(frappe.ValidationError):
			zk_pull.pull_device_punches(dev.name, adapter=fake)

		# Cloud (HQ) server role must refuse LAN pulls
		self._set_branch_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with self.assertRaises(frappe.PermissionError):
			zk_pull.pull_device_punches(dev.name, adapter=fake)

	# ------------------------------------------------------------------
	# 6. Invalid & Future Timestamps Do Not Advance Watermark
	# ------------------------------------------------------------------
	def test_invalid_and_future_timestamps_do_not_advance_watermark(self):
		dev = self._create_device("BADTS")
		ref_now = datetime(2026, 12, 22, 10, 0, 0)

		records = [
			# Valid punch -> should stage AND set watermark to 09:45:00
			device_adapter.RawPunchRecord("301", datetime(2026, 12, 22, 9, 45, 0), 0, 1, 1),
			# Dead-battery year 2000 -> invalid, must NOT stage or advance watermark
			device_adapter.RawPunchRecord("302", datetime(2000, 1, 1, 0, 0, 5), 0, 1, 2),
			# Far future year 2099 -> invalid, must NOT stage or advance watermark
			device_adapter.RawPunchRecord("303", datetime(2099, 1, 1, 12, 0, 0), 0, 1, 3),
			# Unparseable timestamp -> invalid
			device_adapter.RawPunchRecord("304", "not-a-timestamp", 0, 1, 4),
			# Missing timestamp -> invalid
			device_adapter.RawPunchRecord("305", None, 0, 1, 5),
			# Empty PIN -> invalid
			device_adapter.RawPunchRecord("   ", datetime(2026, 12, 22, 9, 50, 0), 0, 1, 6),
			# Mildly ahead of server (+30 min, within 24h) -> staged so no punch is lost,
			# but MUST NOT advance watermark beyond 09:45:00!
			device_adapter.RawPunchRecord("306", datetime(2026, 12, 22, 10, 30, 0), 0, 1, 7),
		]
		fake = self._make_fake_adapter(dev, records=records, device_time=ref_now)
		res = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=ref_now,
			site_timezone="Asia/Kabul",
		)

		self.assertEqual(res.status, "Partial")
		self.assertEqual(res.records_new, 2)  # PIN 301 + PIN 306
		self.assertEqual(res.records_failed, 5)  # 302, 303, 304, 305, empty PIN
		self.assertEqual(res.watermark_after, "2026-12-22 09:45:00")
		db_wm = frappe.db.get_value("Biometric Device", dev.name, "last_pulled_punch_time")
		self.assertEqual(constants.format_punch_time(db_wm), "2026-12-22 09:45:00")

		# Follow-up pull containing ONLY invalid timestamps must leave watermark unchanged
		fake_only_bad = self._make_fake_adapter(
			dev,
			records=[
				device_adapter.RawPunchRecord("307", datetime(2099, 5, 5, 12, 0, 0), 0, 1, 8),
				device_adapter.RawPunchRecord("308", datetime(2019, 12, 31, 23, 59, 59), 0, 1, 9),
			],
			device_time=ref_now + timedelta(minutes=5),
		)
		res_bad = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake_only_bad,
			reference_now=ref_now + timedelta(minutes=5),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_bad.status, "Partial")
		self.assertEqual(res_bad.records_new, 0)
		self.assertEqual(res_bad.records_failed, 2)
		self.assertEqual(res_bad.watermark_after, "2026-12-22 09:45:00")

	# ------------------------------------------------------------------
	# 7. Failed Connections Preserve Watermark, Redact Secrets & Recover Cleanly
	# ------------------------------------------------------------------
	def test_failed_device_connections_preserve_watermark_and_redact_secrets(self):
		dev = self._create_device("NETFAIL", comm_key=456789)
		existing_wm = datetime(2026, 12, 22, 8, 30, 0)
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", existing_wm)

		failure_cases = [
			(
				"fail_on_connect",
				device_adapter.DeviceNetworkError("Connection refused to 192.168.10.201:4370"),
				"DEVICE_NETWORK_ERROR",
			),
			(
				"fail_on_connect",
				device_adapter.DeviceTimeoutError("Socket timed out after 30s"),
				"DEVICE_TIMEOUT",
			),
			(
				"fail_on_connect",
				device_adapter.DeviceAuthError("Unauthenticated: comm_key=456789 password=topsecret"),
				"DEVICE_AUTH_FAILED",
			),
			(
				"fail_on_attendance",
				device_adapter.DeviceProtocolError("Unexpected packet header while reading attlog"),
				"DEVICE_PROTOCOL_ERROR",
			),
		]

		for fail_kwarg, exc, expected_code in failure_cases:
			fake = self._make_fake_adapter(dev, **{fail_kwarg: exc})
			res = zk_pull.pull_device_punches(
				dev.name,
				adapter=fake,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
				site_timezone="Asia/Kabul",
			)
			self.assertEqual(res.status, "Failed")
			self.assertEqual(res.outcome_code, expected_code)
			self.assertEqual(res.watermark_after, "2026-12-22 08:30:00")
			self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Offline")
			if fail_kwarg == "fail_on_attendance":
				self.assertIn("disconnect", fake.method_calls)

			last_err = frappe.db.get_value("Biometric Device", dev.name, "last_error") or ""
			self.assertNotIn("456789", last_err)
			self.assertNotIn("topsecret", last_err)

		# Recovery pull succeeds and advances watermark
		recovery_fake = self._make_fake_adapter(
			dev,
			records=[
				device_adapter.RawPunchRecord("401", datetime(2026, 12, 22, 9, 55, 0), 0, 1, 10),
			],
			device_time=datetime(2026, 12, 22, 10, 5, 0),
		)
		res_ok = zk_pull.pull_device_punches(
			dev.name,
			adapter=recovery_fake,
			reference_now=datetime(2026, 12, 22, 10, 5, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_ok.status, "Success")
		self.assertEqual(res_ok.records_new, 1)
		self.assertEqual(res_ok.watermark_after, "2026-12-22 09:55:00")
		self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Online")

	def test_partial_db_insert_failure_prevents_watermark_advancement(self):
		"""If staging fails unexpectedly on any valid punch, watermark must NOT advance."""
		dev = self._create_device("DBFAIL")
		initial_wm = datetime(2026, 12, 22, 8, 0, 0)
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", initial_wm)

		records = [
			device_adapter.RawPunchRecord("501", datetime(2026, 12, 22, 9, 0, 0), 0, 1, 1),
			device_adapter.RawPunchRecord("502", datetime(2026, 12, 22, 9, 10, 0), 0, 1, 2),
		]
		orig_stage = zk_pull._stage_single_punch

		def flaky_stage(device_doc, prepared):
			if prepared.device_user_id == "502":
				raise RuntimeError("Simulated transient DB write error")
			return orig_stage(device_doc, prepared)

		with patch.object(zk_pull, "_stage_single_punch", side_effect=flaky_stage):
			res = zk_pull.pull_device_punches(
				dev.name,
				adapter=self._make_fake_adapter(dev, records=records, device_time=datetime(2026, 12, 22, 9, 15, 0)),
				reference_now=datetime(2026, 12, 22, 9, 15, 0),
				site_timezone="Asia/Kabul",
			)

		self.assertEqual(res.status, "Partial")
		self.assertEqual(res.records_new, 1)
		self.assertEqual(res.records_failed, 1)
		# Watermark stays at 08:00:00 so PIN 502 will be retried on next pull
		self.assertEqual(res.watermark_after, "2026-12-22 08:00:00")

	# ------------------------------------------------------------------
	# 8. Concurrent Pull Redis Lock Contention & DB Duplicate Race
	# ------------------------------------------------------------------
	def test_concurrent_pull_redis_lock_and_db_duplicate_race(self):
		dev = self._create_device("CONC")
		fake = self._make_fake_adapter(
			dev,
			records=[
				device_adapter.RawPunchRecord("601", datetime(2026, 12, 22, 9, 0, 0), 0, 1, 1),
			],
		)

		# Hold the exact site-scoped per-device lock to simulate a concurrent worker
		with locks.site_redis_lock(f"device_pull::{dev.name}", timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_contended = zk_pull.pull_device_punches(
				dev.name,
				adapter=fake,
				reference_now=datetime(2026, 12, 22, 9, 5, 0),
				site_timezone="Asia/Kabul",
			)

		self.assertEqual(res_contended.status, "Skipped")
		self.assertEqual(res_contended.outcome_code, "LOCK_CONTENDED")
		self.assertEqual(fake.method_calls, [])

		# Simulate a DB duplicate race occurring after batched dedup check
		res_first = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=datetime(2026, 12, 22, 9, 5, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_first.records_new, 1)

		# Force _find_existing_punch_uids to return empty so _stage_single_punch hits real MariaDB 1062
		with patch.object(zk_pull, "_find_existing_punch_uids", return_value=set()):
			res_race = zk_pull.pull_device_punches(
				dev.name,
				adapter=fake,
				reference_now=datetime(2026, 12, 22, 9, 6, 0),
				site_timezone="Asia/Kabul",
			)
		self.assertEqual(res_race.status, "Success")
		self.assertEqual(res_race.records_new, 0)
		self.assertEqual(res_race.records_duplicate, 1)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 1)

	# ------------------------------------------------------------------
	# 9. PyZKDeviceAdapter Lazy Import, ommit_ping=True, & Read-Only Contract
	# ------------------------------------------------------------------
	def test_pyzk_adapter_lazy_import_ommit_ping_and_strictly_readonly(self):
		# Ensure BiometricDeviceAdapter and PyZKDeviceAdapter expose ZERO mutating methods
		for forbidden in device_adapter.FORBIDDEN_DEVICE_MUTATION_METHODS:
			self.assertFalse(hasattr(device_adapter.BiometricDeviceAdapter, forbidden))
			self.assertFalse(hasattr(device_adapter.PyZKDeviceAdapter, forbidden))

		# Spy fake ZK class (no sockets, no network)
		init_kwargs_log: list[dict] = []
		conn_calls: list[str] = []

		class SpyZKConn:
			users = 12
			users_cap = 2000
			records = 345
			rec_cap = 80000
			fingers = 24
			fingers_cap = 2000

			def __init__(self):
				self._read_sizes_calls = 0

			def get_serialnumber(self):
				conn_calls.append("get_serialnumber")
				return "K70-SPY-SN"

			def get_firmware_version(self):
				conn_calls.append("get_firmware_version")
				return "Ver 6.60 SIM"

			def get_platform(self):
				conn_calls.append("get_platform")
				return "ZMM_SIM"

			def get_device_name(self):
				conn_calls.append("get_device_name")
				return "K70"

			def get_mac(self):
				conn_calls.append("get_mac")
				return "00:11:22:33:44:55"

			def read_sizes(self):
				conn_calls.append("read_sizes")
				self._read_sizes_calls += 1
				# First call serves get_capacity() (asserts 345 records / 12 users); subsequent calls serve
				# get_attendance_records() and get_enrolled_users() matching the 1-record raw buffers.
				self.records = 345 if self._read_sizes_calls == 1 else 1
				self.users = 12 if self._read_sizes_calls == 1 else 1
				return True

			def get_time(self):
				conn_calls.append("get_time")
				return datetime(2026, 12, 22, 10, 0, 0)

			def read_with_buffer(self, command, fct=0, ext=0):
				import struct
				from jahan_kodak.biometric import zk_protocol

				conn_calls.append("read_with_buffer")
				if command == zk_protocol.CMD_USERTEMP_RRQ:
					user_rec = struct.pack(
						"<HB8s24sIx7sx24s",
						1,
						0,
						b"\x00" * 8,
						b"Test Staff".ljust(24, b"\x00"),
						0,
						b"".ljust(7, b"\x00"),
						b"888".ljust(24, b"\x00"),
					)
					ubuf = struct.pack("<I", len(user_rec)) + user_rec
					self.users = 1
					return ubuf, len(ubuf)
				ts_bytes = struct.pack("<I", zk_protocol.encode_zk_time(datetime(2026, 12, 22, 9, 30, 0)))
				rec = struct.pack("<H24sB4sB8s", 1, b"888".ljust(24, b"\x00"), 1, ts_bytes, 0, b"\x00" * 8)
				buf = struct.pack("<I", len(rec)) + rec
				return buf, len(buf)

			def get_users(self):
				conn_calls.append("get_users")
				raise AssertionError("Production PyZKDeviceAdapter.get_enrolled_users must use zero-copy read_with_buffer")

			def disconnect(self):
				conn_calls.append("disconnect")
				return True

		class SpyZK:
			def __init__(self, **kwargs):
				init_kwargs_log.append(kwargs)

			def connect(self):
				conn_calls.append("connect")
				return SpyZKConn()

		spy_errors = {
			"ZKError": RuntimeError,
			"ZKErrorConnection": ConnectionError,
			"ZKErrorResponse": ValueError,
			"ZKNetworkError": OSError,
		}

		cfg = device_adapter.DeviceConnectionConfig(
			ip_address="192.168.50.10",
			port=4370,
			comm_key=1234,
			timeout_seconds=15,
			force_udp=False,
		)
		adapter = device_adapter.PyZKDeviceAdapter(cfg)

		with patch.object(device_adapter.PyZKDeviceAdapter, "_import_zk", return_value=(SpyZK, spy_errors)):
			with adapter:
				ident = adapter.get_identity()
				cap = adapter.get_capacity()
				dev_time = adapter.get_device_time()
				punches = adapter.get_attendance_records()
				users = adapter.get_enrolled_users()

		self.assertEqual(len(init_kwargs_log), 1)
		self.assertTrue(init_kwargs_log[0]["ommit_ping"])
		self.assertEqual(init_kwargs_log[0]["ip"], "192.168.50.10")
		self.assertEqual(init_kwargs_log[0]["port"], 4370)
		self.assertEqual(init_kwargs_log[0]["password"], 1234)
		self.assertEqual(ident.serial_number, "K70-SPY-SN")
		self.assertEqual(cap.records, 345)
		self.assertEqual(cap.records_cap, 80000)
		self.assertEqual(dev_time.isoformat(), "2026-12-22T10:00:00+04:30")
		self.assertEqual(len(punches), 1)
		self.assertEqual(punches[0].device_user_id, "888")
		self.assertEqual(len(users), 1)
		self.assertEqual(users[0].user_id, "888")
		self.assertEqual(users[0].name, "Test Staff")
		self.assertNotIn("get_users", conn_calls)
		self.assertIn("disconnect", conn_calls)
		self.assertTrue(set(conn_calls).isdisjoint(device_adapter.FORBIDDEN_DEVICE_MUTATION_METHODS))

	# ------------------------------------------------------------------
	# 10. Whitelisted Endpoint RBAC & Manual Operations
	# ------------------------------------------------------------------
	def test_whitelisted_endpoints_rbac_and_manual_operations(self):
		dev = self._create_device("RBAC", comm_key=987654)
		active_emp = self._create_employee(pin=f"91{self._run_tag[:4]}", status="Active", suffix="ACT")
		left_emp = self._create_employee(pin=f"92{self._run_tag[:4]}", status="Left", suffix="LFT")

		hr_user = self._create_user_with_roles("hr", ["HR Manager"])
		branch_user = self._create_user_with_roles("br", ["Branch Manager"])
		sys_user = self._create_user_with_roles("sys", ["System Manager"])

		# Unauthorized roles (Guest, HR Manager, Branch Manager) MUST be rejected on all 3 endpoints
		for bad_user in ("Guest", hr_user, branch_user):
			frappe.set_user(bad_user)
			with self.assertRaises(frappe.PermissionError, msg=f"{bad_user} must be blocked on test_device_connection"):
				zk_pull.test_device_connection(dev.name)
			with self.assertRaises(frappe.PermissionError, msg=f"{bad_user} must be blocked on pull_device_punches_now"):
				zk_pull.pull_device_punches_now(dev.name)
			with self.assertRaises(frappe.PermissionError, msg=f"{bad_user} must be blocked on audit_device_users"):
				zk_pull.audit_device_users(dev.name)

		# System Manager succeeds cleanly with mocked adapter factory (no network calls)
		frappe.set_user(sys_user)

		def _fake_factory(conn_config):
			return self._make_fake_adapter(
				dev,
				records=[
					device_adapter.RawPunchRecord(active_emp.attendance_device_id, datetime(2026, 12, 22, 9, 0, 0), 0, 1, 1),
				],
				users=[
					device_adapter.EnrolledDeviceUser(1, active_emp.attendance_device_id, "Active Staff"),
					device_adapter.EnrolledDeviceUser(2, left_emp.attendance_device_id, "Left Staff"),
					device_adapter.EnrolledDeviceUser(3, "999999", "Unmapped Staff"),
				],
				device_time=datetime(2026, 12, 22, 10, 0, 0),
			)

		with patch.object(zk_pull, "_build_device_adapter", side_effect=_fake_factory):
			conn_res = zk_pull.test_device_connection(dev.name)
			self.assertTrue(conn_res["ok"])
			self.assertEqual(conn_res["serial_number"], dev.serial_number)
			self.assertNotIn("comm_key", conn_res)
			self.assertNotIn("987654", json.dumps(conn_res))

			pull_res = zk_pull.pull_device_punches_now(dev.name)
			self.assertEqual(pull_res["status"], "Success")
			self.assertEqual(pull_res["records_new"], 1)

			audit_res = zk_pull.audit_device_users(dev.name)
			self.assertTrue(audit_res["ok"])
			self.assertEqual(audit_res["total_enrolled_users"], 3)
			self.assertEqual(audit_res["mapped_active_count"], 1)
			self.assertEqual(audit_res["unmapped_count"], 1)
			self.assertEqual(audit_res["inactive_or_ambiguous_count"], 1)

	# ------------------------------------------------------------------
	# 11. Flash Capacity Warning & Disabled Device Guard
	# ------------------------------------------------------------------
	def test_flash_capacity_warning_and_disabled_device(self):
		self._set_branch_config(enabled=1, flash_capacity_warn_threshold=64000)
		dev = self._create_device("FLASH")

		high_cap = device_adapter.DeviceCapacity(
			users=150, users_cap=2000, records=65000, records_cap=80000, fingers=300, fingers_cap=2000
		)
		fake = self._make_fake_adapter(dev, capacity=high_cap, device_time=datetime(2026, 12, 22, 10, 0, 0))
		res = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertTrue(res.flash_warning)
		self.assertTrue(any("FLASH_CAPACITY_WARNING" in w for w in res.warnings))
		# Never deletes records from device
		self.assertNotIn("clear_attendance", fake.method_calls)
		self.assertNotIn("clear_data", fake.method_calls)

		# ZKTeco K70 (50,000 record capacity) MUST warn at 80% (40,000) even when config threshold is default 64,000
		k70_dev = self._create_device("K70CAP")
		k70_safe = device_adapter.DeviceCapacity(
			users=100, users_cap=3000, records=39999, records_cap=50000, fingers=200, fingers_cap=3000
		)
		res_k70_ok = zk_pull.pull_device_punches(
			k70_dev.name,
			adapter=self._make_fake_adapter(k70_dev, capacity=k70_safe, device_time=datetime(2026, 12, 22, 10, 0, 0)),
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_k70_ok.status, "Success")
		self.assertFalse(res_k70_ok.flash_warning)

		k70_warn = device_adapter.DeviceCapacity(
			users=100, users_cap=3000, records=40000, records_cap=50000, fingers=200, fingers_cap=3000
		)
		res_k70_warn = zk_pull.pull_device_punches(
			k70_dev.name,
			adapter=self._make_fake_adapter(k70_dev, capacity=k70_warn, device_time=datetime(2026, 12, 22, 10, 5, 0)),
			reference_now=datetime(2026, 12, 22, 10, 5, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_k70_warn.status, "Success")
		self.assertTrue(res_k70_warn.flash_warning)
		self.assertTrue(
			any("FLASH_CAPACITY_WARNING" in w and "40000" in w and "capacity 50000" in w for w in res_k70_warn.warnings)
		)

		# Disabled device must be rejected before connecting
		disabled_dev = self._create_device("DISAB", enabled=0)
		disabled_fake = self._make_fake_adapter(disabled_dev)
		with self.assertRaises(frappe.ValidationError):
			zk_pull.pull_device_punches(disabled_dev.name, adapter=disabled_fake)
		self.assertEqual(disabled_fake.method_calls, [])
