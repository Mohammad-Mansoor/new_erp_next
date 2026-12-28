# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 3.2 automated tests for Cloud HQ Inbox & Watermark Core (inbox.py & watermark.py).

Verification scope:
- Runs strictly on ``development.localhost`` (never accesses ``branch01.local``).
- Covers Mode B durable Inbox ingestion, duplicate delivery, conflicting payload
  hash rejection (including post-D4 null payload_json), real two-connection
  MariaDB concurrent insertion race handling, durable Processing/Retry/Processed/
  Dead Letter transitions, lease claiming/expiration/recovery, stale-worker
  fencing rollback, transaction rollback on HR failure, Direct Push two-phase
  TX #1/TX #2 durability, HR business exception preservation, Dead Letter
  preservation & System Manager RBAC recovery, monotonic Cloud & Branch watermarks,
  out-of-order event processing, late-arriving historical USB punches + audit
  history recording, Shift Type isolation, stale device detection, and zero
  HTTP endpoint exposure in Step 3.2.
- Cleans up all created database records and restores Attendance Sync Config.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import frappe
import pymysql
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import constants, inbox, locks, processor, watermark


class TestBiometricPhase3CloudCore(FrappeTestCase):
	"""Comprehensive Step 3.2 verification of Cloud Inbox & Watermark services."""

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_redis_keys: list[str] = []

		cfg = frappe.get_single("Attendance Sync Config")
		self._orig_cfg = {
			"enabled": cfg.enabled,
			"server_role": cfg.server_role,
			"branch": cfg.branch,
			"branch_id": cfg.branch_id,
			"cloud_url": cfg.cloud_url,
			"api_key": cfg.api_key,
			"api_secret": cfg.get_password("api_secret", raise_exception=False),
			"delivery_mode": cfg.delivery_mode,
			"default_debounce_minutes": cfg.default_debounce_minutes,
			"max_retry_attempts": cfg.max_retry_attempts,
			"pull_safety_overlap_minutes": cfg.pull_safety_overlap_minutes,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
			"watermark_interval_minutes": cfg.watermark_interval_minutes,
		}
		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")
		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 0)

		self.company = (
			frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
			or frappe.db.get_value("Company", {}, "name")
		)
		if not self.company:
			raise RuntimeError("No Company found on development.localhost test site.")

		self.branch_id = f"CLD_BR_{self._run_tag}"
		self.other_branch_id = f"CLD_OTHER_{self._run_tag}"
		self.branch_name = self._create_branch(self.branch_id)
		self.other_branch_name = self._create_branch(self.other_branch_id)
		self._ref_now = datetime(2026, 12, 23, 18, 0, 0)

		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, max_retry_attempts=3)
		frappe.db.commit()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback()

		# Clean up all Inbox, Outbox, Punch Log, Employee Checkin, and Run Log records tied to this test run.
		sn_pattern = f"SN-CLD-{self._run_tag}%"
		for dt, field in (
			("Attendance Sync Inbox", "device_serial_number"),
			("Attendance Sync Outbox", "device_serial_number"),
			("Biometric Punch Log", "device_serial_number"),
			("Employee Checkin", "device_id"),
		):
			frappe.db.sql(f"DELETE FROM `tab{dt}` WHERE `{field}` LIKE %s", (sn_pattern,))

		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `branch_id` IN (%s, %s) OR `message` LIKE %s",
			(self.branch_id, self.other_branch_id, f"%{self._run_tag}%"),
		)
		# Also delete any generic Cloud Inbox Process run logs created during this test window
		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `run_type` = %s AND `branch_id` = ''",
			(inbox.RUN_TYPE_CLOUD_INBOX_PROCESS,),
		)

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			elif dt == "User":
				frappe.db.delete("Has Role", {"parent": name, "parenttype": "User"})
			frappe.db.delete(dt, {"name": name})

		for key in self._created_redis_keys:
			frappe.cache.delete(key)

		cfg = frappe.get_single("Attendance Sync Config")
		for field, val in self._orig_cfg.items():
			if field == "api_secret":
				if val:
					cfg.api_secret = val
			else:
				cfg.set(field, val)
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)
		if not self._orig_cfg.get("api_secret"):
			frappe.db.sql(
				"DELETE FROM `__Auth` WHERE `doctype` = 'Attendance Sync Config' "
				"AND `name` = 'Attendance Sync Config' AND `fieldname` = 'api_secret'"
			)

		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", self._orig_geo or 0)
		frappe.db.commit()
		super().tearDown()

	def _track(self, doctype: str, name: str) -> str:
		self._created_docs.append((doctype, name))
		return name

	def _create_branch(self, name: str) -> str:
		doc_data: dict[str, Any] = {"doctype": "Branch", "branch": name}
		if frappe.get_meta("Branch").has_field("custom_company"):
			doc_data["custom_company"] = self.company
		doc = frappe.get_doc(doc_data).insert(ignore_permissions=True)
		return self._track("Branch", doc.name)

	def _set_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_CLOUD,
		max_retry_attempts: int = 3,
		debounce_minutes: int = 5,
		stale_minutes: int = 120,
		pull_overlap: int = 10,
		branch_id: str | None = None,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = self.branch_name if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.branch_id = branch_id if branch_id is not None else (
			self.branch_id if server_role == constants.SERVER_ROLE_BRANCH else ""
		)
		cfg.default_debounce_minutes = debounce_minutes
		cfg.max_retry_attempts = max_retry_attempts
		cfg.stale_device_alert_minutes = stale_minutes
		cfg.pull_safety_overlap_minutes = pull_overlap
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-CLD-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"SN-CLD-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.50.201",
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

	def _create_employee(
		self,
		*,
		pin: str,
		status: str = "Active",
		suffix: str = "A",
	) -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"CloudCore{suffix}_{self._run_tag}",
				"employee_number": f"CC-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1994-05-10",
				"date_of_joining": "2025-01-01",
				"company": self.company,
				"branch": self.branch_name,
				"status": "Active",
				"attendance_device_id": pin,
			}
		).insert(ignore_permissions=True)
		if status != "Active":
			frappe.db.set_value("Employee", doc.name, "status", status)
			doc.reload()
		self._track("Employee", doc.name)
		return doc

	def _create_shift_type(self, suffix: str = "S1", last_sync: str = "2026-12-20 00:00:00"):
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": f"_JK_CLD_SHIFT_{self._run_tag}_{suffix}",
				"start_time": "08:00:00",
				"end_time": "17:00:00",
				"begin_check_in_before_shift_start_time": 120,
				"allow_check_out_after_shift_end_time": 120,
				"enable_auto_attendance": 1,
				"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
				"working_hours_calculation_based_on": "First Check-in and Last Check-out",
				"process_attendance_after": "2026-12-01",
				"last_sync_of_checkin": last_sync,
			}
		).insert(ignore_permissions=True)
		self._track("Shift Type", doc.name)
		return doc

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"cld_core_{self._run_tag.lower()}_{suffix}@example.invalid"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"CloudCoreUser{suffix}",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		self._track("User", doc.name)
		return email

	def _make_event(
		self,
		*,
		device_serial: str,
		pin: str,
		punch_time: datetime | str,
		branch_id: str | None = None,
		punch_state_code: int = 0,
		verify_type_code: int = 1,
		branch_source_channel: str = "LAN Pull",
		raw_payload: str | None = None,
		include_hash: bool = True,
	) -> dict[str, Any]:
		bid = branch_id or self.branch_id
		uid = constants.compute_punch_uid(device_serial, pin, punch_time)
		canonical = inbox.build_canonical_event_dict(
			branch_id=bid,
			device_serial_number=device_serial,
			device_user_id=pin,
			punch_time=punch_time,
			punch_state_code=punch_state_code,
			verify_type_code=verify_type_code,
			branch_source_channel=branch_source_channel,
			raw_payload=raw_payload,
		)
		ev: dict[str, Any] = {
			"event_id": uid,
			"punch_uid": uid,
			**canonical,
		}
		if include_hash:
			ev["payload_hash"] = inbox.compute_event_payload_hash(canonical)
		return ev

	def _open_second_db_conn(self) -> pymysql.Connection:
		conf = frappe.conf
		return pymysql.connect(
			host=conf.get("db_host") or "127.0.0.1",
			port=int(conf.get("db_port") or 3306),
			user=conf.get("db_user") or conf.get("db_name"),
			password=conf.get("db_password") or "",
			database=conf.get("db_name"),
			charset="utf8mb4",
			autocommit=False,
		)

	# ------------------------------------------------------------------
	# 1. Mode B Ingestion, Duplicate Delivery, Payload Conflict (Pre & Post D4), D1 Ownership
	# ------------------------------------------------------------------
	def test_inbox_insertion_duplicate_payload_conflict_and_d1_ownership(self):
		dev = self._create_device("ING01")
		other_dev = self._create_device("OTHER", branch=self.other_branch_name, branch_id=self.other_branch_id)
		unregistered_sn = f"SN-CLD-{self._run_tag}-UNREG"
		punch_ts = datetime(2026, 12, 23, 8, 30, 0)

		ev1 = self._make_event(device_serial=dev.serial_number, pin="1001", punch_time=punch_ts)
		ev_unreg = self._make_event(device_serial=unregistered_sn, pin="1002", punch_time=punch_ts)
		ev_other_dev = self._make_event(
			device_serial=other_dev.serial_number, pin="1003", punch_time=punch_ts, branch_id=self.branch_id
		)
		ev_bad_uid = dict(ev1, event_id="BIO-ffffffffffffffffffffffff")
		ev_bad_hash = dict(ev1, payload_hash="0" * 64)

		# Batch ingest with mixed valid, D1 unregistered, cross-branch device, bad UID, and bad hash
		batch = inbox.ingest_inbox_batch(
			self.branch_id,
			[ev1, ev_unreg, ev_other_dev, ev_bad_uid, ev_bad_hash],
			batch_id=f"BATCH-{self._run_tag}",
			received_at=self._ref_now,
		)
		frappe.db.commit()

		self.assertEqual(batch["accepted"], 2)
		self.assertEqual(batch["duplicates"], 0)
		self.assertEqual(batch["rejected"], 3)
		by_idx = batch["results"]
		self.assertEqual(by_idx[0]["status"], "ACCEPTED")
		self.assertEqual(by_idx[1]["status"], "ACCEPTED")
		self.assertFalse(by_idx[1]["device_registered"])
		self.assertIn("DEVICE_NOT_REGISTERED_ON_CLOUD", by_idx[1]["warning"] or "")
		self.assertEqual(by_idx[2]["error_code"], "DEVICE_BRANCH_MISMATCH")
		self.assertEqual(by_idx[3]["error_code"], "INVALID_PUNCH_UID")
		self.assertEqual(by_idx[4]["error_code"], "PAYLOAD_HASH_MISMATCH")

		# Verify D1 unregistered punch was durably preserved with device=None
		unreg_row = frappe.get_doc("Attendance Sync Inbox", ev_unreg["event_id"])
		self.assertIsNone(unreg_row.device)
		self.assertEqual(unreg_row.device_serial_number, unregistered_sn)
		self.assertEqual(unreg_row.branch_id, self.branch_id)
		self.assertEqual(unreg_row.status, constants.INBOX_STATUS_RECEIVED)

		# 1. Identical duplicate delivery -> idempotent DUPLICATE_INBOX
		dup_res = inbox.ingest_inbox_event(self.branch_id, ev1, received_at=self._ref_now)
		self.assertEqual(dup_res["status"], "DUPLICATE_INBOX")
		self.assertEqual(dup_res["inbox_id"], ev1["event_id"])
		self.assertEqual(frappe.db.count("Attendance Sync Inbox", {"name": ev1["event_id"]}), 1)

		# 2. Same event_id with CONFLICTING payload (changed punch_state_code 0 -> 1) -> PAYLOAD_CONFLICT
		ev1_conflict = self._make_event(
			device_serial=dev.serial_number,
			pin="1001",
			punch_time=punch_ts,
			punch_state_code=1,
		)
		self.assertEqual(ev1_conflict["event_id"], ev1["event_id"])
		self.assertNotEqual(ev1_conflict["payload_hash"], ev1["payload_hash"])

		conflict_res = inbox.ingest_inbox_event(self.branch_id, ev1_conflict, received_at=self._ref_now)
		self.assertEqual(conflict_res["status"], "PERMANENT_REJECTED")
		self.assertEqual(conflict_res["error_code"], "PAYLOAD_CONFLICT")
		# Existing stored hash & payload MUST remain completely unaltered
		stored_after = frappe.get_doc("Attendance Sync Inbox", ev1["event_id"])
		self.assertEqual(stored_after.payload_hash, ev1["payload_hash"])
		self.assertEqual(json.loads(stored_after.payload_json)["punch_state_code"], 0)

		# 3. Post-D4 retention conflict detection: even after payload_json is NULLed on a Processed row,
		# payload_hash is retained forever so conflicting redelivery is STILL rejected!
		frappe.db.set_value(
			"Attendance Sync Inbox",
			ev1["event_id"],
			{"status": constants.INBOX_STATUS_PROCESSED, "payload_json": None},
		)
		frappe.db.commit()
		post_d4_dup = inbox.ingest_inbox_event(self.branch_id, ev1, received_at=self._ref_now)
		self.assertEqual(post_d4_dup["status"], "DUPLICATE_INBOX")
		post_d4_conflict = inbox.ingest_inbox_event(self.branch_id, ev1_conflict, received_at=self._ref_now)
		self.assertEqual(post_d4_conflict["status"], "PERMANENT_REJECTED")
		self.assertEqual(post_d4_conflict["error_code"], "PAYLOAD_CONFLICT")

	# ------------------------------------------------------------------
	# 2. Real Two-Connection MariaDB Concurrent Insertion Race Handling
	# ------------------------------------------------------------------
	def test_concurrent_two_connection_inbox_insertion_race(self):
		dev = self._create_device("RACE01")
		frappe.db.commit()

		punch_ts = datetime(2026, 12, 23, 9, 15, 0)
		ev = self._make_event(device_serial=dev.serial_number, pin="2001", punch_time=punch_ts)
		ev_conflict = self._make_event(
			device_serial=dev.serial_number, pin="2001", punch_time=punch_ts, punch_state_code=1
		)

		# Start Conn 1's snapshot BEFORE Conn 2 commits the same event_id
		frappe.db.sql("SELECT COUNT(*) FROM `tabAttendance Sync Inbox` WHERE `name` = %s", (ev["event_id"],))

		conn2 = self._open_second_db_conn()
		try:
			with conn2.cursor() as cur:
				now_str = constants.format_punch_time(self._ref_now)
				cur.execute(
					"""
					INSERT INTO `tabAttendance Sync Inbox`
					(`name`, `creation`, `modified`, `modified_by`, `owner`, `docstatus`, `idx`,
					 `event_id`, `branch_id`, `branch`, `device_serial_number`, `device`,
					 `delivery_mode`, `punch_time`, `status`, `received_at`, `payload_hash`, `payload_json`)
					VALUES (%s, %s, %s, 'Administrator', 'Administrator', 0, 0,
					        %s, %s, %s, %s, %s, 'Local Queue Sync', %s, 'Received', %s, %s, %s)
					""",
					(
						ev["event_id"],
						now_str,
						now_str,
						ev["event_id"],
						self.branch_id,
						self.branch_name,
						dev.serial_number,
						dev.name,
						constants.format_punch_time(punch_ts),
						now_str,
						ev["payload_hash"],
						constants.canonical_json_bytes(
							inbox.build_canonical_event_dict(
								branch_id=self.branch_id,
								device_serial_number=dev.serial_number,
								device_user_id="2001",
								punch_time=punch_ts,
							)
						).decode("utf-8"),
					),
				)
			conn2.commit()
		finally:
			conn2.close()

		# Conn 1's MVCC snapshot cannot see Conn 2's row via plain SELECT, so INSERT hits 1062;
		# ingest_inbox_event MUST catch 1062, rollback savepoint, and read Conn 2's row via LOCK IN SHARE MODE!
		race_dup = inbox.ingest_inbox_event(self.branch_id, ev, received_at=self._ref_now)
		self.assertEqual(race_dup["status"], "DUPLICATE_INBOX")
		self.assertEqual(race_dup["inbox_status"], constants.INBOX_STATUS_RECEIVED)

		# Conflicting payload hitting the same 1062 race MUST detect PAYLOAD_CONFLICT via LOCK IN SHARE MODE!
		race_conflict = inbox.ingest_inbox_event(self.branch_id, ev_conflict, received_at=self._ref_now)
		self.assertEqual(race_conflict["status"], "PERMANENT_REJECTED")
		self.assertEqual(race_conflict["error_code"], "PAYLOAD_CONFLICT")
		frappe.db.commit()

	# ------------------------------------------------------------------
	# 3. Claiming, Lease Expiration Recovery & Stale Worker Fencing Rollback
	# ------------------------------------------------------------------
	def test_lease_expiration_recovery_and_stale_worker_fencing_rollback(self):
		dev = self._create_device("FENCE01")
		emp = self._create_employee(pin="3001", suffix="FNC")
		frappe.db.commit()

		punch_ts = datetime(2026, 12, 23, 8, 45, 0)
		ev = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=punch_ts)
		ing = inbox.ingest_inbox_event(self.branch_id, ev, received_at=self._ref_now)
		self.assertEqual(ing["status"], "ACCEPTED")
		frappe.db.commit()

		# Worker A claims row with short lease and stalls past expiration
		token_a, names_a = locks.claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=(constants.INBOX_STATUS_RECEIVED,),
			locked_status=constants.INBOX_STATUS_PROCESSING,
			worker_id="worker_a",
			lease_seconds=30,
			limit=10,
			now_dt=self._ref_now - timedelta(minutes=5),
		)
		frappe.db.commit()
		self.assertEqual(names_a, [ev["event_id"]])

		# Lease has expired -> reclaim_expired_leases resets row to Retry, then Worker B claims with token_b
		reclaimed = locks.reclaim_expired_leases(
			"Attendance Sync Inbox",
			locked_status=constants.INBOX_STATUS_PROCESSING,
			reset_status=constants.INBOX_STATUS_RETRY,
			now_dt=self._ref_now,
		)
		self.assertEqual(reclaimed, 1)
		token_b, names_b = locks.claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=(constants.INBOX_STATUS_RECEIVED, constants.INBOX_STATUS_RETRY),
			locked_status=constants.INBOX_STATUS_PROCESSING,
			worker_id="worker_b",
			lease_seconds=180,
			limit=10,
			now_dt=self._ref_now,
		)
		frappe.db.commit()
		self.assertEqual(names_b, [ev["event_id"]])
		self.assertNotEqual(token_a, token_b)

		# Stale Worker A wakes up and runs process_single_claimed_inbox_row with stale token_a!
		stale_res = inbox.process_single_claimed_inbox_row(
			ev["event_id"],
			token_a,
			reference_now=self._ref_now,
		)
		self.assertEqual(stale_res["outcome"], "FENCED_OUT")

		# CRITICAL INVARIANT: Worker A MUST have rolled back ALL uncommitted Checkin & Punch Log writes!
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 0)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"name": ev["event_id"]}), 0)
		inbox_row = frappe.get_doc("Attendance Sync Inbox", ev["event_id"])
		self.assertEqual(inbox_row.status, constants.INBOX_STATUS_PROCESSING)
		self.assertEqual(inbox_row.claim_token, token_b)
		self.assertEqual(inbox_row.locked_by, "worker_b")

		# Now legitimate Worker B completes cleanly with token_b -> exactly 1 Employee Checkin created!
		ok_res = inbox.process_single_claimed_inbox_row(
			ev["event_id"],
			token_b,
			reference_now=self._ref_now,
		)
		self.assertEqual(ok_res["outcome"], "PROCESSED")
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)
		inbox_row.reload()
		self.assertEqual(inbox_row.status, constants.INBOX_STATUS_PROCESSED)
		self.assertEqual(inbox_row.punch_log, ev["event_id"])
		self.assertIsNotNone(inbox_row.employee_checkin)

	# ------------------------------------------------------------------
	# 4. Transaction Rollback on Failure, Retry Backoff & Dead Letter Preservation/Recovery
	# ------------------------------------------------------------------
	def test_transaction_rollback_retry_backoff_dead_letter_and_rbac_recovery(self):
		dev = self._create_device("ROLL01")
		emp = self._create_employee(pin="4001", suffix="RLB")
		frappe.db.commit()

		punch_ts = datetime(2026, 12, 23, 9, 0, 0)
		ev = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=punch_ts)
		inbox.ingest_inbox_event(self.branch_id, ev, received_at=self._ref_now)
		frappe.db.commit()

		# Simulate unexpected error AFTER Employee Checkin insert (inside check_and_record_late_arrival)
		# to prove TX #2 rolls back Employee Checkin AND never marks Inbox Processed!
		with patch.object(inbox, "check_and_record_late_arrival", side_effect=RuntimeError("Simulated DB crash")):
			run1 = inbox.process_inbox_batch(
				reference_now=self._ref_now,
				rand_fn=lambda: 0.5,
				max_batches=1,
			)

		self.assertEqual(run1["retried"], 1)
		self.assertEqual(run1["processed"], 0)
		# Zero orphan Employee Checkin or Biometric Punch Log survived rollback!
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 0)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"name": ev["event_id"]}), 0)

		row = frappe.get_doc("Attendance Sync Inbox", ev["event_id"])
		self.assertEqual(row.status, constants.INBOX_STATUS_RETRY)
		self.assertEqual(row.retry_count, 1)
		self.assertEqual(constants.normalize_punch_time(row.next_retry_at), self._ref_now + timedelta(seconds=30))
		self.assertIn("Simulated DB crash", row.last_error or "")
		# Watermark MUST NOT advance when processing failed!
		self.assertIsNone(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark"))

		# Exhaust retries (max_retry_attempts=3) -> escalates cleanly to Dead Letter
		with patch.object(inbox, "check_and_record_late_arrival", side_effect=RuntimeError("Persistent fault")):
			run2 = inbox.process_inbox_batch(reference_now=self._ref_now + timedelta(minutes=2), rand_fn=lambda: 0.5, max_batches=1)
			run3 = inbox.process_inbox_batch(reference_now=self._ref_now + timedelta(minutes=5), rand_fn=lambda: 0.5, max_batches=1)

		self.assertEqual(run2["retried"], 1)
		self.assertEqual(run3["dead_lettered"], 1)
		row.reload()
		self.assertEqual(row.status, constants.INBOX_STATUS_DEAD_LETTER)
		self.assertEqual(row.retry_count, 3)
		self.assertIsNotNone(row.payload_json)  # Dead Letter payload is strictly preserved!

		# Normal process_inbox_batch MUST NOT auto-retry or delete Dead Letter rows
		run4 = inbox.process_inbox_batch(reference_now=self._ref_now + timedelta(hours=1), max_batches=1)
		self.assertEqual(run4["claimed"], 0)
		self.assertTrue(frappe.db.exists("Attendance Sync Inbox", ev["event_id"]))

		# Dead Letter recovery RBAC: Guest, HR Manager, Branch Manager MUST be rejected
		sys_user = self._create_user_with_roles("sys", ["System Manager"])
		hr_user = self._create_user_with_roles("hr", ["HR Manager"])
		br_user = self._create_user_with_roles("br", ["Branch Manager"])
		frappe.db.commit()

		for forbidden in ("Guest", hr_user, br_user):
			frappe.set_user(forbidden)
			with self.assertRaises(frappe.PermissionError):
				inbox.retry_failed_inbox_entries(event_ids=[ev["event_id"]])

		# System Manager recovers Dead Letter safely keeping exact event_id
		frappe.set_user(sys_user)
		rec = inbox.retry_failed_inbox_entries(
			event_ids=[ev["event_id"]],
			note=f"Recovered after fix {self._run_tag}",
		)
		frappe.db.commit()
		self.assertEqual(rec["recovered_count"], 1)
		self.assertEqual(rec["recovered_event_ids"], [ev["event_id"]])
		row.reload()
		self.assertEqual(row.status, constants.INBOX_STATUS_RECEIVED)
		self.assertEqual(row.retry_count, 0)

		# Now root cause is resolved -> normal worker processes cleanly into 1 Employee Checkin!
		frappe.set_user("Administrator")
		run5 = inbox.process_inbox_batch(reference_now=self._ref_now + timedelta(hours=1, minutes=1), max_batches=1)
		self.assertEqual(run5["processed"], 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)
		row.reload()
		self.assertEqual(row.status, constants.INBOX_STATUS_PROCESSED)

		# Calling retry_failed_inbox_entries on an already-Processed row MUST skip it (prevent duplicate processing!)
		frappe.set_user(sys_user)
		rec_again = inbox.retry_failed_inbox_entries(event_ids=[ev["event_id"]])
		self.assertEqual(rec_again["recovered_count"], 0)
		self.assertEqual(len(rec_again["skipped"]), 1)
		self.assertIn("STATUS_NOT_RECOVERABLE:Processed", rec_again["skipped"][0]["reason"])
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

	# ------------------------------------------------------------------
	# 5. Direct Push Two-Phase Durability (Crash After TX #1, After TX #2, TX #2 Fault, Fencing)
	# ------------------------------------------------------------------
	def test_direct_push_two_phase_durability_crash_and_duplicate_reconciliation(self):
		dev = self._create_device("DIR01")
		emp = self._create_employee(pin="5001", suffix="DIR")
		frappe.db.commit()

		# Scenario A: Happy path + idempotent duplicate re-submission (simulating HTTP timeout after TX #2 commit)
		ts_a = datetime(2026, 12, 23, 8, 0, 0)
		ev_a = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts_a)
		res_a1 = inbox.capture_and_process_direct_event(self.branch_id, ev_a, reference_now=self._ref_now)
		self.assertEqual(res_a1["status"], "PROCESSED")
		self.assertIsNotNone(res_a1["employee_checkin"])
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# Branch retries same Direct Push after lost HTTP response -> returns stored outcome, ZERO duplicate checkins!
		res_a2 = inbox.capture_and_process_direct_event(self.branch_id, ev_a, reference_now=self._ref_now)
		self.assertEqual(res_a2["status"], "PROCESSED")
		self.assertEqual(res_a2["employee_checkin"], res_a1["employee_checkin"])
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# Conflicting payload on Direct Push for same event_id -> PAYLOAD_CONFLICT
		ev_a_conflict = self._make_event(
			device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts_a, punch_state_code=1
		)
		res_a_conf = inbox.capture_and_process_direct_event(self.branch_id, ev_a_conflict, reference_now=self._ref_now)
		self.assertEqual(res_a_conf["status"], "PERMANENT_REJECTED")
		self.assertEqual(res_a_conf["error_code"], "PAYLOAD_CONFLICT")

		# Scenario B: Crash IMMEDIATELY after TX #1 commits (before TX #2 starts)
		ts_b = datetime(2026, 12, 23, 9, 0, 0)
		ev_b = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts_b)

		def _crash_after_tx1(_eid: str, _token: str) -> None:
			raise RuntimeError("Simulated sudden process kill after TX #1")

		with self.assertRaises(RuntimeError):
			inbox.capture_and_process_direct_event(
				self.branch_id,
				ev_b,
				lease_seconds=30,
				reference_now=self._ref_now - timedelta(minutes=5),
				after_tx1_hook=_crash_after_tx1,
			)

		# Row IS durably captured on Cloud HQ in Processing with lease, zero Checkin for ts_b yet!
		row_b = frappe.get_doc("Attendance Sync Inbox", ev_b["event_id"])
		self.assertEqual(row_b.status, constants.INBOX_STATUS_PROCESSING)
		self.assertEqual(row_b.delivery_mode, inbox.DELIVERY_MODE_INBOX_DIRECT)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# Background Inbox worker reclaims expired lease and finishes processing cleanly!
		rec_run = inbox.process_inbox_batch(reference_now=self._ref_now, max_batches=1)
		self.assertEqual(rec_run["reclaimed"], 1)
		self.assertEqual(rec_run["processed"], 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 2)

		# Scenario C: TX #2 unexpected deadlock/exception -> TX #1 durable row moves to Retry, returns ACCEPTED_QUEUED
		ts_c = datetime(2026, 12, 23, 10, 0, 0)
		ev_c = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts_c)
		with patch.object(inbox, "process_punch_on_cloud", side_effect=RuntimeError("Simulated MariaDB deadlock 1213")):
			res_c = inbox.capture_and_process_direct_event(
				self.branch_id,
				ev_c,
				reference_now=self._ref_now,
				rand_fn=lambda: 0.5,
			)
		self.assertEqual(res_c["status"], "ACCEPTED_QUEUED")
		self.assertEqual(res_c["inbox_status"], constants.INBOX_STATUS_RETRY)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 2)

		# Background Inbox worker processes deferred Retry once next_retry_at passes
		later_run = inbox.process_inbox_batch(reference_now=self._ref_now + timedelta(minutes=2), max_batches=1)
		self.assertEqual(later_run["processed"], 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 3)

		# Scenario D: Direct Push stale lease reclaimed between TX #1 and TX #2 -> TX #2 rolls back cleanly!
		ts_d = datetime(2026, 12, 23, 11, 0, 0)
		ev_d = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts_d)

		def _peer_steals_lease(eid: str, _old_token: str) -> None:
			frappe.db.sql(
				"UPDATE `tabAttendance Sync Inbox` SET `claim_token` = 'peer_new_token', `locked_by` = 'peer' WHERE `name` = %s",
				(eid,),
			)
			frappe.db.commit()

		res_d = inbox.capture_and_process_direct_event(
			self.branch_id,
			ev_d,
			reference_now=self._ref_now,
			after_tx1_hook=_peer_steals_lease,
		)
		self.assertEqual(res_d["status"], "ACCEPTED_QUEUED")
		self.assertEqual(res_d["outcome_code"], "LEASE_RECLAIMED_BY_PEER")
		# Rolled back -> ZERO Employee Checkin created for ts_d by fenced worker!
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 3)

	# ------------------------------------------------------------------
	# 6. HR Business Outcomes (Unmapped, Inactive, Debounce) Mark Inbox Processed
	# ------------------------------------------------------------------
	def test_hr_business_outcomes_complete_inbox_and_preserve_punch_logs(self):
		dev = self._create_device("BIZ01")
		emp_active = self._create_employee(pin="6001", status="Active", suffix="ACT")
		emp_left = self._create_employee(pin="6002", status="Left", suffix="LFT")
		frappe.db.commit()

		ev_ok = self._make_event(device_serial=dev.serial_number, pin=emp_active.attendance_device_id, punch_time=datetime(2026, 12, 23, 8, 0, 0))
		ev_deb = self._make_event(device_serial=dev.serial_number, pin=emp_active.attendance_device_id, punch_time=datetime(2026, 12, 23, 8, 2, 0))
		ev_unmapped = self._make_event(device_serial=dev.serial_number, pin="99999", punch_time=datetime(2026, 12, 23, 8, 5, 0))
		ev_left = self._make_event(device_serial=dev.serial_number, pin=emp_left.attendance_device_id, punch_time=datetime(2026, 12, 23, 8, 6, 0))

		inbox.ingest_inbox_batch(self.branch_id, [ev_ok, ev_deb, ev_unmapped, ev_left], received_at=self._ref_now)
		frappe.db.commit()

		run = inbox.process_inbox_batch(reference_now=self._ref_now, max_batches=1)
		self.assertEqual(run["processed"], 4)
		self.assertEqual(run["retried"], 0)
		self.assertEqual(run["dead_lettered"], 0)

		# All 4 Inbox rows are Processed; Cloud Punch Logs preserve exact business status!
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", ev_ok["event_id"], "status"), constants.PUNCH_STATUS_PROCESSED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", ev_deb["event_id"], "status"), constants.PUNCH_STATUS_DUPLICATE)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", ev_unmapped["event_id"], "status"), constants.PUNCH_STATUS_UNMAPPED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", ev_left["event_id"], "status"), constants.PUNCH_STATUS_INACTIVE)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp_active.name}), 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp_left.name}), 0)

	# ------------------------------------------------------------------
	# 7. Watermark Monotonicity, Unprocessed Gating, Out-of-Order & Shift Isolation
	# ------------------------------------------------------------------
	def test_watermark_monotonicity_out_of_order_and_never_touches_shift_type(self):
		shift_orig_sync = "2026-12-20 00:00:00"
		shift = self._create_shift_type("WM", last_sync=shift_orig_sync)
		dev = self._create_device("WM01")
		emp = self._create_employee(pin="7001", suffix="WMT")
		frappe.db.commit()

		t1 = datetime(2026, 12, 23, 8, 0, 0)
		t2 = datetime(2026, 12, 23, 9, 0, 0)
		t3 = datetime(2026, 12, 23, 9, 10, 0)

		ev1 = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=t1)
		ev2 = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=t2)
		ev3 = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=t3)

		# 1. Merely receiving events MUST NOT advance watermark
		inbox.ingest_inbox_batch(self.branch_id, [ev1, ev2, ev3], received_at=self._ref_now)
		frappe.db.commit()
		comp_recv = watermark.advance_cloud_watermark_from_processed_inbox(dev.serial_number, device_name=dev.name)
		self.assertFalse(comp_recv.advanced)
		self.assertIsNone(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark"))

		# 2. Claiming events (status=Processing) MUST NOT advance watermark
		tok1, _ = locks.claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=(constants.INBOX_STATUS_RECEIVED,),
			locked_status=constants.INBOX_STATUS_PROCESSING,
			worker_id="w_order",
			limit=3,
			now_dt=self._ref_now,
		)
		frappe.db.commit()
		comp_claim = watermark.advance_cloud_watermark_from_processed_inbox(dev.serial_number, device_name=dev.name)
		self.assertFalse(comp_claim.advanced)
		self.assertIsNone(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark"))

		# 3. Process OUT OF ORDER: t3 (09:10) finishes FIRST while t1 (08:00) and t2 (09:00) are still Processing!
		res3 = inbox.process_single_claimed_inbox_row(ev3["event_id"], tok1, reference_now=self._ref_now)
		self.assertEqual(res3["outcome"], "PROCESSED")
		# Watermark MUST NOT jump to 09:10 because 08:00 and 09:00 are still unprocessed!
		self.assertIsNone(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark"))

		# 4. Now t1 (08:00) finishes while t2 (09:00) is still Processing -> watermark advances ONLY to 08:00!
		res1 = inbox.process_single_claimed_inbox_row(ev1["event_id"], tok1, reference_now=self._ref_now)
		self.assertEqual(res1["outcome"], "PROCESSED")
		wm_after_t1 = constants.normalize_punch_time(
			frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")
		)
		self.assertEqual(wm_after_t1, t1)

		# 5. Finally t2 (09:00) finishes -> zero unprocessed rows left -> watermark jumps cleanly to 09:10!
		res2 = inbox.process_single_claimed_inbox_row(ev2["event_id"], tok1, reference_now=self._ref_now)
		self.assertEqual(res2["outcome"], "PROCESSED")
		wm_after_t2 = constants.normalize_punch_time(
			frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")
		)
		self.assertEqual(wm_after_t2, t3)

		# 6. Phase 3 MUST NEVER modify Shift Type.last_sync_of_checkin (Phase 4 boundary!)
		shift_after = constants.format_punch_time(
			frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")
		)
		self.assertEqual(shift_after, shift_orig_sync)

	# ------------------------------------------------------------------
	# 8. Late-Arriving Historical USB Punches (Eligibility, Monotonicity & Audit History)
	# ------------------------------------------------------------------
	def test_late_arriving_historical_usb_punches_eligibility_and_processing_history(self):
		dev = self._create_device("USBHIST")
		emp = self._create_employee(pin="8001", suffix="USB")
		frappe.db.commit()

		# Step 1: Establish Cloud watermark at 2026-12-23 17:50:00 via normal punch processing
		recent_ts = datetime(2026, 12, 23, 17, 50, 0)
		ev_recent = self._make_event(
			device_serial=dev.serial_number,
			pin=emp.attendance_device_id,
			punch_time=recent_ts,
			branch_source_channel="LAN Pull",
		)
		inbox.ingest_inbox_event(self.branch_id, ev_recent, received_at=self._ref_now)
		frappe.db.commit()
		inbox.process_inbox_batch(reference_now=self._ref_now, max_batches=1)

		wm_initial = constants.normalize_punch_time(
			frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")
		)
		self.assertEqual(wm_initial, recent_ts)

		# Step 2: Late-arriving historical USB punch from 4 days earlier (2026-12-19 08:30:00)
		# PLUS a newer punch (2026-12-23 18:05:00) arriving simultaneously
		hist_ts = datetime(2026, 12, 19, 8, 30, 0)
		newer_ts = datetime(2026, 12, 23, 18, 5, 0)
		ev_hist = self._make_event(
			device_serial=dev.serial_number,
			pin=emp.attendance_device_id,
			punch_time=hist_ts,
			branch_source_channel="USB Import",
		)
		ev_newer = self._make_event(
			device_serial=dev.serial_number,
			pin=emp.attendance_device_id,
			punch_time=newer_ts,
			branch_source_channel="LAN Pull",
		)
		inbox.ingest_inbox_batch(self.branch_id, [ev_hist, ev_newer], received_at=self._ref_now)
		frappe.db.commit()

		# While historical USB punch sits unprocessed in Inbox:
		# - Watermark MUST NOT move backwards to Dec 19
		# - Even if ev_newer processes first, watermark MUST stay frozen at Dec 23 17:50 until Dec 19 finishes!
		tok_new, _ = locks.claim_batch_with_lease(
			"Attendance Sync Inbox",
			eligible_statuses=(constants.INBOX_STATUS_RECEIVED,),
			locked_status=constants.INBOX_STATUS_PROCESSING,
			worker_id="w_hist",
			limit=2,
			now_dt=self._ref_now,
		)
		frappe.db.commit()

		inbox.process_single_claimed_inbox_row(ev_newer["event_id"], tok_new, reference_now=self._ref_now)
		wm_during_hist = constants.normalize_punch_time(
			frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")
		)
		self.assertEqual(wm_during_hist, recent_ts)  # Monotonic & frozen until historical punch processed!

		# Now process the historical USB punch!
		res_hist = inbox.process_single_claimed_inbox_row(ev_hist["event_id"], tok_new, reference_now=self._ref_now)
		self.assertEqual(res_hist["outcome"], "PROCESSED")
		self.assertTrue(res_hist["is_late_arrival"])

		# Historical Dec 19 Employee Checkin WAS created (fully eligible!)
		hist_punch_doc = frappe.get_doc("Biometric Punch Log", ev_hist["event_id"])
		self.assertEqual(hist_punch_doc.status, constants.PUNCH_STATUS_PROCESSED)
		self.assertIsNotNone(hist_punch_doc.employee_checkin)
		checkin_time = constants.normalize_punch_time(
			frappe.db.get_value("Employee Checkin", hist_punch_doc.employee_checkin, "time")
		)
		self.assertEqual(checkin_time, hist_ts)

		# Verify immutable processing_history contains structured LATE_ARRIVAL_AFTER_WATERMARK entry!
		history = json.loads(hist_punch_doc.processing_history)
		late_entries = [e for e in history if e.get("event") == "LATE_ARRIVAL_AFTER_WATERMARK"]
		self.assertEqual(len(late_entries), 1)
		self.assertEqual(late_entries[0]["punch_time"], constants.format_punch_time(hist_ts))
		self.assertEqual(late_entries[0]["device_watermark"], constants.format_punch_time(recent_ts))

		# Now zero unprocessed Inbox rows remain -> watermark advances monotonically to 2026-12-23 18:05:00!
		wm_final = constants.normalize_punch_time(
			frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")
		)
		self.assertEqual(wm_final, newer_ts)

	# ------------------------------------------------------------------
	# 9. Branch Watermark Separation, Cloud Watermark Apply Ownership & Stale Monitor
	# ------------------------------------------------------------------
	def test_branch_vs_cloud_watermarks_ownership_guard_and_stale_monitor(self):
		dev = self._create_device(
			"SEP01",
			connection_status="Online",
			last_heartbeat_at=self._ref_now - timedelta(hours=3),
			last_successful_pull_at=self._ref_now - timedelta(minutes=2),
			last_device_time=self._ref_now - timedelta(minutes=4),  # device clock 2m behind server
			last_pulled_punch_time=datetime(2026, 12, 23, 17, 40, 0),
		)
		other_dev = self._create_device("SEP_OTH", branch=self.other_branch_name, branch_id=self.other_branch_id)
		frappe.db.commit()

		# 1. Stale device monitor marks Online device silent >120m as Stale WITHOUT altering watermark
		stale_res = inbox.check_stale_devices(reference_now=self._ref_now)
		self.assertIn(dev.name, stale_res["marked_stale"])
		self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Stale")
		self.assertIsNone(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark"))

		# 2. Cloud apply_cloud_device_watermarks enforces ownership and quiet-shift confirmation
		quiet_wm = datetime(2026, 12, 23, 17, 46, 0)
		apply_res = watermark.apply_cloud_device_watermarks(
			self.branch_id,
			[
				{
					"serial_number": dev.serial_number,
					"connection_status": "Online",
					"device_user_count": 25,
					"device_log_count": 500,
					"device_log_capacity": 80000,
					"last_pulled_punch_time": "2026-12-23 17:40:00",
					"confirmed_sync_watermark": constants.format_punch_time(quiet_wm),
					"unsynced_punch_count": 0,
				},
				{
					"serial_number": other_dev.serial_number,
					"connection_status": "Online",
					"confirmed_sync_watermark": "2026-12-23 17:55:00",
					"unsynced_punch_count": 0,
				},
				{
					"serial_number": f"SN-CLD-{self._run_tag}-MISSING",
					"connection_status": "Online",
				},
			],
			delivery_mode=constants.DELIVERY_MODE_OUTBOX,
			reference_now=self._ref_now,
		)
		frappe.db.commit()

		self.assertEqual(apply_res["updated"], 1)
		self.assertEqual(apply_res["rejected"], 1)
		self.assertEqual(apply_res["unregistered"], 1)
		self.assertEqual(apply_res["results"][0]["status"], "UPDATED")
		self.assertEqual(apply_res["results"][1]["status"], "DEVICE_BRANCH_MISMATCH")
		self.assertEqual(apply_res["results"][2]["status"], "DEVICE_NOT_REGISTERED")

		# Device updated cleanly; other branch's device stayed untouched!
		dev.reload()
		self.assertEqual(dev.connection_status, "Online")
		self.assertEqual(constants.normalize_punch_time(dev.last_sync_watermark), quiet_wm)
		self.assertIsNone(frappe.db.get_value("Biometric Device", other_dev.name, "last_sync_watermark"))

		# Older reported watermark MUST NEVER move Cloud watermark backwards!
		back_res = watermark.apply_cloud_device_watermarks(
			self.branch_id,
			[
				{
					"serial_number": dev.serial_number,
					"connection_status": "Online",
					"confirmed_sync_watermark": "2026-12-22 10:00:00",
					"unsynced_punch_count": 0,
				}
			],
			reference_now=self._ref_now + timedelta(minutes=5),
		)
		self.assertFalse(back_res["results"][0]["watermark_advanced"])
		self.assertEqual(
			constants.normalize_punch_time(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")),
			quiet_wm,
		)

		# 3. Local Branch watermark computation distinguishes Pull Watermark vs Delivery Confirmation Watermark
		#    and enforces clock-skew guard + caps below unsynced punches!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH, branch_id=self.branch_id, pull_overlap=10)
		frappe.db.set_value("Biometric Device", dev.name, "last_sync_watermark", None)

		# Local Branch MUST be blocked from running Cloud Inbox operations
		with self.assertRaises(frappe.PermissionError):
			inbox.process_inbox_batch(reference_now=self._ref_now)

		# Stage one unsynced Pending local punch at 17:30 -> W_branch cannot cross 17:30 even though pull is 17:40!
		unsynced_ts = datetime(2026, 12, 23, 17, 30, 0)
		unsynced_uid = constants.compute_punch_uid(dev.serial_number, "9001", unsynced_ts)
		frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": unsynced_uid,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"device_user_id": "9001",
				"punch_time": unsynced_ts,
				"source_channel": "LAN Pull",
				"status": constants.PUNCH_STATUS_PENDING,
				"raw_payload": "{}",
			}
		).insert(ignore_permissions=True)

		_, _, snaps_unsynced = watermark.collect_branch_watermark_snapshots(persist_local_watermark=True)
		snap_u = [s for s in snaps_unsynced if s.device_name == dev.name][0]
		self.assertEqual(snap_u.unsynced_punch_count, 1)
		self.assertEqual(snap_u.oldest_unsynced_punch_time, unsynced_ts)
		self.assertIsNone(snap_u.confirmed_sync_watermark)  # Held back while unsynced punch exists!
		self.assertEqual(snap_u.device_pull_watermark, datetime(2026, 12, 23, 17, 40, 0))

		# Mark punch Synced to Cloud -> now unsynced_count == 0 -> W_branch advances using clock_bound - 10m = 17:46:00!
		frappe.db.set_value("Biometric Punch Log", unsynced_uid, "status", constants.PUNCH_STATUS_SYNCED)
		_, _, snaps_clear = watermark.collect_branch_watermark_snapshots(persist_local_watermark=True)
		snap_c = [s for s in snaps_clear if s.device_name == dev.name][0]
		self.assertEqual(snap_c.unsynced_punch_count, 0)
		# min(17:58, 17:56) - 10m = 17:46:00
		self.assertEqual(snap_c.confirmed_sync_watermark, datetime(2026, 12, 23, 17, 46, 0))

	# ------------------------------------------------------------------
	# 10. Step 3.2 Boundary Guard: Zero HTTP Endpoints Exposed in inbox.py / watermark.py
	# ------------------------------------------------------------------
	def test_no_whitelisted_http_endpoints_exposed_in_step_3_2_modules(self):
		whitelisted = set(frappe.whitelisted)
		for mod in (inbox, watermark):
			for attr_name in dir(mod):
				obj = getattr(mod, attr_name)
				if not callable(obj) or getattr(obj, "__module__", None) != mod.__name__:
					continue
				self.assertNotIn(
					obj,
					whitelisted,
					f"{mod.__name__}.{attr_name} must NOT be @frappe.whitelist() in Step 3.2.",
				)
