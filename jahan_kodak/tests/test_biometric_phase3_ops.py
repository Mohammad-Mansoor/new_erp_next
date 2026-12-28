# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 3.5 automated tests for D4 Retention (retention.py) & Sync Scheduler (sync_scheduler.py).

Verification scope:
- Runs strictly on ``development.localhost`` (never touches ``branch01.local``).
- Covers D4 lifetime-deduplication retention on Local Branch Outbox, Cloud HQ Inbox,
  and Attendance Sync Run Log (bounded chunking, idempotency, preservation of unresolved/
  Dead Letter/Biometric Punch Log/HR records, and post-prune duplicate/conflict detection).
- Covers Sync Scheduler role isolation, disabled fast-exit (zero Redis lock calls),
  independent site-scoped Redis locks, failure isolation between sub-jobs, config
  revalidation after lock acquisition, end-to-end invocation of Step 3.4 delivery,
  Step 3.2 Inbox & watermark services, RBAC on manual triggers, and zero local HR writes.
- Cleans up all created database records, Error Logs, Redis keys, and config state.
"""

from __future__ import annotations

import gzip
import json
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import (
	auth,
	constants,
	inbox,
	locks,
	outbox,
	retention,
	sync_scheduler,
	transport,
	watermark,
)


class TestBiometricPhase3Ops(FrappeTestCase):
	"""Comprehensive Step 3.5 tests for D4 retention and synchronization scheduler orchestration."""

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
			"fallback_to_outbox_on_direct_failure": cfg.fallback_to_outbox_on_direct_failure,
			"enable_gzip_compression": cfg.enable_gzip_compression,
			"batch_size": cfg.batch_size,
			"http_timeout_seconds": cfg.http_timeout_seconds,
			"max_retry_attempts": cfg.max_retry_attempts,
			"watermark_interval_minutes": cfg.watermark_interval_minutes,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
			"log_retention_days": cfg.log_retention_days,
			"default_debounce_minutes": cfg.default_debounce_minutes,
		}
		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")
		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 0)

		self.company = (
			frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
			or frappe.db.get_value("Company", {}, "name")
		)
		if not self.company:
			raise RuntimeError("No Company found on development.localhost test site.")

		self.branch_id = f"OPS_BR_{self._run_tag}"
		self.api_key = f"ops_key_{self._run_tag}_SecretKey"
		self.api_secret = f"ops_sec_{self._run_tag}_UltraSecret!"
		self.cloud_url = "https://erp.jahankodak.com"

		self.branch_name = self._create_branch(self.branch_id)
		self._set_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			delivery_mode=constants.DELIVERY_MODE_OUTBOX,
			log_retention_days=90,
		)
		outbox.clear_adaptive_batch_size_hint(self.branch_id)
		frappe.cache.delete(watermark._watermark_throttle_key(self.branch_id))
		frappe.db.commit()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		outbox.clear_adaptive_batch_size_hint(self.branch_id)
		frappe.cache.delete(watermark._watermark_throttle_key(self.branch_id))

		sn_pattern = f"SN-OPS-{self._run_tag}%"
		for dt, field in (
			("Attendance Sync Outbox", "device_serial_number"),
			("Attendance Sync Inbox", "device_serial_number"),
			("Biometric Punch Log", "device_serial_number"),
			("Employee Checkin", "device_id"),
		):
			frappe.db.sql(f"DELETE FROM `tab{dt}` WHERE `{field}` LIKE %s", (sn_pattern,))

		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `branch_id` = %s OR `message` LIKE %s OR `run_type` = %s",
			(self.branch_id, f"%{self._run_tag}%", retention.RUN_TYPE_LOG_RETENTION),
		)
		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `run_type` = %s AND `branch_id` = ''",
			(inbox.RUN_TYPE_CLOUD_INBOX_PROCESS,),
		)
		frappe.db.sql(
			"DELETE FROM `tabError Log` WHERE `method` LIKE 'Biometric Sync Scheduler Error%'"
		)

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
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

	def _create_user_with_role(self, role: str, suffix: str) -> str:
		email = f"ops_{suffix}_{self._run_tag.lower()}@example.com"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Ops{suffix}",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": role}],
			}
		).insert(ignore_permissions=True)
		self._track("User", doc.name)
		return email

	def _set_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_BRANCH,
		delivery_mode: str = constants.DELIVERY_MODE_OUTBOX,
		log_retention_days: int = 90,
		stale_device_alert_minutes: int = 120,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = self.branch_name
		cfg.branch_id = self.branch_id
		cfg.cloud_url = self.cloud_url
		cfg.api_key = self.api_key
		cfg.api_secret = self.api_secret
		cfg.delivery_mode = delivery_mode
		cfg.fallback_to_outbox_on_direct_failure = 1
		cfg.enable_gzip_compression = 1
		cfg.batch_size = 50
		cfg.http_timeout_seconds = 15
		cfg.max_retry_attempts = 3
		cfg.watermark_interval_minutes = 5
		cfg.stale_device_alert_minutes = stale_device_alert_minutes
		cfg.log_retention_days = log_retention_days
		cfg.default_debounce_minutes = 5
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides):
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-OPS-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"SN-OPS-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.80.201",
			"port": 4370,
			"comm_key": 0,
			"socket_timeout_seconds": 30,
			"poll_interval_minutes": 2,
			"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
			"connection_status": "Online",
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Biometric Device", doc.name)
		return doc

	def _create_employee(self, *, pin: str, suffix: str = "E1"):
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"OpsEmp{suffix}_{self._run_tag}",
				"employee_number": f"OPSE-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1991-03-10",
				"date_of_joining": "2025-01-01",
				"company": self.company,
				"branch": self.branch_name,
				"status": "Active",
				"attendance_device_id": pin,
			}
		).insert(ignore_permissions=True)
		self._track("Employee", doc.name)
		return doc

	def _create_shift_type(self, suffix: str = "S1", last_sync: str = "2026-12-20 00:00:00"):
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": f"_JK_OPS_SHIFT_{self._run_tag}_{suffix}",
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

	def _stage_local_punch(self, dev, *, pin: str, punch_time: datetime, status: str = constants.PUNCH_STATUS_PENDING):
		ts = constants.normalize_punch_time(punch_time)
		uid = constants.compute_punch_uid(dev.serial_number, pin, ts)
		raw_payload = constants.canonical_json_bytes(
			{"device_serial_number": dev.serial_number, "device_user_id": pin, "punch_time": constants.format_punch_time(ts)}
		).decode("utf-8")
		return frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": uid,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": dev.branch,
				"branch_id": dev.branch_id,
				"device_user_id": pin,
				"punch_time": ts,
				"punch_state_code": 0,
				"verify_type_code": 1,
				"source_channel": "LAN Pull",
				"status": status,
				"last_outcome_code": "STAGED_PENDING",
				"raw_payload": raw_payload,
				"processing_history": constants.append_processing_history(None, {"event": "STAGED_TEST", "status": status}),
			}
		).insert(ignore_permissions=True)

	def _insert_outbox_row(
		self,
		dev,
		*,
		pin: str,
		punch_time: datetime,
		status: str,
		synced_at: datetime | None = None,
	):
		ts = constants.normalize_punch_time(punch_time)
		uid = constants.compute_punch_uid(dev.serial_number, pin, ts)
		canon = inbox.build_canonical_event_dict(
			branch_id=self.branch_id,
			device_serial_number=dev.serial_number,
			device_user_id=pin,
			punch_time=ts,
		)
		pjson = constants.canonical_json_bytes(canon).decode("utf-8")
		phash = inbox.compute_event_payload_hash(canon)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Outbox",
				"event_id": uid,
				"branch_id": self.branch_id,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"punch_time": ts,
				"delivery_origin": outbox.DELIVERY_ORIGIN_ASYNC_OUTBOX,
				"status": status,
				"synced_at": synced_at,
				"payload_hash": phash,
				"payload_json": pjson,
			}
		).insert(ignore_permissions=True)
		return doc, phash

	def _insert_inbox_row(
		self,
		dev,
		*,
		pin: str,
		punch_time: datetime,
		status: str,
		received_at: datetime,
		processed_at: datetime | None = None,
	):
		ts = constants.normalize_punch_time(punch_time)
		uid = constants.compute_punch_uid(dev.serial_number, pin, ts)
		canon = inbox.build_canonical_event_dict(
			branch_id=self.branch_id,
			device_serial_number=dev.serial_number,
			device_user_id=pin,
			punch_time=ts,
		)
		pjson = constants.canonical_json_bytes(canon).decode("utf-8")
		phash = inbox.compute_event_payload_hash(canon)
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Inbox",
				"event_id": uid,
				"branch_id": self.branch_id,
				"branch": dev.branch,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"delivery_mode": inbox.DELIVERY_MODE_INBOX_OUTBOX,
				"punch_time": ts,
				"status": status,
				"received_at": received_at,
				"processed_at": processed_at,
				"payload_hash": phash,
				"payload_json": pjson,
			}
		).insert(ignore_permissions=True)
		return doc, canon, phash

	def _insert_run_log(self, *, started_at: datetime, server_role: str, run_type: str = "Outbox Batch Push", tag: str = "") -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Sync Run Log",
				"run_type": run_type,
				"server_role": server_role,
				"branch_id": self.branch_id,
				"status": "Success",
				"started_at": started_at,
				"duration_ms": 10,
				"records_fetched": 1,
				"records_synced": 1,
				"message": f"test_run_{self._run_tag}_{tag}",
			}
		).insert(ignore_permissions=True)
		return doc.name

	# ------------------------------------------------------------------
	# 1. Local Branch D4 Retention (Outbox + Run Logs + Lifetime Dedup + Preservation)
	# ------------------------------------------------------------------
	def test_retention_outbox_prunes_old_synced_preserves_dedup_and_unresolved_dead_letter(self):
		dev = self._create_device("RETOB")
		ref_now = datetime(2026, 12, 24, 2, 0, 0)
		old_dt = ref_now - timedelta(days=120)
		recent_dt = ref_now - timedelta(days=15)

		# Stage a local punch matching the old Synced outbox row to verify post-prune dedup & Punch Log preservation
		p_old_synced = self._stage_local_punch(dev, pin="101", punch_time=old_dt, status=constants.PUNCH_STATUS_SYNCED)
		ob_old_synced, hash_old_synced = self._insert_outbox_row(
			dev, pin="101", punch_time=old_dt, status=constants.OUTBOX_STATUS_SYNCED, synced_at=old_dt
		)
		ob_recent_synced, _ = self._insert_outbox_row(
			dev, pin="102", punch_time=recent_dt, status=constants.OUTBOX_STATUS_SYNCED, synced_at=recent_dt
		)

		protected_rows = []
		for idx, st in enumerate(
			(
				constants.OUTBOX_STATUS_PENDING,
				constants.OUTBOX_STATUS_SENDING,
				constants.OUTBOX_STATUS_RETRY,
				constants.OUTBOX_STATUS_FAILED,
				constants.OUTBOX_STATUS_DEAD_LETTER,
			),
			start=1,
		):
			doc, _h = self._insert_outbox_row(
				dev,
				pin=f"20{idx}",
				punch_time=old_dt + timedelta(minutes=idx),
				status=st,
				synced_at=None,
			)
			protected_rows.append((doc.name, st))

		rl_old = self._insert_run_log(started_at=old_dt, server_role=constants.SERVER_ROLE_BRANCH, tag="old")
		rl_recent = self._insert_run_log(started_at=recent_dt, server_role=constants.SERVER_ROLE_BRANCH, tag="recent")
		frappe.db.commit()

		# Run 1: prunes old Synced payload_json & deletes old Run Log ONLY
		res1 = retention.run_attendance_retention(reference_now=ref_now)
		self.assertEqual(res1["status"], "OK")
		self.assertEqual(res1["retention_days"], 90)
		self.assertEqual(res1["outbox_payloads_pruned"], 1)
		self.assertEqual(res1["inbox_payloads_pruned"], 0)
		self.assertEqual(res1["run_logs_deleted"], 1)
		self.assertFalse(res1["has_more"])
		self.assertIsNotNone(res1["run_log"])

		# Old Synced Outbox row STILL EXISTS with event_id & payload_hash intact, payload_json cleared to NULL
		pruned_row = frappe.db.get_value(
			"Attendance Sync Outbox",
			ob_old_synced.name,
			["event_id", "status", "payload_hash", "payload_json", "synced_at"],
			as_dict=True,
		)
		self.assertIsNotNone(pruned_row)
		self.assertEqual(pruned_row["event_id"], ob_old_synced.name)
		self.assertEqual(pruned_row["payload_hash"], hash_old_synced)
		self.assertIsNone(pruned_row["payload_json"])

		# Post-prune lifetime deduplication: re-enqueueing the same punch still detects ALREADY_EXISTS (Synced)!
		re_enq = outbox.enqueue_punch_to_outbox(p_old_synced.name, now_dt=ref_now)
		self.assertEqual(re_enq["status"], "ALREADY_EXISTS")
		self.assertEqual(re_enq["outbox_status"], constants.OUTBOX_STATUS_SYNCED)
		self.assertEqual(re_enq["payload_hash"], hash_old_synced)

		# Recent Synced row payload_json untouched
		self.assertIsNotNone(frappe.db.get_value("Attendance Sync Outbox", ob_recent_synced.name, "payload_json"))

		# ALL unresolved & Dead Letter Outbox rows completely untouched (exist + payload_json intact)
		for row_name, st in protected_rows:
			row_vals = frappe.db.get_value("Attendance Sync Outbox", row_name, ["status", "payload_json"], as_dict=True)
			self.assertIsNotNone(row_vals, f"Protected {st} Outbox row was unexpectedly deleted!")
			self.assertEqual(row_vals["status"], st)
			self.assertIsNotNone(row_vals["payload_json"], f"Protected {st} Outbox payload_json was cleared!")

		# Biometric Punch Log untouched
		pl_vals = frappe.db.get_value("Biometric Punch Log", p_old_synced.name, ["status", "raw_payload"], as_dict=True)
		self.assertIsNotNone(pl_vals)
		self.assertEqual(pl_vals["status"], constants.PUNCH_STATUS_SYNCED)
		self.assertTrue(bool(pl_vals["raw_payload"]))

		# Run Log retention: old deleted, recent & new Log Retention preserved
		self.assertFalse(frappe.db.exists("Attendance Sync Run Log", rl_old))
		self.assertTrue(frappe.db.exists("Attendance Sync Run Log", rl_recent))
		self.assertTrue(frappe.db.exists("Attendance Sync Run Log", res1["run_log"]))

		# Run 2 (Idempotency): repeating retention immediately performs zero mutations & inserts zero extra logs
		res2 = retention.run_attendance_retention(reference_now=ref_now)
		self.assertEqual(res2["status"], "OK")
		self.assertEqual(res2["outbox_payloads_pruned"], 0)
		self.assertEqual(res2["run_logs_deleted"], 0)
		self.assertIsNone(res2["run_log"])

	# ------------------------------------------------------------------
	# 2. Cloud HQ D4 Retention (Inbox + Lifetime Duplicate/Conflict Integrity + Run Logs)
	# ------------------------------------------------------------------
	def test_retention_cloud_inbox_prunes_old_processed_preserves_lifetime_conflict_detection(self):
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, log_retention_days=90)
		dev = self._create_device("RETIB")
		emp = self._create_employee(pin="301", suffix="RET")
		ref_now = datetime(2026, 12, 24, 3, 0, 0)
		old_dt = ref_now - timedelta(days=110)
		recent_dt = ref_now - timedelta(days=20)

		ib_old_proc, canon_old, hash_old = self._insert_inbox_row(
			dev,
			pin=emp.attendance_device_id,
			punch_time=old_dt,
			status=constants.INBOX_STATUS_PROCESSED,
			received_at=old_dt,
			processed_at=old_dt,
		)
		ib_recent_proc, _c_rec, _h_rec = self._insert_inbox_row(
			dev,
			pin="302",
			punch_time=recent_dt,
			status=constants.INBOX_STATUS_PROCESSED,
			received_at=recent_dt,
			processed_at=recent_dt,
		)

		protected_inbox = []
		for idx, st in enumerate(
			(
				constants.INBOX_STATUS_RECEIVED,
				constants.INBOX_STATUS_PROCESSING,
				constants.INBOX_STATUS_RETRY,
				constants.INBOX_STATUS_FAILED,
				constants.INBOX_STATUS_DEAD_LETTER,
			),
			start=1,
		):
			doc, _c, _h = self._insert_inbox_row(
				dev,
				pin=f"40{idx}",
				punch_time=old_dt + timedelta(minutes=idx),
				status=st,
				received_at=old_dt,
				processed_at=None,
			)
			protected_inbox.append((doc.name, st))

		rl_old = self._insert_run_log(
			started_at=old_dt,
			server_role=constants.SERVER_ROLE_CLOUD,
			run_type="Cloud Inbox Process",
			tag="ib_old",
		)
		rl_recent = self._insert_run_log(
			started_at=recent_dt,
			server_role=constants.SERVER_ROLE_CLOUD,
			run_type="Cloud Inbox Process",
			tag="ib_rec",
		)
		frappe.db.commit()

		res1 = retention.run_attendance_retention(reference_now=ref_now)
		self.assertEqual(res1["status"], "OK")
		self.assertEqual(res1["inbox_payloads_pruned"], 1)
		self.assertEqual(res1["outbox_payloads_pruned"], 0)
		self.assertEqual(res1["run_logs_deleted"], 1)

		# Old Processed Inbox row still exists with event_id + payload_hash intact and payload_json=NULL
		pruned_ib = frappe.db.get_value(
			"Attendance Sync Inbox",
			ib_old_proc.name,
			["event_id", "status", "payload_hash", "payload_json"],
			as_dict=True,
		)
		self.assertIsNotNone(pruned_ib)
		self.assertEqual(pruned_ib["payload_hash"], hash_old)
		self.assertIsNone(pruned_ib["payload_json"])

		# Lifetime deduplication & conflict detection STILL work after payload_json=NULL!
		same_event = {
			"event_id": ib_old_proc.name,
			"punch_uid": ib_old_proc.name,
			**canon_old,
			"payload_hash": hash_old,
		}
		dup_res = inbox.ingest_inbox_event(self.branch_id, same_event, received_at=ref_now)
		self.assertEqual(dup_res["status"], "DUPLICATE_INBOX")

		conflicting_canon = inbox.build_canonical_event_dict(
			branch_id=self.branch_id,
			device_serial_number=dev.serial_number,
			device_user_id=emp.attendance_device_id,
			punch_time=old_dt,
			punch_state_code=1,  # Altered state -> different payload_hash for same event_id!
		)
		conflict_event = {
			"event_id": ib_old_proc.name,
			"punch_uid": ib_old_proc.name,
			**conflicting_canon,
			"payload_hash": inbox.compute_event_payload_hash(conflicting_canon),
		}
		conf_res = inbox.ingest_inbox_event(self.branch_id, conflict_event, received_at=ref_now)
		self.assertEqual(conf_res["status"], "PERMANENT_REJECTED")
		self.assertEqual(conf_res["error_code"], "PAYLOAD_CONFLICT")

		conf_direct = inbox.capture_and_process_direct_event(self.branch_id, conflict_event, reference_now=ref_now)
		self.assertEqual(conf_direct["status"], "PERMANENT_REJECTED")
		self.assertEqual(conf_direct["error_code"], "PAYLOAD_CONFLICT")

		# Recent Processed & all unresolved / Dead Letter Inbox rows preserved intact
		self.assertIsNotNone(frappe.db.get_value("Attendance Sync Inbox", ib_recent_proc.name, "payload_json"))
		for row_name, st in protected_inbox:
			vals = frappe.db.get_value("Attendance Sync Inbox", row_name, ["status", "payload_json"], as_dict=True)
			self.assertIsNotNone(vals)
			self.assertEqual(vals["status"], st)
			self.assertIsNotNone(vals["payload_json"])

		self.assertFalse(frappe.db.exists("Attendance Sync Run Log", rl_old))
		self.assertTrue(frappe.db.exists("Attendance Sync Run Log", rl_recent))

		# Idempotent second run
		res2 = retention.run_attendance_retention(reference_now=ref_now)
		self.assertEqual(res2["inbox_payloads_pruned"], 0)
		self.assertEqual(res2["run_logs_deleted"], 0)
		self.assertIsNone(res2["run_log"])

	# ------------------------------------------------------------------
	# 3. Retention Bounded Batch Chunking, has_more Pagination & Bounds Clamping
	# ------------------------------------------------------------------
	def test_retention_bounded_batch_chunking_and_has_more_pagination(self):
		dev = self._create_device("RETCHK")
		ref_now = datetime(2026, 12, 24, 4, 0, 0)
		old_dt = ref_now - timedelta(days=100)

		for i in range(5):
			self._insert_outbox_row(
				dev,
				pin=f"50{i}",
				punch_time=old_dt + timedelta(minutes=i),
				status=constants.OUTBOX_STATUS_SYNCED,
				synced_at=old_dt + timedelta(minutes=i),
			)
			self._insert_run_log(
				started_at=old_dt + timedelta(minutes=i),
				server_role=constants.SERVER_ROLE_BRANCH,
				tag=f"chunk_{i}",
			)
		frappe.db.commit()

		# Pass 1: chunk_size=2, max_chunks=2 -> processes strictly 4 of 5 and reports has_more=True
		p1 = retention.run_attendance_retention(chunk_size=2, max_chunks=2, reference_now=ref_now)
		self.assertEqual(p1["outbox_payloads_pruned"], 4)
		self.assertEqual(p1["outbox_chunks"], 2)
		self.assertEqual(p1["run_logs_deleted"], 4)
		self.assertEqual(p1["run_log_chunks"], 2)
		self.assertTrue(p1["has_more"])

		# Pass 2: finishes remaining 1 Outbox + 1 Run Log and reports has_more=False
		p2 = retention.run_attendance_retention(chunk_size=2, max_chunks=2, reference_now=ref_now)
		self.assertEqual(p2["outbox_payloads_pruned"], 1)
		self.assertEqual(p2["run_logs_deleted"], 1)
		self.assertFalse(p2["has_more"])

		# Pass 3: complete no-op
		p3 = retention.run_attendance_retention(chunk_size=2, max_chunks=2, reference_now=ref_now)
		self.assertEqual(p3["outbox_payloads_pruned"], 0)
		self.assertEqual(p3["run_logs_deleted"], 0)
		self.assertFalse(p3["has_more"])
		self.assertIsNone(p3["run_log"])

		# Bounds clamping (retention_days clamped to [7, 3650])
		self.assertEqual(retention._resolve_retention_days(1), retention.MIN_RETENTION_DAYS)
		self.assertEqual(retention._resolve_retention_days(99999), retention.MAX_RETENTION_DAYS)

	# ------------------------------------------------------------------
	# 4. Scheduler Disabled Fast-Exit (Zero Redis Activity), Role Isolation & Revalidation
	# ------------------------------------------------------------------
	def test_scheduler_disabled_fast_exit_zero_redis_and_role_isolation(self):
		# A. Disabled config -> ZERO Redis lock calls & ZERO delegated worker calls
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()

		with (
			patch.object(sync_scheduler, "site_redis_lock", side_effect=AssertionError("Redis lock must not be touched when disabled")),
			patch.object(sync_scheduler, "run_branch_delivery_cycle", side_effect=AssertionError("Delivery must not run when disabled")),
			patch.object(sync_scheduler, "report_branch_watermarks_to_cloud", side_effect=AssertionError("Watermark must not run when disabled")),
			patch.object(sync_scheduler, "process_inbox_batch", side_effect=AssertionError("Inbox must not run when disabled")),
			patch.object(sync_scheduler, "check_stale_devices", side_effect=AssertionError("Stale check must not run when disabled")),
			patch.object(sync_scheduler, "run_attendance_retention", side_effect=AssertionError("Retention must not run when disabled")),
		):
			self.assertEqual(sync_scheduler.scheduled_branch_sync_tick()["reason"], "SYNC_DISABLED")
			self.assertEqual(sync_scheduler.scheduled_cloud_inbox_tick()["reason"], "SYNC_DISABLED")
			self.assertEqual(sync_scheduler.scheduled_log_retention()["reason"], "SYNC_DISABLED")

		# Direct retention module disabled guard too
		self.assertEqual(retention.run_attendance_retention()["reason"], "SYNC_DISABLED")

		# B. Local Branch role -> Cloud tick fast-exits with ZERO Redis lock calls & ZERO Cloud calls
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		with (
			patch.object(sync_scheduler, "site_redis_lock", side_effect=AssertionError("Cloud tick must not touch Redis on Local Branch")),
			patch.object(sync_scheduler, "process_inbox_batch", side_effect=AssertionError("Local Branch must not process Cloud Inbox")),
			patch.object(sync_scheduler, "check_stale_devices", side_effect=AssertionError("Local Branch must not run Cloud stale check")),
		):
			r_cloud_on_branch = sync_scheduler.scheduled_cloud_inbox_tick()
			self.assertEqual(r_cloud_on_branch["status"], "Skipped")
			self.assertEqual(r_cloud_on_branch["reason"], "NOT_CLOUD_SERVER")

		# C. Cloud HQ role -> Branch tick fast-exits with ZERO Redis lock calls & ZERO Branch delivery calls
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()
		with (
			patch.object(sync_scheduler, "site_redis_lock", side_effect=AssertionError("Branch tick must not touch Redis on Cloud HQ")),
			patch.object(sync_scheduler, "run_branch_delivery_cycle", side_effect=AssertionError("Cloud HQ must not run Branch delivery")),
			patch.object(sync_scheduler, "report_branch_watermarks_to_cloud", side_effect=AssertionError("Cloud HQ must not send Branch watermarks")),
		):
			r_branch_on_cloud = sync_scheduler.scheduled_branch_sync_tick()
			self.assertEqual(r_branch_on_cloud["status"], "Skipped")
			self.assertEqual(r_branch_on_cloud["reason"], "NOT_LOCAL_BRANCH")

		# D. Revalidation inside locked sub-job: if disabled mid-flight after lock acquired, exits safely!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		gate_calls = iter([(True, constants.SERVER_ROLE_BRANCH), (False, "")])
		with (
			patch.object(sync_scheduler, "_read_sync_gate", side_effect=lambda: next(gate_calls)),
			patch.object(sync_scheduler, "run_branch_delivery_cycle", side_effect=AssertionError("Must not execute after mid-flight disable")),
		):
			r_reval = sync_scheduler.run_scheduled_branch_delivery()
			self.assertEqual(r_reval["status"], "Skipped")
			self.assertEqual(r_reval["reason"], "SYNC_DISABLED")

	# ------------------------------------------------------------------
	# 5. Scheduler Independent Redis Locks & Cross-Job Failure Isolation
	# ------------------------------------------------------------------
	def test_scheduler_independent_redis_locks_and_failure_isolation(self):
		# A. Local Branch: holding LOCK_BRANCH_DELIVERY skips delivery ONLY; watermark still runs!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()

		with (
			locks.site_redis_lock(sync_scheduler.LOCK_BRANCH_DELIVERY, timeout=30, blocking=False) as held,
			patch.object(sync_scheduler, "report_branch_watermarks_to_cloud", return_value={"status": "Success", "devices_reported": 1}) as mock_wm,
		):
			self.assertTrue(held)
			res_lock = sync_scheduler.scheduled_branch_sync_tick()
			self.assertEqual(res_lock["delivery"]["reason"], "LOCK_CONTENDED")
			self.assertEqual(res_lock["watermark"]["status"], "Success")
			mock_wm.assert_called_once()

		# B. Local Branch failure isolation: delivery crash NEVER prevents watermark job & redacts secrets!
		with (
			patch.object(
				sync_scheduler,
				"run_branch_delivery_cycle",
				side_effect=RuntimeError(f"Delivery crash api_secret={self.api_secret}"),
			),
			patch.object(sync_scheduler, "report_branch_watermarks_to_cloud", return_value={"status": "Success", "devices_reported": 1}) as mock_wm2,
		):
			res_fail = sync_scheduler.scheduled_branch_sync_tick()
			self.assertEqual(res_fail["status"], "Partial")
			self.assertEqual(res_fail["delivery"]["status"], "Failed")
			self.assertNotIn(self.api_secret, res_fail["delivery"]["error"])
			self.assertEqual(res_fail["watermark"]["status"], "Success")
			mock_wm2.assert_called_once()

		# C. Cloud HQ: holding LOCK_CLOUD_INBOX skips inbox ONLY; stale-device check still runs!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()

		with (
			locks.site_redis_lock(sync_scheduler.LOCK_CLOUD_INBOX, timeout=30, blocking=False) as held_ib,
			patch.object(sync_scheduler, "check_stale_devices", return_value={"status": "OK", "marked_stale": []}) as mock_stale,
		):
			self.assertTrue(held_ib)
			res_cloud_lock = sync_scheduler.scheduled_cloud_inbox_tick()
			self.assertEqual(res_cloud_lock["inbox"]["reason"], "LOCK_CONTENDED")
			self.assertEqual(res_cloud_lock["stale_devices"]["status"], "OK")
			mock_stale.assert_called_once()

		# D. Cloud HQ failure isolation: inbox exception NEVER prevents stale-device check!
		with (
			patch.object(sync_scheduler, "process_inbox_batch", side_effect=RuntimeError("Simulated DB hiccup")),
			patch.object(sync_scheduler, "check_stale_devices", return_value={"status": "OK", "marked_stale": []}) as mock_stale2,
		):
			res_cloud_fail = sync_scheduler.scheduled_cloud_inbox_tick()
			self.assertEqual(res_cloud_fail["status"], "Partial")
			self.assertEqual(res_cloud_fail["inbox"]["status"], "Failed")
			self.assertEqual(res_cloud_fail["stale_devices"]["status"], "OK")
			mock_stale2.assert_called_once()

		# E. Retention lock contention skips cleanly
		with locks.site_redis_lock(sync_scheduler.LOCK_LOG_RETENTION, timeout=30, blocking=False) as held_ret:
			self.assertTrue(held_ret)
			res_ret_lock = sync_scheduler.scheduled_log_retention()
			self.assertEqual(res_ret_lock["status"], "Skipped")
			self.assertEqual(res_ret_lock["reason"], "LOCK_CONTENDED")

	# ------------------------------------------------------------------
	# 6. End-to-End Scheduler Invocation (Branch Delivery + Watermark, Cloud Inbox + Stale, RBAC & Zero Local HR)
	# ------------------------------------------------------------------
	def test_scheduler_end_to_end_branch_delivery_watermark_cloud_inbox_and_zero_local_hr(self):
		shift_orig = "2026-12-20 00:00:00"
		shift = self._create_shift_type("E2E", last_sync=shift_orig)
		ref_now = datetime(2026, 12, 24, 9, 0, 0)

		# Part A: Local Branch tick executes Step 3.4 delivery + Step 3.2 watermark report with ZERO local HR writes!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH, delivery_mode=constants.DELIVERY_MODE_OUTBOX)
		dev_br = self._create_device(
			"BR01",
			last_successful_pull_at=ref_now - timedelta(minutes=2),
			last_device_time=ref_now - timedelta(minutes=2),
		)
		p_br = self._stage_local_punch(dev_br, pin="8001", punch_time=ref_now - timedelta(minutes=30))
		frappe.db.commit()

		called_endpoints: list[str] = []

		def _signed_cloud_responder(method, url, headers, data, **_kw):
			endpoint = urlparse(url).path
			enc = (headers.get("Content-Encoding") or "identity").strip().lower()
			expected_sig = auth.compute_hmac_signature(
				api_secret=self.api_secret,
				method=method,
				endpoint=endpoint,
				branch_id=headers[constants.HEADER_BRANCH],
				api_key=headers[constants.HEADER_API_KEY],
				timestamp=headers[constants.HEADER_TIMESTAMP],
				nonce=headers[constants.HEADER_NONCE],
				content_encoding=enc,
				raw_body=data,
			)
			self.assertEqual(headers[constants.HEADER_SIGNATURE], expected_sig)
			payload = json.loads((gzip.decompress(data) if enc == "gzip" else data).decode("utf-8"))
			called_endpoints.append(endpoint)

			if endpoint == transport.ENDPOINT_RECEIVE_BATCH:
				return SimpleNamespace(
					status_code=200,
					headers={"Content-Type": "application/json"},
					text=json.dumps(
						{
							"message": {
								"status": "OK",
								"results": [{"event_id": ev["event_id"], "status": "ACCEPTED", "inbox_id": ev["event_id"]} for ev in payload["events"]],
							}
						}
					),
				)
			if endpoint == transport.ENDPOINT_SYNC_WATERMARK:
				return SimpleNamespace(
					status_code=200,
					headers={"Content-Type": "application/json"},
					text=json.dumps({"message": {"status": "OK", "updated": len(payload["devices"]), "results": []}}),
				)
			raise AssertionError(f"Unexpected endpoint called: {endpoint}")

		br_tick = sync_scheduler.scheduled_branch_sync_tick(
			force_watermark=True,
			reference_now=ref_now,
			http_sender=_signed_cloud_responder,
		)
		self.assertEqual(br_tick["status"], "OK")
		self.assertEqual(called_endpoints, [transport.ENDPOINT_RECEIVE_BATCH, transport.ENDPOINT_SYNC_WATERMARK])
		self.assertEqual(br_tick["delivery"]["outbox_result"]["synced"], 1)
		self.assertEqual(br_tick["watermark"]["status"], "Success")
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_br.name, "status"), constants.PUNCH_STATUS_SYNCED)
		self.assertEqual(frappe.db.count("Employee Checkin", {"device_id": dev_br.serial_number}), 0)
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			shift_orig,
		)

		# Part B: Cloud HQ tick executes Step 3.2 Inbox processing (creating Employee Checkin) + stale-device check!
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, stale_device_alert_minutes=120)
		dev_cl = self._create_device(
			"CL01",
			connection_status="Online",
			last_heartbeat_at=ref_now - timedelta(hours=4),
		)
		emp = self._create_employee(pin="9001", suffix="CL")
		ib_doc, _canon, _hash = self._insert_inbox_row(
			dev_cl,
			pin=emp.attendance_device_id,
			punch_time=ref_now - timedelta(minutes=15),
			status=constants.INBOX_STATUS_RECEIVED,
			received_at=ref_now - timedelta(minutes=14),
		)
		frappe.db.commit()

		cl_tick = sync_scheduler.scheduled_cloud_inbox_tick(reference_now=ref_now)
		self.assertEqual(cl_tick["status"], "OK")
		self.assertEqual(cl_tick["inbox"]["processed"], 1)
		self.assertIn(dev_cl.name, cl_tick["stale_devices"]["marked_stale"])
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", ib_doc.name, "status"), constants.INBOX_STATUS_PROCESSED)
		self.assertEqual(frappe.db.get_value("Biometric Device", dev_cl.name, "connection_status"), "Stale")
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)
		# Shift Type.last_sync_of_checkin MUST STILL BE UNTOUCHED (Phase 4 only)!
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			shift_orig,
		)

		# Part C: RBAC & Role Guards on on-demand Desk triggers (trigger_branch_sync_now / trigger_cloud_inbox_now)
		hr_user = self._create_user_with_role("HR Manager", "HR")
		frappe.set_user(hr_user)
		try:
			with self.assertRaises(frappe.PermissionError):
				sync_scheduler.trigger_cloud_inbox_now()
			with self.assertRaises(frappe.PermissionError):
				sync_scheduler.trigger_branch_sync_now()
		finally:
			frappe.set_user("Administrator")

		# Administrator calling branch trigger while configured as Cloud HQ -> PermissionError
		with self.assertRaises(frappe.PermissionError):
			sync_scheduler.trigger_branch_sync_now()

		# Administrator calling cloud trigger while configured as Cloud HQ -> succeeds cleanly
		trig_cl = sync_scheduler.trigger_cloud_inbox_now()
		self.assertIn(trig_cl["status"], ("OK", "Skipped"))

		# Administrator calling cloud trigger while configured as Local Branch -> PermissionError
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		with self.assertRaises(frappe.PermissionError):
			sync_scheduler.trigger_cloud_inbox_now()

	# ------------------------------------------------------------------
	# 7. Step 3.6: hooks.py Scheduler Registrations & Unrelated Hook Preservation
	# ------------------------------------------------------------------
	def test_step_3_6_hooks_scheduler_registrations_and_preservation(self):
		import importlib
		import inspect

		from jahan_kodak import hooks as jk_hooks

		importlib.reload(jk_hooks)
		sched = jk_hooks.scheduler_events
		self.assertIsInstance(sched, dict)

		cron_map = sched.get("cron") or {}
		daily_list = sched.get("daily") or []

		# 1 & 2. Approved 1-minute LAN polling, Branch sync & Cloud Inbox ticks under * * * * *
		self.assertNotIn("*/2 * * * *", cron_map)
		self.assertEqual(
			cron_map.get("* * * * *"),
			[
				"jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices",
				"jahan_kodak.biometric.sync_scheduler.scheduled_branch_sync_tick",
				"jahan_kodak.biometric.sync_scheduler.scheduled_cloud_inbox_tick",
			],
		)

		# 3. Approved daily D4 retention under daily
		self.assertEqual(
			daily_list,
			["jahan_kodak.biometric.sync_scheduler.scheduled_log_retention"],
		)

		# 4. Zero duplicate registrations across all scheduler_events entries
		all_registered: list[str] = []
		for key, val in sched.items():
			if isinstance(val, dict):
				for sub_list in val.values():
					all_registered.extend(sub_list)
			elif isinstance(val, list):
				all_registered.extend(val)
		self.assertEqual(len(all_registered), len(set(all_registered)), f"Duplicate scheduler hooks: {all_registered}")
		self.assertEqual(len(all_registered), 4)

		# 5. Every registered dotted path resolves cleanly and accepts zero required arguments
		for dotted_path in all_registered:
			fn = frappe.get_attr(dotted_path)
			self.assertTrue(callable(fn), f"Hook {dotted_path} is not callable")
			sig = inspect.signature(fn)
			required_params = [
				p.name
				for p in sig.parameters.values()
				if p.default is inspect.Parameter.empty
				and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
			]
			self.assertEqual(required_params, [], f"Scheduler hook {dotted_path} must take zero required args")

		# 6. Verify Frappe live hook resolution sees all 4 registrations
		frappe.clear_cache()
		live_sched = frappe.get_hooks("scheduler_events", app_name="jahan_kodak")
		self.assertIn(
			"jahan_kodak.biometric.scheduler.scheduled_poll_lan_devices",
			(live_sched.get("cron") or {}).get("* * * * *", []),
		)
		self.assertIn(
			"jahan_kodak.biometric.sync_scheduler.scheduled_branch_sync_tick",
			(live_sched.get("cron") or {}).get("* * * * *", []),
		)
		self.assertIn(
			"jahan_kodak.biometric.sync_scheduler.scheduled_cloud_inbox_tick",
			(live_sched.get("cron") or {}).get("* * * * *", []),
		)
		self.assertIn(
			"jahan_kodak.biometric.sync_scheduler.scheduled_log_retention",
			live_sched.get("daily") or [],
		)

		# 7. Role separation enforced even when both 1-minute ticks fire on the same site
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()
		self.assertEqual(
			frappe.get_attr("jahan_kodak.biometric.sync_scheduler.scheduled_branch_sync_tick")()["reason"],
			"NOT_LOCAL_BRANCH",
		)
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		self.assertEqual(
			frappe.get_attr("jahan_kodak.biometric.sync_scheduler.scheduled_cloud_inbox_tick")()["reason"],
			"NOT_CLOUD_SERVER",
		)

		# 8. Unrelated hooks in jahan_kodak.hooks preserved completely untouched
		self.assertIn("/assets/jahan_kodak/js/pos_quick_return_v2.js", jk_hooks.app_include_js)
		self.assertEqual(jk_hooks.extend_bootinfo, "jahan_kodak.api.ceo_dashboard.permissions.extend_bootinfo")
		self.assertIn("point-of-sale", jk_hooks.page_js)
		self.assertIn("Item", jk_hooks.doctype_js)
		self.assertIn("POS Invoice", jk_hooks.doc_events)
		self.assertIn("jahan_kodak.branch_accounting.setup.setup_branch_accounting", jk_hooks.after_migrate)
		self.assertIn("POS Closing Entry", jk_hooks.override_doctype_class)
		self.assertIn("erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry.get_pos_invoices", jk_hooks.override_whitelisted_methods)
		self.assertEqual(jk_hooks.before_request, ["jahan_kodak.custom_sku.apply_patch"])
		self.assertEqual(jk_hooks.before_job, ["jahan_kodak.custom_sku.apply_patch"])
		self.assertTrue(bool(jk_hooks.fixtures))

	# ------------------------------------------------------------------
	# 8. Step 3.6: Attendance Sync Config Desk Controls, Role Separation, RBAC & Zero Secret Exposure
	# ------------------------------------------------------------------
	def test_step_3_6_desk_config_controls_role_separation_rbac_and_no_secret_exposure(self):
		import os
		import re

		js_path = os.path.join(
			frappe.get_app_path("jahan_kodak"),
			"jahan_kodak",
			"doctype",
			"attendance_sync_config",
			"attendance_sync_config.js",
		)
		with open(js_path, encoding="utf-8") as fh:
			js_src = fh.read()

		# 1. Static Desk JS verification: exact approved whitelisted methods, role separation, XSS escaping, zero secrets
		called_methods = set(re.findall(r'method:\s*"([^"]+)"', js_src))
		self.assertEqual(
			called_methods,
			{
				"jahan_kodak.biometric.transport.test_cloud_connection",
				"jahan_kodak.biometric.sync_scheduler.trigger_branch_sync_now",
				"jahan_kodak.biometric.sync_scheduler.trigger_cloud_inbox_now",
			},
		)
		self.assertIn("frappe.utils.escape_html", js_src)

		# Verify strict role-branch separation inside render_role_actions
		branch_block_match = re.search(
			r"if\s*\(frm\.doc\.server_role\s*===\s*ROLE_BRANCH\)\s*\{(.*?)\}\s*else if\s*\(frm\.doc\.server_role\s*===\s*ROLE_CLOUD\)\s*\{(.*?)\n\t\t\}",
			js_src,
			flags=re.DOTALL,
		)
		self.assertIsNotNone(branch_block_match, "Expected separate ROLE_BRANCH and ROLE_CLOUD button blocks")
		branch_block, cloud_block = branch_block_match.group(1), branch_block_match.group(2)

		self.assertIn("Test Cloud Connection", branch_block)
		self.assertIn("Sync Pending Attendance Now", branch_block)
		self.assertNotIn("Process Cloud Inbox Now", branch_block)
		self.assertNotIn("trigger_cloud_inbox_now", branch_block)

		self.assertIn("Process Cloud Inbox Now", cloud_block)
		self.assertNotIn("Test Cloud Connection", cloud_block)
		self.assertNotIn("Sync Pending Attendance Now", cloud_block)
		self.assertNotIn("test_cloud_connection", cloud_block)
		self.assertNotIn("trigger_branch_sync_now", cloud_block)

		# Prohibited controls / leaks MUST NOT appear in Desk JS
		for forbidden in (
			"allow_insecure_attendance_sync_http",
			"attendance_sync_trusted_proxies",
			"api_secret",
			"api_key",
			"console.log",
		):
			self.assertNotIn(forbidden, js_src, f"Forbidden token {forbidden!r} found in attendance_sync_config.js")

		# Existing DocType schema preserved with zero new fields for security overrides
		meta = frappe.get_meta("Attendance Sync Config")
		self.assertTrue(meta.has_field("delivery_mode"))
		self.assertTrue(meta.has_field("fallback_to_outbox_on_direct_failure"))
		self.assertFalse(meta.has_field("allow_insecure_attendance_sync_http"))
		self.assertFalse(meta.has_field("attendance_sync_trusted_proxies"))

		# 2. Server-side RBAC on all three Desk-wired triggers (HR Manager & Guest rejected)
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		hr_user = self._create_user_with_role("HR Manager", "DESKHR")

		for unauthorized_user in (hr_user, "Guest"):
			frappe.set_user(unauthorized_user)
			try:
				with self.assertRaises(frappe.PermissionError):
					transport.test_cloud_connection()
				with self.assertRaises(frappe.PermissionError):
					sync_scheduler.trigger_branch_sync_now()
				with self.assertRaises(frappe.PermissionError):
					sync_scheduler.trigger_cloud_inbox_now()
			finally:
				frappe.set_user("Administrator")

		# 3. Role enforcement + disabled guard + zero credential exposure on test_cloud_connection & triggers
		# Disabled Local Branch: triggers rejected, while test_cloud_connection still runs & never leaks secrets!
		self._set_config(enabled=0, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		with self.assertRaises(frappe.ValidationError):
			sync_scheduler.trigger_branch_sync_now()

		with patch.object(
			transport,
			"post_signed_json",
			return_value=transport.TransportResponse(
				ok=False,
				http_status=401,
				failure_class=transport.FAILURE_AUTH_HOLD,
				error_code="INVALID_SIGNATURE",
				error_message=transport.redact_transport_text(
					f"Auth failed key={self.api_key} secret={self.api_secret}",
					secrets_to_mask=(self.api_key, self.api_secret),
				),
				retryable=True,
			),
		):
			conn_res = transport.test_cloud_connection()
		conn_blob = json.dumps(conn_res, default=str)
		self.assertFalse(conn_res["ok"])
		self.assertNotIn(self.api_key, conn_blob)
		self.assertNotIn(self.api_secret, conn_blob)

		# Enabled Local Branch: trigger_branch_sync_now succeeds with zero secret exposure; trigger_cloud_inbox_now rejected
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		with patch.object(
			sync_scheduler,
			"run_branch_delivery_cycle",
			return_value={"status": "OK", "delivery_mode": constants.DELIVERY_MODE_OUTBOX, "outbox_result": {"synced": 0}},
		), patch.object(
			sync_scheduler,
			"report_branch_watermarks_to_cloud",
			return_value={"status": "Skipped", "reason": "NO_ENABLED_DEVICES", "devices_reported": 0},
		):
			br_res = sync_scheduler.trigger_branch_sync_now()
		br_blob = json.dumps(br_res, default=str)
		self.assertEqual(br_res["status"], "OK")
		self.assertNotIn(self.api_key, br_blob)
		self.assertNotIn(self.api_secret, br_blob)

		with self.assertRaises(frappe.PermissionError):
			sync_scheduler.trigger_cloud_inbox_now()

		# Enabled Cloud HQ: trigger_cloud_inbox_now succeeds with zero secret exposure; Branch actions rejected
		self._set_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()
		with self.assertRaises(frappe.PermissionError):
			transport.test_cloud_connection()
		with self.assertRaises(frappe.PermissionError):
			sync_scheduler.trigger_branch_sync_now()

		cl_res = sync_scheduler.trigger_cloud_inbox_now()
		cl_blob = json.dumps(cl_res, default=str)
		self.assertIn(cl_res["status"], ("OK", "Skipped"))
		self.assertNotIn(self.api_key, cl_blob)
		self.assertNotIn(self.api_secret, cl_blob)


class TestAttendanceSyncConfigDeskJS(FrappeTestCase):
	"""Focused DB-free JS regression tests for attendance_sync_config.js banners & controls."""

	def test_local_branch_intro_banner_punctuation_and_role_banner_rendering(self):
		import subprocess
		from pathlib import Path

		js_path = (
			Path(frappe.get_app_path("jahan_kodak"))
			/ "jahan_kodak"
			/ "doctype"
			/ "attendance_sync_config"
			/ "attendance_sync_config.js"
		)
		driver = f"""
const fs = require("node:fs");
const vm = require("node:vm");

const src = fs.readFileSync({json.dumps(str(js_path))}, "utf8");
const handlers = {{}};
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
		utils: {{ escape_html: (v) => String(v ?? "") }},
		user: {{ has_role: (r) => r === "System Manager" }},
		ui: {{
			form: {{
				on(doctype, map) {{
					handlers[doctype] = map;
				}},
			}},
		}},
		call() {{}},
		msgprint() {{}},
	}},
}};

vm.runInNewContext(src, sandbox, {{ filename: "attendance_sync_config.js" }});
const cfgHandlers = handlers["Attendance Sync Config"];

function createFrm(doc) {{
	return {{
		doc: {{ ...doc }},
		intros: [],
		buttons: [],
		is_dirty() {{ return false; }},
		set_intro(msg, color) {{
			if (msg == null) {{
				this.intros = [];
				return;
			}}
			this.intros.push({{ msg, color: color || null }});
		}},
		clear_custom_buttons() {{
			this.buttons = [];
		}},
		add_custom_button(label, fn, group) {{
			this.buttons.push({{ label, group: group || null }});
		}},
	}};
}}

function snapshot(frm) {{
	return {{ intros: [...frm.intros], buttons: [...frm.buttons] }};
}}

const frm = createFrm({{
	server_role: "Local Branch",
	enabled: 0,
	delivery_mode: "Local Queue -> Sync to Cloud (Async Outbox)",
	fallback_to_outbox_on_direct_failure: 1,
}});
cfgHandlers.refresh(frm);
const localOutboxDisabled = snapshot(frm);

frm.doc.enabled = 1;
frm.doc.delivery_mode = "Direct to Cloud (Immediate Push)";
frm.doc.fallback_to_outbox_on_direct_failure = 1;
cfgHandlers.enabled(frm);
cfgHandlers.delivery_mode(frm);
const localDirectFb1 = snapshot(frm);

frm.doc.fallback_to_outbox_on_direct_failure = 0;
cfgHandlers.fallback_to_outbox_on_direct_failure(frm);
const localDirectFb0 = snapshot(frm);

frm.doc.server_role = "Cloud (HQ)";
frm.doc.enabled = 1;
cfgHandlers.server_role(frm);
const cloudEnabled = snapshot(frm);

frm.doc.enabled = 0;
cfgHandlers.enabled(frm);
const cloudDisabled = snapshot(frm);

process.stdout.write(JSON.stringify({{
	localOutboxDisabled,
	localDirectFb1,
	localDirectFb0,
	cloudEnabled,
	cloudDisabled,
}}));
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
		res = json.loads(proc.stdout)

		# 1. Local Branch Async Outbox (Disabled)
		self.assertEqual(len(res["localOutboxDisabled"]["intros"]), 2)
		outbox_msg = res["localOutboxDisabled"]["intros"][0]["msg"]
		self.assertEqual(
			outbox_msg,
			"Local Branch mode: stages punches from local ZKTeco K70 devices (LAN/USB) and synchronizes them to Cloud HQ (Local Queue -> Sync to Cloud (Async Outbox)). Local branches never create Employee Checkin or Attendance records.",
		)
		self.assertNotIn(".)", outbox_msg)
		self.assertNotIn("..", outbox_msg)
		self.assertEqual(res["localOutboxDisabled"]["intros"][1]["color"], "orange")
		self.assertEqual(
			res["localOutboxDisabled"]["buttons"],
			[{"label": "Test Cloud Connection", "group": "Actions"}],
		)

		# 2. Local Branch Direct Push + Fallback Enabled (Enabled)
		self.assertEqual(len(res["localDirectFb1"]["intros"]), 1)
		fb1_msg = res["localDirectFb1"]["intros"][0]["msg"]
		self.assertEqual(
			fb1_msg,
			"Local Branch mode: stages punches from local ZKTeco K70 devices (LAN/USB) and synchronizes them to Cloud HQ (Direct Push with automatic Outbox fallback enabled). Local branches never create Employee Checkin or Attendance records.",
		)
		self.assertNotIn(".)", fb1_msg)
		self.assertNotIn("..", fb1_msg)
		self.assertEqual(
			res["localDirectFb1"]["buttons"],
			[
				{"label": "Test Cloud Connection", "group": "Actions"},
				{"label": "Sync Pending Attendance Now", "group": "Actions"},
			],
		)

		# 3. Local Branch Direct Push + Fallback Disabled (Enabled)
		self.assertEqual(len(res["localDirectFb0"]["intros"]), 1)
		fb0_msg = res["localDirectFb0"]["intros"][0]["msg"]
		self.assertEqual(
			fb0_msg,
			"Local Branch mode: stages punches from local ZKTeco K70 devices (LAN/USB) and synchronizes them to Cloud HQ (Direct Push with Outbox fallback disabled (bounded Direct Retries only)). Local branches never create Employee Checkin or Attendance records.",
		)
		self.assertNotIn(".)", fb0_msg)
		self.assertNotIn("..", fb0_msg)

		# 4. Cloud (HQ) Enabled & Disabled remain unchanged with strict role separation
		self.assertEqual(len(res["cloudEnabled"]["intros"]), 1)
		self.assertIn("Cloud (HQ) mode:", res["cloudEnabled"]["intros"][0]["msg"])
		self.assertEqual(
			res["cloudEnabled"]["buttons"],
			[{"label": "Process Cloud Inbox Now", "group": "Actions"}],
		)
		self.assertEqual(len(res["cloudDisabled"]["intros"]), 2)
		self.assertEqual(res["cloudDisabled"]["intros"][1]["color"], "orange")
		self.assertEqual(res["cloudDisabled"]["buttons"], [])


