# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 3.4 automated tests for Local Branch Delivery Engines (outbox.py & direct_push.py).

Verification scope:
- Runs strictly on ``development.localhost`` (never touches ``branch01.local``).
- Exercises real MariaDB ``FOR UPDATE SKIP LOCKED`` claiming, ``claim_token`` fencing,
  site-scoped Redis locks & 15-minute adaptive batch-size hints, canonical Phase 1
  HMAC signing/verification, and real Step 3.3 Cloud ``api.py`` wire compatibility.
- Verifies Local Branch invariants: zero local ``Employee Checkin`` creation, zero
  ``Shift Type.last_sync_of_checkin`` modifications, intact device pull watermark
  (``last_pulled_punch_time``), monotonic ``W_branch`` (``last_sync_watermark``), and
  zero secret leakage in logs, DB fields, or exceptions.
- Cleans up all created database records, Redis keys, and config state.
"""

from __future__ import annotations

import gzip
import json
import secrets
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse
from unittest.mock import patch

import frappe
import frappe.app
import frappe.handler
import frappe.utils.response
import requests
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from jahan_kodak.biometric import (
	auth,
	constants,
	direct_push,
	inbox,
	locks,
	outbox,
	transport,
)


class TestBiometricPhase3Delivery(FrappeTestCase):
	"""Comprehensive Step 3.4 tests for Mode B Outbox, Mode A Direct Push, HTTP 413, and Mode Switching."""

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
			"hmac_replay_window_seconds": cfg.hmac_replay_window_seconds,
			"pull_safety_overlap_minutes": cfg.pull_safety_overlap_minutes,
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

		self.branch_id = f"DLV_BR_{self._run_tag}"
		self.api_key = f"dlv_key_{self._run_tag}_SecretKeyVal"
		self.api_secret = f"dlv_sec_{self._run_tag}_UltraSecretHmac!"
		self.cloud_url = "https://erp.jahankodak.com"

		self.branch_name = self._create_branch(self.branch_id)
		self._set_branch_config(
			enabled=1,
			server_role=constants.SERVER_ROLE_BRANCH,
			delivery_mode=constants.DELIVERY_MODE_OUTBOX,
			fallback=1,
			batch_size=100,
			max_retry_attempts=3,
		)
		outbox.clear_adaptive_batch_size_hint(self.branch_id)
		frappe.db.commit()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		outbox.clear_adaptive_batch_size_hint(self.branch_id)

		sn_pattern = f"SN-DLV-{self._run_tag}%"
		for dt, field in (
			("Attendance Sync Outbox", "device_serial_number"),
			("Attendance Sync Inbox", "device_serial_number"),
			("Biometric Punch Log", "device_serial_number"),
			("Employee Checkin", "device_id"),
		):
			frappe.db.sql(f"DELETE FROM `tab{dt}` WHERE `{field}` LIKE %s", (sn_pattern,))

		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `branch_id` = %s OR `message` LIKE %s",
			(self.branch_id, f"%{self._run_tag}%"),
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

	def _create_cloud_branch_master(self, branch_id: str, api_key: str, api_secret: str, is_active: int = 1) -> str:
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

	def _set_branch_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_BRANCH,
		delivery_mode: str = constants.DELIVERY_MODE_OUTBOX,
		fallback: int = 1,
		batch_size: int = 100,
		max_retry_attempts: int = 3,
		use_gzip: int = 1,
		api_key: str | None = None,
		api_secret: str | None = None,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = self.branch_name
		cfg.branch_id = self.branch_id
		cfg.cloud_url = self.cloud_url
		cfg.api_key = api_key if api_key is not None else self.api_key
		cfg.api_secret = api_secret if api_secret is not None else self.api_secret
		cfg.delivery_mode = delivery_mode
		cfg.fallback_to_outbox_on_direct_failure = fallback
		cfg.enable_gzip_compression = use_gzip
		cfg.batch_size = batch_size
		cfg.http_timeout_seconds = 15
		cfg.max_retry_attempts = max_retry_attempts
		cfg.hmac_replay_window_seconds = 300
		cfg.pull_safety_overlap_minutes = 10
		cfg.default_debounce_minutes = 5
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides):
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-DLV-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"SN-DLV-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.70.201",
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
				"first_name": f"DlvEmp{suffix}_{self._run_tag}",
				"employee_number": f"DLVE-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1992-05-15",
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
				"name": f"_JK_DLV_SHIFT_{self._run_tag}_{suffix}",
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

	def _stage_local_punch(
		self,
		dev,
		*,
		pin: str,
		punch_time: datetime | str,
		source_channel: str = "LAN Pull",
		punch_state_code: int = 0,
		verify_type_code: int = 1,
		status: str = constants.PUNCH_STATUS_PENDING,
		raw_payload: str | None = None,
	):
		ts = constants.normalize_punch_time(punch_time)
		uid = constants.compute_punch_uid(dev.serial_number, pin, ts)
		payload_str = raw_payload or constants.canonical_json_bytes(
			{
				"device_serial_number": dev.serial_number,
				"device_user_id": pin,
				"punch_time": constants.format_punch_time(ts),
				"source_channel": source_channel,
			}
		).decode("utf-8")
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": uid,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": dev.branch,
				"branch_id": dev.branch_id,
				"device_user_id": pin,
				"punch_time": ts,
				"punch_state_code": punch_state_code,
				"verify_type_code": verify_type_code,
				"source_channel": source_channel,
				"status": status,
				"last_outcome_code": "STAGED_PENDING",
				"raw_payload": payload_str,
				"processing_history": constants.append_processing_history(
					None,
					{"event": "STAGED_IN_TEST", "status": status},
				),
			}
		).insert(ignore_permissions=True)
		return doc

	def _create_user_with_role(self, role: str, suffix: str) -> str:
		email = f"dlv_{suffix}_{self._run_tag.lower()}@example.com"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Dlv{suffix}",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": role}],
			}
		).insert(ignore_permissions=True)
		self._track("User", doc.name)
		return email

	def _decode_signed_request(
		self,
		*,
		method: str,
		url: str,
		headers: dict[str, str],
		data: bytes,
		verify_hmac: bool = True,
		expected_secret: str | None = None,
	) -> tuple[str, dict[str, Any]]:
		"""Verify Phase 1 HMAC signature over raw transmitted wire bytes and decode JSON payload."""
		parsed = urlparse(url)
		endpoint = parsed.path
		enc = (headers.get("Content-Encoding") or "identity").strip().lower()
		if verify_hmac:
			expected_sig = auth.compute_hmac_signature(
				api_secret=expected_secret or self.api_secret,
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

		raw_json = gzip.decompress(data) if enc == "gzip" else data
		return endpoint, json.loads(raw_json.decode("utf-8"))

	def _json_resp(
		self,
		status_code: int,
		body: dict[str, Any],
		*,
		headers: dict[str, str] | None = None,
	) -> SimpleNamespace:
		return SimpleNamespace(
			status_code=status_code,
			headers=headers or {"Content-Type": "application/json"},
			text=json.dumps({"message": body}),
		)

	# ------------------------------------------------------------------
	# 1. Mode B Outbox: Enqueue, Normal & Duplicate Delivery, Cross-Channel Dedup & Watermarks
	# ------------------------------------------------------------------
	def test_outbox_enqueue_normal_delivery_duplicate_idempotency_and_watermarks(self):
		shift_orig = "2026-12-20 00:00:00"
		shift = self._create_shift_type("OB1", last_sync=shift_orig)
		pull_wm_orig = datetime(2026, 12, 23, 12, 0, 0)
		dev = self._create_device(
			"OB01",
			last_pulled_punch_time=pull_wm_orig,
			last_successful_pull_at=datetime(2026, 12, 23, 12, 5, 0),
			last_device_time=datetime(2026, 12, 23, 12, 5, 0),
		)

		t1 = datetime(2026, 12, 23, 8, 0, 0)
		t2 = datetime(2026, 12, 23, 8, 15, 0)
		p1 = self._stage_local_punch(dev, pin="1001", punch_time=t1, source_channel="LAN Pull")
		p2 = self._stage_local_punch(dev, pin="1002", punch_time=t2, source_channel="USB Import")
		frappe.db.commit()

		# Idempotent enqueue: first call enqueues 2; second call enqueues 0; direct single-enqueue returns ALREADY_EXISTS
		enq1 = outbox.enqueue_pending_punches_to_outbox()
		self.assertEqual(enq1["enqueued"], 2)
		enq2 = outbox.enqueue_pending_punches_to_outbox()
		self.assertEqual(enq2["enqueued"], 0)
		dup_enq = outbox.enqueue_punch_to_outbox(p1.name)
		self.assertEqual(dup_enq["status"], "ALREADY_EXISTS")

		# Verify canonical event_id, punch_uid, and payload_hash match inbox.py contract bit-for-bit
		ob1 = frappe.get_doc("Attendance Sync Outbox", p1.name)
		expected_canon = inbox.build_canonical_event_dict(
			branch_id=self.branch_id,
			device_serial_number=dev.serial_number,
			device_user_id="1001",
			punch_time=t1,
			punch_state_code=0,
			verify_type_code=1,
			branch_source_channel="LAN Pull",
			raw_payload=p1.raw_payload,
		)
		self.assertEqual(ob1.event_id, p1.name)
		self.assertEqual(ob1.payload_hash, inbox.compute_event_payload_hash(expected_canon))
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p1.name, "status"), constants.PUNCH_STATUS_QUEUED)

		# Drain via simulated Cloud /receive_attendance_batch (p1 ACCEPTED, p2 DUPLICATE_INBOX)
		seen_nonces: set[str] = set()

		def _cloud_sender(method, url, headers, data, **_kw):
			endpoint, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			self.assertEqual(endpoint, transport.ENDPOINT_RECEIVE_BATCH)
			self.assertEqual(payload["branch_id"], self.branch_id)
			nonce = headers[constants.HEADER_NONCE]
			self.assertNotIn(nonce, seen_nonces)
			seen_nonces.add(nonce)

			results = []
			for ev in payload["events"]:
				status = "ACCEPTED" if ev["event_id"] == p1.name else "DUPLICATE_INBOX"
				results.append(
					{
						"event_id": ev["event_id"],
						"status": status,
						"inbox_id": ev["event_id"],
						"inbox_status": "Received" if status == "ACCEPTED" else "Processed",
						"punch_outcome": "PROCESSED" if status == "DUPLICATE_INBOX" else None,
						"employee_checkin": "EMP-CKIN-TEST-01" if status == "DUPLICATE_INBOX" else None,
					}
				)
			return self._json_resp(200, {"status": "OK", "accepted": 1, "duplicates": 1, "rejected": 0, "results": results})

		res = outbox.sync_outbox_to_cloud(http_sender=_cloud_sender)
		self.assertEqual(res["status"], "OK")
		self.assertEqual(res["synced"], 2)
		self.assertEqual(res["retried"], 0)
		self.assertEqual(res["dead_lettered"], 0)
		self.assertIsNotNone(res["run_log"])

		# Both Outbox rows -> Synced; both Punch Logs -> Synced to Cloud with append-only history
		for uid in (p1.name, p2.name):
			self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", uid, "status"), constants.OUTBOX_STATUS_SYNCED)
			pl = frappe.get_doc("Biometric Punch Log", uid)
			self.assertEqual(pl.status, constants.PUNCH_STATUS_SYNCED)
			self.assertIsNone(pl.employee_checkin)
			history = json.loads(pl.processing_history)
			self.assertGreaterEqual(len(history), 3)
			self.assertEqual(history[-1]["event"], "OUTBOX_SYNCED_TO_CLOUD")

		self.assertEqual(
			frappe.db.get_value("Biometric Punch Log", p2.name, "cloud_employee_checkin"),
			"EMP-CKIN-TEST-01",
		)

		# Watermark separation & Local Branch HR isolation:
		# - Device pull watermark (last_pulled_punch_time) UNCHANGED
		# - Branch delivery watermark (W_branch = last_sync_watermark) ADVANCED monotonically
		# - ZERO local Employee Checkin created; Shift Type.last_sync_of_checkin UNTOUCHED
		dev.reload()
		self.assertEqual(constants.normalize_punch_time(dev.last_pulled_punch_time), pull_wm_orig)
		self.assertIsNotNone(dev.last_sync_watermark)
		self.assertGreaterEqual(constants.normalize_punch_time(dev.last_sync_watermark), t2)
		self.assertEqual(frappe.db.count("Employee Checkin", {"device_id": dev.serial_number}), 0)
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			shift_orig,
		)

		# Re-enqueueing an already-synced punch reconciles without downgrading Synced to Cloud!
		re_enq = outbox.enqueue_punch_to_outbox(p1.name)
		self.assertEqual(re_enq["status"], "ALREADY_EXISTS")
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p1.name, "status"), constants.PUNCH_STATUS_SYNCED)

	# ------------------------------------------------------------------
	# 2. Outbox Lease Expiration Reclamation & Stale-Worker claim_token Fencing
	# ------------------------------------------------------------------
	def test_outbox_lease_reclaim_and_stale_worker_claim_token_fencing(self):
		dev = self._create_device("FENCE01")
		ref_now = datetime(2026, 12, 23, 14, 0, 0)

		p_expired = self._stage_local_punch(dev, pin="2001", punch_time=datetime(2026, 12, 23, 9, 0, 0))
		p_fenced = self._stage_local_punch(dev, pin="2002", punch_time=datetime(2026, 12, 23, 9, 5, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		# Simulate expired Sending lease on p_expired -> reclaimed and delivered cleanly
		frappe.db.sql(
			"""
			UPDATE `tabAttendance Sync Outbox`
			SET `status` = %s,
			    `locked_by` = 'crashed_worker_old',
			    `claim_token` = 'old_dead_token',
			    `lease_expires_at` = %s
			WHERE `name` = %s
			""",
			(constants.OUTBOX_STATUS_SENDING, ref_now - timedelta(minutes=10), p_expired.name),
		)
		frappe.db.commit()

		# While Worker A holds p_fenced, simulate Worker B reclaiming & taking over p_fenced BEFORE Worker A finishes!
		def _steal_lease_for_worker_b(old_token: str, claimed_ids: list[str]) -> None:
			if p_fenced.name in claimed_ids:
				frappe.db.sql(
					"""
					UPDATE `tabAttendance Sync Outbox`
					SET `status` = %s,
					    `locked_by` = 'newer_worker_b',
					    `claim_token` = 'fresh_worker_b_token',
					    `lease_expires_at` = %s
					WHERE `name` = %s
					""",
					(constants.OUTBOX_STATUS_SENDING, ref_now + timedelta(minutes=5), p_fenced.name),
				)
				frappe.db.commit()

		def _ok_sender(method, url, headers, data, **_kw):
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			return self._json_resp(
				200,
				{
					"status": "OK",
					"results": [{"event_id": ev["event_id"], "status": "ACCEPTED", "inbox_id": ev["event_id"]} for ev in payload["events"]],
				},
			)

		res = outbox.sync_outbox_to_cloud(
			worker_id="stale_worker_a",
			reference_now=ref_now,
			enqueue_pending=False,
			max_batches=1,
			before_send_hook=_steal_lease_for_worker_b,
			http_sender=_ok_sender,
		)
		self.assertEqual(res["reclaimed"], 1)
		self.assertEqual(res["synced"], 1)
		self.assertEqual(res["fenced_conflicts"], 1)

		# p_expired was reclaimed and synced; p_fenced STILL belongs to Worker B (stale Worker A did NOT overwrite it!)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_expired.name, "status"), constants.OUTBOX_STATUS_SYNCED)
		fenced_row = frappe.db.get_value(
			"Attendance Sync Outbox",
			p_fenced.name,
			["status", "locked_by", "claim_token"],
			as_dict=True,
		)
		self.assertEqual(fenced_row["status"], constants.OUTBOX_STATUS_SENDING)
		self.assertEqual(fenced_row["locked_by"], "newer_worker_b")
		self.assertEqual(fenced_row["claim_token"], "fresh_worker_b_token")
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_fenced.name, "status"), constants.PUNCH_STATUS_QUEUED)

		# Now Worker B legitimately completes p_fenced using its own token!
		completed_b = locks.complete_leased_row(
			"Attendance Sync Outbox",
			name=p_fenced.name,
			claim_token="fresh_worker_b_token",
			expected_locked_status=constants.OUTBOX_STATUS_SENDING,
			new_status=constants.OUTBOX_STATUS_SYNCED,
			extra_fields={"synced_at": ref_now},
			now_dt=ref_now,
		)
		self.assertTrue(completed_b)
		frappe.db.commit()

	# ------------------------------------------------------------------
	# 3. Outbox HTTP 413: Preflight, Server Split, 15-min Redis Hint, Fencing & Single-Item Dead Letter
	# ------------------------------------------------------------------
	def test_outbox_http_413_preflight_server_split_adaptive_hint_and_single_item_dead_letter(self):
		dev = self._create_device("H413")
		ref_now = datetime(2026, 12, 23, 15, 0, 0)
		self._set_branch_config(batch_size=6, max_retry_attempts=3)
		frappe.db.commit()

		# Part A: Server HTTP 413 on multi-event batch (N=6 -> 3 -> 1)
		punches = [
			self._stage_local_punch(dev, pin=f"300{i}", punch_time=datetime(2026, 12, 23, 10, i, 0))
			for i in range(6)
		]
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		observed_batch_sizes: list[int] = []

		def _server_413_over_2(method, url, headers, data, **_kw):
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			n = len(payload["events"])
			observed_batch_sizes.append(n)
			if n > 2:
				return self._json_resp(413, {"error_code": "PAYLOAD_TOO_LARGE", "message": "Proxy body limit exceeded"})
			return self._json_resp(
				200,
				{
					"status": "OK",
					"results": [{"event_id": ev["event_id"], "status": "ACCEPTED", "inbox_id": ev["event_id"]} for ev in payload["events"]],
				},
			)

		# First run limited to 2 batches so we can observe the active 15-min Redis hint before 3-success auto-clear!
		res_split = outbox.sync_outbox_to_cloud(
			batch_size=6,
			max_batches=2,
			reference_now=ref_now,
			enqueue_pending=False,
			http_sender=_server_413_over_2,
		)
		# Batch 1: N=6 -> 413 -> halve to 3; Batch 2: N=3 -> 413 -> halve to 1!
		self.assertEqual(observed_batch_sizes, [6, 3])
		self.assertEqual(res_split["synced"], 0)
		self.assertEqual(res_split["split_events"], 9)
		self.assertEqual(res_split["effective_batch_size"], 1)

		# Verify NO row incremented retry_count, NO row marked Synced, and Attendance Sync Config.batch_size UNCHANGED!
		for p in punches:
			row = frappe.db.get_value(
				"Attendance Sync Outbox",
				p.name,
				["status", "retry_count", "last_http_status"],
				as_dict=True,
			)
			self.assertEqual(row["status"], constants.OUTBOX_STATUS_RETRY)
			self.assertEqual(row["retry_count"], 0)
			self.assertEqual(row["last_http_status"], 413)

		self.assertEqual(frappe.get_single("Attendance Sync Config").batch_size, 6)
		self.assertEqual(outbox.get_adaptive_batch_size_hint(self.branch_id), 1)
		ttl = frappe.cache.ttl(outbox.adaptive_batch_hint_key(self.branch_id))
		self.assertGreater(ttl, 600)
		self.assertLessEqual(ttl, outbox.ADAPTIVE_BATCH_SIZE_TTL_SECONDS)

		# Next run picks up the active Redis adaptive hint (=1) automatically, drains all 6 rows cleanly,
		# and auto-clears the adaptive hint after 3 consecutive successful batches!
		res_drain = outbox.sync_outbox_to_cloud(
			batch_size=6,
			max_batches=10,
			reference_now=ref_now,
			enqueue_pending=False,
			http_sender=_server_413_over_2,
		)
		self.assertEqual(res_drain["synced"], 6)
		self.assertIsNone(outbox.get_adaptive_batch_size_hint(self.branch_id))
		for p in punches:
			self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p.name, "status"), constants.OUTBOX_STATUS_SYNCED)
			self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p.name, "retry_count"), 0)

		# Part B: Preflight size overflow on N=2 splits locally WITHOUT sending doomed oversized HTTP request
		p_pre1 = self._stage_local_punch(dev, pin="3101", punch_time=datetime(2026, 12, 23, 11, 0, 0), raw_payload="A" * 500)
		p_pre2 = self._stage_local_punch(dev, pin="3102", punch_time=datetime(2026, 12, 23, 11, 1, 0), raw_payload="B" * 500)
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		# Compute single-event wire size so 1 event fits but 2 events exceed max_compressed_bytes
		preflight_calls: list[int] = []

		def _preflight_ok_sender(method, url, headers, data, **_kw):
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			preflight_calls.append(len(payload["events"]))
			return self._json_resp(
				200,
				{
					"status": "OK",
					"results": [{"event_id": ev["event_id"], "status": "ACCEPTED", "inbox_id": ev["event_id"]} for ev in payload["events"]],
				},
			)

		# Uncompressed/non-gzip test makes size threshold exact & deterministic
		self._set_branch_config(batch_size=6, use_gzip=0)
		frappe.db.commit()
		res_pre = outbox.sync_outbox_to_cloud(
			batch_size=2,
			max_batches=5,
			reference_now=ref_now,
			enqueue_pending=False,
			max_compressed_bytes=1200,
			http_sender=_preflight_ok_sender,
		)
		# Batch of 2 (~1600B) never hit network; split locally to 1+1 and both succeeded!
		self.assertEqual(preflight_calls, [1, 1])
		self.assertEqual(res_pre["synced"], 2)
		self.assertEqual(res_pre["split_events"], 2)
		outbox.clear_adaptive_batch_size_hint(self.branch_id)

		# Part C: Single oversized event (N==1) -> Dead Letter (SINGLE_ITEM_TOO_LARGE) while sibling drains!
		p_huge = self._stage_local_punch(
			dev,
			pin="3201",
			punch_time=datetime(2026, 12, 23, 11, 10, 0),
			raw_payload="X" * 2000,
		)
		p_small = self._stage_local_punch(
			dev,
			pin="3202",
			punch_time=datetime(2026, 12, 23, 11, 11, 0),
			raw_payload="ok",
		)
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		res_single = outbox.sync_outbox_to_cloud(
			batch_size=1,
			max_batches=5,
			reference_now=ref_now,
			enqueue_pending=False,
			max_compressed_bytes=1200,
			http_sender=_preflight_ok_sender,
		)
		self.assertEqual(res_single["dead_lettered"], 1)
		self.assertEqual(res_single["synced"], 1)
		huge_ob = frappe.db.get_value(
			"Attendance Sync Outbox",
			p_huge.name,
			["status", "last_http_status", "last_error"],
			as_dict=True,
		)
		self.assertEqual(huge_ob["status"], constants.OUTBOX_STATUS_DEAD_LETTER)
		self.assertEqual(huge_ob["last_http_status"], 413)
		self.assertIn("SINGLE_ITEM_TOO_LARGE", huge_ob["last_error"])
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_huge.name, "status"), constants.PUNCH_STATUS_ERROR)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_huge.name, "last_outcome_code"), "SINGLE_ITEM_TOO_LARGE")
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_small.name, "status"), constants.OUTBOX_STATUS_SYNCED)

		# Part D: Stale worker receiving HTTP 413 after lease theft MUST NOT overwrite newer claim!
		p_413_fence1 = self._stage_local_punch(dev, pin="3301", punch_time=datetime(2026, 12, 23, 11, 20, 0))
		p_413_fence2 = self._stage_local_punch(dev, pin="3302", punch_time=datetime(2026, 12, 23, 11, 21, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)
		outbox.clear_adaptive_batch_size_hint(self.branch_id)

		def _steal_first_before_413(_tok, claimed_ids):
			frappe.db.sql(
				"""
				UPDATE `tabAttendance Sync Outbox`
				SET `locked_by` = 'winner_worker', `claim_token` = 'winner_token'
				WHERE `name` = %s
				""",
				(claimed_ids[0],),
			)
			frappe.db.commit()

		res_413_fence = outbox.sync_outbox_to_cloud(
			batch_size=2,
			max_batches=1,
			reference_now=ref_now,
			enqueue_pending=False,
			before_send_hook=_steal_first_before_413,
			http_sender=lambda **_kw: self._json_resp(413, {"error_code": "PAYLOAD_TOO_LARGE", "message": "Too big"}),
		)
		self.assertEqual(res_413_fence["fenced_conflicts"], 1)
		self.assertEqual(res_413_fence["split_events"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_413_fence1.name, "claim_token"), "winner_token")
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_413_fence2.name, "status"), constants.OUTBOX_STATUS_RETRY)

	# ------------------------------------------------------------------
	# 4. Outbox Incomplete HTTP 200, Retries, Dead Letter, Key Rotation 401/403 & Secret Redaction
	# ------------------------------------------------------------------
	def test_outbox_partial_missing_event_id_retries_dead_letter_and_key_rotation_recovery(self):
		dev = self._create_device("ERR01")
		ref_now = datetime(2026, 12, 23, 16, 0, 0)
		self._set_branch_config(batch_size=10, max_retry_attempts=2)
		frappe.db.commit()

		p_ok = self._stage_local_punch(dev, pin="4001", punch_time=datetime(2026, 12, 23, 12, 0, 0))
		p_missing = self._stage_local_punch(dev, pin="4002", punch_time=datetime(2026, 12, 23, 12, 1, 0))
		p_perm = self._stage_local_punch(dev, pin="4003", punch_time=datetime(2026, 12, 23, 12, 2, 0))
		p_retry = self._stage_local_punch(dev, pin="4004", punch_time=datetime(2026, 12, 23, 12, 3, 0))
		p_corrupt = self._stage_local_punch(dev, pin="4005", punch_time=datetime(2026, 12, 23, 12, 4, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		# Corrupt stored payload_json on p_corrupt -> isolated to Dead Letter without blocking siblings
		frappe.db.set_value("Attendance Sync Outbox", p_corrupt.name, "payload_json", "{corrupt-json")
		frappe.db.commit()

		def _mixed_sender(method, url, headers, data, **_kw):
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			results = []
			for ev in payload["events"]:
				eid = ev["event_id"]
				if eid == p_ok.name:
					results.append({"event_id": eid, "status": "ACCEPTED", "inbox_id": eid})
				elif eid == p_missing.name:
					# Deliberately omit p_missing from HTTP 200 results!
					continue
				elif eid == p_perm.name:
					results.append(
						{
							"event_id": eid,
							"status": "PERMANENT_REJECTED",
							"error_code": "DEVICE_BRANCH_MISMATCH",
							"error_message": f"Owned by another branch secret={self.api_secret}",
						}
					)
				elif eid == p_retry.name:
					results.append(
						{
							"event_id": eid,
							"status": "RETRYABLE_ERROR",
							"error_code": "INBOX_INSERT_ERROR",
							"error_message": "Temporary DB lock timeout",
						}
					)
			return self._json_resp(200, {"status": "PARTIAL", "results": results})

		res1 = outbox.sync_outbox_to_cloud(
			reference_now=ref_now,
			enqueue_pending=False,
			max_batches=1,
			rand_fn=lambda: 0.5,
			http_sender=_mixed_sender,
		)
		self.assertEqual(res1["synced"], 1)
		self.assertEqual(res1["dead_lettered"], 2)  # p_corrupt + p_perm
		self.assertEqual(res1["retried"], 2)  # p_missing + p_retry

		# Verify omitted event was NEVER marked Synced
		miss_ob = frappe.db.get_value(
			"Attendance Sync Outbox", p_missing.name, ["status", "retry_count", "last_error"], as_dict=True
		)
		self.assertEqual(miss_ob["status"], constants.OUTBOX_STATUS_RETRY)
		self.assertEqual(miss_ob["retry_count"], 1)
		self.assertIn("MISSING_FROM_CLOUD_RESPONSE", miss_ob["last_error"])

		# Verify permanent rejection went straight to Dead Letter with secret redacted!
		perm_ob = frappe.db.get_value(
			"Attendance Sync Outbox", p_perm.name, ["status", "last_error"], as_dict=True
		)
		self.assertEqual(perm_ob["status"], constants.OUTBOX_STATUS_DEAD_LETTER)
		self.assertNotIn(self.api_secret, perm_ob["last_error"])
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_perm.name, "status"), constants.PUNCH_STATUS_ERROR)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_corrupt.name, "status"), constants.OUTBOX_STATUS_DEAD_LETTER)

		# Bounded retry escalation: 2nd failure (max_retry_attempts=2) escalates p_retry & p_missing -> Dead Letter!
		res2 = outbox.sync_outbox_to_cloud(
			reference_now=ref_now + timedelta(minutes=10),
			enqueue_pending=False,
			max_batches=1,
			rand_fn=lambda: 0.5,
			http_sender=lambda **_kw: self._json_resp(503, {"error_code": "INBOX_INGEST_FAILED", "message": "Down"}),
		)
		self.assertEqual(res2["dead_lettered"], 2)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_retry.name, "status"), constants.OUTBOX_STATUS_DEAD_LETTER)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_missing.name, "status"), constants.OUTBOX_STATUS_DEAD_LETTER)

		# Key rotation (HTTP 401 AUTH_HOLD -> 300s slow backoff floor -> recovers once keys match!)
		self._set_branch_config(batch_size=10, max_retry_attempts=5)
		p_rot = self._stage_local_punch(dev, pin="4010", punch_time=datetime(2026, 12, 23, 12, 10, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)

		res_401 = outbox.sync_outbox_to_cloud(
			reference_now=ref_now,
			enqueue_pending=False,
			max_batches=1,
			rand_fn=lambda: 0.5,
			http_sender=lambda **_kw: self._json_resp(
				401,
				{"error_code": "INVALID_SIGNATURE", "message": f"Key mismatch api_secret={self.api_secret} api_key={self.api_key}"},
			),
		)
		self.assertEqual(res_401["retried"], 1)
		rot_row = frappe.db.get_value(
			"Attendance Sync Outbox",
			p_rot.name,
			["status", "retry_count", "next_retry_at", "last_http_status", "last_error"],
			as_dict=True,
		)
		self.assertEqual(rot_row["status"], constants.OUTBOX_STATUS_RETRY)
		self.assertEqual(rot_row["last_http_status"], 401)
		self.assertGreaterEqual((rot_row["next_retry_at"] - ref_now).total_seconds(), 300)
		self.assertNotIn(self.api_secret, rot_row["last_error"])
		self.assertNotIn(self.api_key, rot_row["last_error"])

		# Once keys match and backoff elapses, punch delivers automatically!
		res_rot_ok = outbox.sync_outbox_to_cloud(
			reference_now=ref_now + timedelta(minutes=6),
			enqueue_pending=False,
			max_batches=1,
			http_sender=lambda method, url, headers, data, **_kw: self._json_resp(
				200,
				{"status": "OK", "results": [{"event_id": p_rot.name, "status": "ACCEPTED", "inbox_id": p_rot.name}]},
			),
		)
		self.assertEqual(res_rot_ok["synced"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_rot.name, "status"), constants.OUTBOX_STATUS_SYNCED)

		# HTTP 429 Retry-After respected
		p_429 = self._stage_local_punch(dev, pin="4011", punch_time=datetime(2026, 12, 23, 12, 11, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)
		outbox.sync_outbox_to_cloud(
			reference_now=ref_now,
			enqueue_pending=False,
			max_batches=1,
			rand_fn=lambda: 0.5,
			http_sender=lambda **_kw: self._json_resp(
				429,
				{"error_code": "RATE_LIMITED", "message": "Slow down"},
				headers={"Content-Type": "application/json", "Retry-After": "180"},
			),
		)
		next_429 = frappe.db.get_value("Attendance Sync Outbox", p_429.name, "next_retry_at")
		self.assertGreaterEqual((next_429 - ref_now).total_seconds(), 180)

	# ------------------------------------------------------------------
	# 5. Mode A Direct Push: Outcomes, Fallback On/Off, Stale Recovery, Lock & HTTP 413
	# ------------------------------------------------------------------
	def test_direct_push_delivery_fallback_retry_stale_recovery_and_http_413(self):
		dev = self._create_device("DIR01")
		ref_now = datetime(2026, 12, 23, 17, 0, 0)
		self._set_branch_config(
			delivery_mode=constants.DELIVERY_MODE_DIRECT,
			fallback=1,
			batch_size=10,
			max_retry_attempts=2,
		)
		frappe.db.commit()

		# Part A: Mixed durable Cloud outcomes + permanent reject + omitted event (spills to Outbox!)
		p_proc = self._stage_local_punch(dev, pin="5001", punch_time=datetime(2026, 12, 23, 13, 0, 0))
		p_unmap = self._stage_local_punch(dev, pin="5002", punch_time=datetime(2026, 12, 23, 13, 1, 0))
		p_queued = self._stage_local_punch(dev, pin="5003", punch_time=datetime(2026, 12, 23, 13, 2, 0))
		p_perm = self._stage_local_punch(dev, pin="5004", punch_time=datetime(2026, 12, 23, 13, 3, 0))
		p_miss = self._stage_local_punch(dev, pin="5005", punch_time=datetime(2026, 12, 23, 13, 4, 0))
		frappe.db.commit()

		def _direct_mixed_sender(method, url, headers, data, **_kw):
			endpoint, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			self.assertEqual(endpoint, transport.ENDPOINT_PUSH_DIRECT)
			results = []
			for ev in payload["events"]:
				eid = ev["event_id"]
				if eid == p_proc.name:
					results.append({"event_id": eid, "status": "PROCESSED", "outcome_code": "CHECKIN_CREATED", "employee_checkin": "ECK-DIR-01"})
				elif eid == p_unmap.name:
					results.append({"event_id": eid, "status": "UNMAPPED_EMPLOYEE", "outcome_code": "UNMAPPED_EMPLOYEE"})
				elif eid == p_queued.name:
					results.append({"event_id": eid, "status": "ACCEPTED_QUEUED", "outcome_code": "DEFERRED_TO_INBOX_RETRY"})
				elif eid == p_perm.name:
					results.append({"event_id": eid, "status": "PERMANENT_REJECTED", "error_code": "DEVICE_BRANCH_MISMATCH", "error_message": "Wrong branch"})
				elif eid == p_miss.name:
					continue
			return self._json_resp(200, {"status": "PARTIAL", "results": results})

		res_a = direct_push.push_pending_punches_direct(reference_now=ref_now, max_batches=1, http_sender=_direct_mixed_sender)
		self.assertEqual(res_a["status"], "OK")
		self.assertEqual(res_a["run_type"], direct_push.RUN_TYPE_DIRECT_PUSH)
		self.assertEqual(res_a["synced"], 3)
		self.assertEqual(res_a["permanent_failed"], 1)
		self.assertEqual(res_a["spilled_to_outbox"], 1)

		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_proc.name, "status"), constants.PUNCH_STATUS_SYNCED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_proc.name, "cloud_employee_checkin"), "ECK-DIR-01")
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_unmap.name, "status"), constants.PUNCH_STATUS_SYNCED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_unmap.name, "cloud_status"), "UNMAPPED_EMPLOYEE")
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_queued.name, "status"), constants.PUNCH_STATUS_SYNCED)

		# Permanent rejected did NOT spill to Outbox
		self.assertFalse(frappe.db.exists("Attendance Sync Outbox", p_perm.name))
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_perm.name, "status"), constants.PUNCH_STATUS_DIRECT_FAILED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_perm.name, "direct_retry_count"), 2)

		# Omitted event spilled to Outbox with delivery_origin = "Direct Push Fallback"
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_miss.name, "delivery_origin"), outbox.DELIVERY_ORIGIN_DIRECT_FALLBACK)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_miss.name, "status"), constants.PUNCH_STATUS_QUEUED)

		# Part B: Network timeout with fallback=1 spills to Outbox cleanly
		p_net = self._stage_local_punch(dev, pin="5006", punch_time=datetime(2026, 12, 23, 13, 10, 0))
		frappe.db.commit()

		def _timeout_sender(**_kw):
			raise requests.exceptions.ReadTimeout("Simulated Cloud read timeout")

		res_fb = direct_push.push_pending_punches_direct(reference_now=ref_now, max_batches=1, http_sender=_timeout_sender)
		self.assertEqual(res_fb["spilled_to_outbox"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_net.name, "status"), constants.OUTBOX_STATUS_PENDING)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_net.name, "delivery_origin"), outbox.DELIVERY_ORIGIN_DIRECT_FALLBACK)

		# Part C: Fallback disabled (fallback=0) -> bounded Direct Retry -> Exhausted -> Manual Spill
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_DIRECT, fallback=0, max_retry_attempts=2)
		p_nofb = self._stage_local_punch(dev, pin="5007", punch_time=datetime(2026, 12, 23, 13, 15, 0))
		frappe.db.commit()

		res_nf1 = direct_push.push_pending_punches_direct(
			reference_now=ref_now, max_batches=1, rand_fn=lambda: 0.5, http_sender=_timeout_sender
		)
		self.assertEqual(res_nf1["retried"], 1)
		self.assertFalse(frappe.db.exists("Attendance Sync Outbox", p_nofb.name))
		nf1_row = frappe.db.get_value(
			"Biometric Punch Log", p_nofb.name, ["status", "direct_retry_count", "next_direct_retry_at"], as_dict=True
		)
		self.assertEqual(nf1_row["status"], constants.PUNCH_STATUS_DIRECT_FAILED)
		self.assertEqual(nf1_row["direct_retry_count"], 1)
		self.assertIsNotNone(nf1_row["next_direct_retry_at"])

		# 2nd attempt after backoff -> Direct Retry run_type -> exhausted!
		res_nf2 = direct_push.push_pending_punches_direct(
			reference_now=ref_now + timedelta(minutes=5),
			max_batches=1,
			rand_fn=lambda: 0.5,
			http_sender=_timeout_sender,
		)
		self.assertEqual(res_nf2["run_type"], direct_push.RUN_TYPE_DIRECT_RETRY)
		self.assertEqual(res_nf2["permanent_failed"], 1)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_nofb.name, "last_outcome_code"), "DIRECT_RETRY_EXHAUSTED")

		# Operator manual spill moves exhausted punch into Outbox cleanly
		spill_res = direct_push.spill_failed_direct_punches_to_outbox(punch_uids=[p_nofb.name, p_proc.name])
		self.assertEqual(spill_res["spilled_count"], 1)
		self.assertEqual(spill_res["spilled_punch_uids"], [p_nofb.name])
		self.assertEqual(len(spill_res["skipped"]), 1)  # p_proc already Synced -> skipped safely!
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_nofb.name, "status"), constants.OUTBOX_STATUS_PENDING)

		# Part D: Stale Direct Pushing recovery, Redis lock contention & claim fencing
		p_stale = self._stage_local_punch(
			dev,
			pin="5008",
			punch_time=datetime(2026, 12, 23, 13, 20, 0),
			status=constants.PUNCH_STATUS_DIRECT_PUSHING,
		)
		frappe.db.set_value("Biometric Punch Log", p_stale.name, "last_direct_attempt_at", ref_now - timedelta(minutes=10))
		frappe.db.commit()

		# While Redis lock is held, concurrent worker skips cleanly
		with locks.site_redis_lock(direct_push.DIRECT_PUSH_LOCK_NAME, timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_busy = direct_push.push_pending_punches_direct(reference_now=ref_now, http_sender=_direct_mixed_sender)
			self.assertEqual(res_busy["status"], "Skipped")
			self.assertEqual(res_busy["reason"], "DIRECT_PUSH_LOCK_BUSY")

		# After lock release, stale row is reclaimed and pushed (test fencing via before_send_hook!)
		def _steal_direct_claim(_claim_ts, claimed_ids):
			frappe.db.set_value(
				"Biometric Punch Log",
				claimed_ids[0],
				"last_direct_attempt_at",
				ref_now + timedelta(seconds=30),
			)
			frappe.db.commit()

		res_fence = direct_push.push_pending_punches_direct(
			reference_now=ref_now,
			max_batches=1,
			before_send_hook=_steal_direct_claim,
			http_sender=lambda method, url, headers, data, **_kw: self._json_resp(
				200, {"status": "OK", "results": [{"event_id": p_stale.name, "status": "PROCESSED"}]}
			),
		)
		self.assertEqual(res_fence["reclaimed"], 1)
		self.assertEqual(res_fence["fenced_conflicts"], 1)
		self.assertEqual(res_fence["synced"], 0)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_stale.name, "status"), constants.PUNCH_STATUS_DIRECT_PUSHING)

		# Clear p_stale so Part E only sees HTTP 413 test punches
		frappe.db.set_value("Biometric Punch Log", p_stale.name, "status", constants.PUNCH_STATUS_SYNCED)
		frappe.db.commit()

		# Part E: Mode A HTTP 413 (N>1 splits without burning direct_retry_count; N==1 halts without infinite Outbox loop)
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_DIRECT, fallback=1, batch_size=4, max_retry_attempts=3)
		p_d1 = self._stage_local_punch(dev, pin="5101", punch_time=datetime(2026, 12, 23, 14, 0, 0))
		p_d2 = self._stage_local_punch(dev, pin="5102", punch_time=datetime(2026, 12, 23, 14, 1, 0))
		p_d3 = self._stage_local_punch(dev, pin="5103", punch_time=datetime(2026, 12, 23, 14, 2, 0))
		p_d4 = self._stage_local_punch(dev, pin="5104", punch_time=datetime(2026, 12, 23, 14, 3, 0))
		frappe.db.commit()
		outbox.clear_adaptive_batch_size_hint(self.branch_id)

		direct_sizes: list[int] = []

		def _direct_413_over_2(method, url, headers, data, **_kw):
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			n = len(payload["events"])
			direct_sizes.append(n)
			if n > 2:
				return self._json_resp(413, {"error_code": "PAYLOAD_TOO_LARGE", "message": "Too large"})
			return self._json_resp(
				200,
				{"status": "OK", "results": [{"event_id": ev["event_id"], "status": "PROCESSED"} for ev in payload["events"]]},
			)

		res_d413 = direct_push.push_pending_punches_direct(
			batch_size=4,
			max_batches=5,
			reference_now=ref_now,
			http_sender=_direct_413_over_2,
		)
		self.assertEqual(direct_sizes, [4, 2, 2])
		self.assertEqual(res_d413["split_events"], 4)
		self.assertEqual(res_d413["synced"], 4)
		self.assertEqual(frappe.get_single("Attendance Sync Config").batch_size, 4)
		for p in (p_d1, p_d2, p_d3, p_d4):
			self.assertEqual(frappe.db.get_value("Biometric Punch Log", p.name, "status"), constants.PUNCH_STATUS_SYNCED)
			self.assertEqual(frappe.db.get_value("Biometric Punch Log", p.name, "direct_retry_count"), 0)

		# N == 1 Direct Push 413 -> terminal Direct Push Failed (SINGLE_ITEM_TOO_LARGE), NOT spilled to Outbox!
		outbox.clear_adaptive_batch_size_hint(self.branch_id)
		p_dhuge = self._stage_local_punch(dev, pin="5199", punch_time=datetime(2026, 12, 23, 14, 10, 0))
		frappe.db.commit()
		res_d1 = direct_push.push_pending_punches_direct(
			batch_size=1,
			max_batches=2,
			reference_now=ref_now,
			http_sender=lambda **_kw: self._json_resp(413, {"error_code": "PAYLOAD_TOO_LARGE", "message": "Single item too big"}),
		)
		self.assertEqual(res_d1["permanent_failed"], 1)
		self.assertFalse(frappe.db.exists("Attendance Sync Outbox", p_dhuge.name))
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_dhuge.name, "status"), constants.PUNCH_STATUS_DIRECT_FAILED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_dhuge.name, "last_outcome_code"), "SINGLE_ITEM_TOO_LARGE")

		# Zero local Employee Checkins throughout Mode A!
		self.assertEqual(frappe.db.count("Employee Checkin", {"device_id": dev.serial_number}), 0)

	# ------------------------------------------------------------------
	# 6. Live Delivery-Mode Switching (Mode B -> Mode A and Mode A -> Mode B)
	# ------------------------------------------------------------------
	def test_live_delivery_mode_switching_preserves_every_punch_zero_loss(self):
		dev = self._create_device("SW01")
		ref_now = datetime(2026, 12, 23, 18, 0, 0)

		# Step 1: In Mode B, enqueue p1 into Outbox (leave undrained)
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_OUTBOX, fallback=1)
		p1 = self._stage_local_punch(dev, pin="6001", punch_time=datetime(2026, 12, 23, 15, 0, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox(reference_now=ref_now)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p1.name, "status"), constants.OUTBOX_STATUS_PENDING)

		# Step 2: Switch live to Mode A (Direct Push) and stage new punch p2!
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_DIRECT, fallback=1)
		p2 = self._stage_local_punch(dev, pin="6002", punch_time=datetime(2026, 12, 23, 15, 5, 0))
		frappe.db.commit()

		endpoints_hit: list[tuple[str, list[str]]] = []

		def _dual_cloud_sender(method, url, headers, data, **_kw):
			endpoint, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			eids = [ev["event_id"] for ev in payload["events"]]
			endpoints_hit.append((endpoint, eids))
			if endpoint == transport.ENDPOINT_PUSH_DIRECT:
				return self._json_resp(200, {"status": "OK", "results": [{"event_id": e, "status": "PROCESSED"} for e in eids]})
			return self._json_resp(200, {"status": "OK", "results": [{"event_id": e, "status": "ACCEPTED", "inbox_id": e} for e in eids]})

		# run_branch_delivery_cycle in Mode A pushes p2 directly AND drains pre-switch Outbox row p1!
		cyc1 = direct_push.run_branch_delivery_cycle(reference_now=ref_now, http_sender=_dual_cloud_sender)
		self.assertEqual(cyc1["delivery_mode"], constants.DELIVERY_MODE_DIRECT)
		self.assertEqual(cyc1["direct_result"]["synced"], 1)
		self.assertEqual(cyc1["outbox_result"]["synced"], 1)
		self.assertIn((transport.ENDPOINT_PUSH_DIRECT, [p2.name]), endpoints_hit)
		self.assertIn((transport.ENDPOINT_RECEIVE_BATCH, [p1.name]), endpoints_hit)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p1.name, "status"), constants.PUNCH_STATUS_SYNCED)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p2.name, "status"), constants.PUNCH_STATUS_SYNCED)

		# Step 3: Simulate orphaned Mode A states (p3 Direct Push Failed, p4 stale Direct Pushing, p5 Pending)
		# then switch live from Mode A -> Mode B!
		p3 = self._stage_local_punch(
			dev, pin="6003", punch_time=datetime(2026, 12, 23, 15, 10, 0), status=constants.PUNCH_STATUS_DIRECT_FAILED
		)
		p4 = self._stage_local_punch(
			dev, pin="6004", punch_time=datetime(2026, 12, 23, 15, 11, 0), status=constants.PUNCH_STATUS_DIRECT_PUSHING
		)
		frappe.db.set_value("Biometric Punch Log", p4.name, "last_direct_attempt_at", ref_now - timedelta(minutes=15))
		p5 = self._stage_local_punch(dev, pin="6005", punch_time=datetime(2026, 12, 23, 15, 12, 0))
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_OUTBOX, fallback=1)
		frappe.db.commit()

		cyc2 = direct_push.run_branch_delivery_cycle(reference_now=ref_now, http_sender=_dual_cloud_sender)
		self.assertEqual(cyc2["delivery_mode"], constants.DELIVERY_MODE_OUTBOX)
		self.assertEqual(cyc2["reclaimed_stale_direct"], 1)
		self.assertEqual(cyc2["outbox_result"]["enqueued"], 3)
		self.assertEqual(cyc2["outbox_result"]["synced"], 3)

		for uid in (p3.name, p4.name, p5.name):
			self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", uid, "status"), constants.OUTBOX_STATUS_SYNCED)
			self.assertEqual(frappe.db.get_value("Biometric Punch Log", uid, "status"), constants.PUNCH_STATUS_SYNCED)
		self.assertEqual(
			frappe.db.get_value("Attendance Sync Outbox", p3.name, "delivery_origin"),
			outbox.DELIVERY_ORIGIN_DIRECT_FALLBACK,
		)

	# ------------------------------------------------------------------
	# 7. Role Boundaries, RBAC Recovery, Disabled Guard & Real Step 3.3 Cloud API Compatibility
	# ------------------------------------------------------------------
	def test_role_boundaries_rbac_recovery_zero_local_hr_and_real_cloud_api_compatibility(self):
		dev = self._create_device("COMP01")
		emp = self._create_employee(pin="7001", suffix="C1")
		self._create_cloud_branch_master(self.branch_id, self.api_key, self.api_secret, is_active=1)
		frappe.db.commit()

		# 1. Disabled config returns Skipped safely
		self._set_branch_config(enabled=0, server_role=constants.SERVER_ROLE_BRANCH)
		frappe.db.commit()
		self.assertEqual(outbox.sync_outbox_to_cloud()["reason"], "SYNC_DISABLED")
		self.assertEqual(direct_push.push_pending_punches_direct()["reason"], "SYNC_DISABLED")
		self.assertEqual(direct_push.run_branch_delivery_cycle()["reason"], "SYNC_DISABLED")

		# 2. Cloud (HQ) role rejected on every Local Branch delivery/recovery function
		self._set_branch_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()
		with self.assertRaises(frappe.PermissionError):
			outbox.enqueue_pending_punches_to_outbox()
		with self.assertRaises(frappe.PermissionError):
			outbox.sync_outbox_to_cloud()
		with self.assertRaises(frappe.PermissionError):
			direct_push.push_pending_punches_direct()
		with self.assertRaises(frappe.PermissionError):
			direct_push.run_branch_delivery_cycle()
		with self.assertRaises(frappe.PermissionError):
			outbox.retry_failed_outbox_entries(include_dead_letter=True)
		with self.assertRaises(frappe.PermissionError):
			direct_push.spill_failed_direct_punches_to_outbox()

		# 3. Manual Dead Letter & Direct spill RBAC: non-System-Manager rejected; System Manager succeeds safely
		self._set_branch_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH, delivery_mode=constants.DELIVERY_MODE_OUTBOX)
		p_dl = self._stage_local_punch(dev, pin="7099", punch_time=datetime(2026, 12, 23, 16, 0, 0))
		frappe.db.commit()
		outbox.enqueue_pending_punches_to_outbox()
		frappe.db.set_value("Attendance Sync Outbox", p_dl.name, "status", constants.OUTBOX_STATUS_DEAD_LETTER)
		frappe.db.commit()

		hr_user = self._create_user_with_role("HR Manager", "HR")
		frappe.set_user(hr_user)
		try:
			with self.assertRaises(frappe.PermissionError):
				outbox.retry_failed_outbox_entries(event_ids=[p_dl.name])
			with self.assertRaises(frappe.PermissionError):
				direct_push.spill_failed_direct_punches_to_outbox()
		finally:
			frappe.set_user("Administrator")

		rec = outbox.retry_failed_outbox_entries(event_ids=[p_dl.name], note="Fixed branch key")
		self.assertEqual(rec["recovered_count"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Outbox", p_dl.name, "status"), constants.OUTBOX_STATUS_PENDING)
		self.assertEqual(frappe.db.get_value("Biometric Punch Log", p_dl.name, "status"), constants.PUNCH_STATUS_QUEUED)
		# Remove p_dl so real wire capture below sees only p_wire_ob and p_wire_dp
		frappe.db.delete("Attendance Sync Outbox", {"name": p_dl.name})
		frappe.db.delete("Biometric Punch Log", {"name": p_dl.name})
		frappe.db.commit()

		# 4. Real Step 3.3 Cloud API Wire Compatibility Verification:
		# Capture exact signed HTTP requests produced by outbox.py and direct_push.py on Local Branch,
		# then dispatch those exact wire bytes through real Frappe handler -> api.py on Cloud HQ!
		captured_requests: list[dict[str, Any]] = []

		def _capture_sender(method, url, headers, data, **_kw):
			captured_requests.append({"method": method, "url": url, "headers": dict(headers), "data": bytes(data)})
			_ep, payload = self._decode_signed_request(method=method, url=url, headers=headers, data=data)
			if _ep == transport.ENDPOINT_PUSH_DIRECT:
				return self._json_resp(
					200,
					{"status": "OK", "results": [{"event_id": ev["event_id"], "status": "PROCESSED"} for ev in payload["events"]]},
				)
			return self._json_resp(
				200,
				{"status": "OK", "results": [{"event_id": ev["event_id"], "status": "ACCEPTED", "inbox_id": ev["event_id"]} for ev in payload["events"]]},
			)

		# 4a. Capture Outbox wire request (/receive_attendance_batch)
		p_wire_ob = self._stage_local_punch(dev, pin=emp.attendance_device_id, punch_time=datetime(2026, 12, 23, 8, 30, 0))
		frappe.db.commit()
		res_ob = outbox.sync_outbox_to_cloud(http_sender=_capture_sender)
		self.assertEqual(res_ob["synced"], 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 0)

		# 4b. Capture Direct Push wire request (/push_direct_attendance)
		self._set_branch_config(delivery_mode=constants.DELIVERY_MODE_DIRECT, fallback=1)
		p_wire_dp = self._stage_local_punch(dev, pin=emp.attendance_device_id, punch_time=datetime(2026, 12, 23, 17, 30, 0))
		frappe.db.commit()
		res_dp = direct_push.push_pending_punches_direct(http_sender=_capture_sender)
		self.assertEqual(res_dp["synced"], 1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 0)
		self.assertEqual(len(captured_requests), 2)

		# Clear Local Branch staging rows to simulate dispatching into an independent Cloud HQ database
		frappe.db.delete("Attendance Sync Outbox", {"name": p_wire_ob.name})
		frappe.db.delete("Biometric Punch Log", {"name": p_wire_ob.name})
		frappe.db.delete("Biometric Punch Log", {"name": p_wire_dp.name})
		self._set_branch_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		frappe.db.commit()

		def _dispatch_to_real_cloud_api(cap: dict[str, Any]) -> SimpleNamespace:
			parsed = urlparse(cap["url"])
			cmd = parsed.path.split("/api/method/", 1)[1]
			builder = EnvironBuilder(
				path=parsed.path,
				base_url=f"{parsed.scheme}://{parsed.netloc}",
				method=cap["method"],
				headers=cap["headers"],
				data=cap["data"],
			)
			environ = builder.get_environ()
			environ["REMOTE_ADDR"] = "203.0.113.50"
			req = Request(environ)
			prev_req = getattr(frappe.local, "request", None)
			prev_resp = getattr(frappe.local, "response", None)
			prev_fd = getattr(frappe.local, "form_dict", None)
			prev_user = frappe.session.user
			try:
				frappe.set_user("Guest")
				frappe.local.request = req
				frappe.local.response = frappe._dict()
				frappe.app.make_form_dict(req)
				frappe.local.form_dict["cmd"] = cmd
				frappe.handler.handle()
				w_resp = frappe.utils.response.as_json()
				return SimpleNamespace(status_code=w_resp.status_code, text=w_resp.get_data(as_text=True))
			finally:
				frappe.set_user(prev_user)
				frappe.local.request = prev_req
				frappe.local.response = prev_resp if prev_resp is not None else frappe._dict()
				frappe.local.form_dict = prev_fd if prev_fd is not None else frappe._dict()

		with patch.object(frappe, "enqueue"):
			cloud_ob_resp = _dispatch_to_real_cloud_api(captured_requests[0])
			cloud_dp_resp = _dispatch_to_real_cloud_api(captured_requests[1])

		self.assertEqual(cloud_ob_resp.status_code, 200, cloud_ob_resp.text)
		self.assertEqual(json.loads(cloud_ob_resp.text)["message"]["accepted"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", p_wire_ob.name, "status"), constants.INBOX_STATUS_RECEIVED)

		self.assertEqual(cloud_dp_resp.status_code, 200, cloud_dp_resp.text)
		dp_body = json.loads(cloud_dp_resp.text)["message"]
		self.assertEqual(dp_body["processed"], 1)
		self.assertEqual(frappe.db.get_value("Attendance Sync Inbox", p_wire_dp.name, "status"), constants.INBOX_STATUS_PROCESSED)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)
