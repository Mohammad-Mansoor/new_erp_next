# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 3.3 automated tests for Authenticated Cloud HQ HTTP API (api.py).

Verification scope:
- Runs strictly on ``development.localhost`` (never touches ``branch01.local``).
- Exercises real end-to-end integration across:
  Step 3.1 ``transport.py`` (canonical signing, gzip/identity, response envelope parsing)
  -> Frappe v15 request/handler/response stack (Werkzeug ``Request``, ``make_form_dict``,
     ``frappe.handler.handle()``, ``frappe.utils.response.as_json()``)
  -> Step 3.3 ``api.py`` (``ping``, ``receive_attendance_batch``,
     ``push_direct_attendance``, ``sync_device_watermark``)
  -> Phase 1 ``auth.py`` + ``processor.py`` & Step 3.2 ``inbox.py`` + ``watermark.py``.
- Cleans up all created database records, Redis keys, and config state.
"""

from __future__ import annotations

import gzip
import inspect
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
from frappe.tests.utils import FrappeTestCase
from werkzeug.datastructures import Headers
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from jahan_kodak.biometric import api, auth, constants, inbox, transport, watermark


class TestBiometricPhase3API(FrappeTestCase):
	"""Comprehensive Step 3.3 tests for authenticated Cloud HQ HTTP API endpoints."""

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_redis_keys: list[str] = []
		self._orig_site_conf_keys = {
			api.SITE_CONFIG_TRUSTED_PROXIES: (
				api.SITE_CONFIG_TRUSTED_PROXIES in frappe.conf,
				frappe.conf.get(api.SITE_CONFIG_TRUSTED_PROXIES),
			),
			transport.SITE_CONFIG_ENFORCE_HTTPS: (
				transport.SITE_CONFIG_ENFORCE_HTTPS in frappe.conf,
				frappe.conf.get(transport.SITE_CONFIG_ENFORCE_HTTPS),
			),
			transport.SITE_CONFIG_ALLOW_INSECURE_HTTP: (
				transport.SITE_CONFIG_ALLOW_INSECURE_HTTP in frappe.conf,
				frappe.conf.get(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP),
			),
		}
		frappe.conf.pop(api.SITE_CONFIG_TRUSTED_PROXIES, None)
		frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)
		frappe.conf.pop(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP, None)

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
			"hmac_replay_window_seconds": cfg.hmac_replay_window_seconds,
			"pull_safety_overlap_minutes": cfg.pull_safety_overlap_minutes,
		}
		self._orig_geo = frappe.db.get_single_value("HR Settings", "allow_geolocation_tracking")
		frappe.db.set_single_value("HR Settings", "allow_geolocation_tracking", 0)

		self.company = (
			frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
			or frappe.db.get_value("Company", {}, "name")
		)
		if not self.company:
			raise RuntimeError("No Company found on development.localhost test site.")

		self.branch_id = f"API_BR_{self._run_tag}"
		self.other_branch_id = f"API_OTH_{self._run_tag}"
		self.inactive_branch_id = f"API_OFF_{self._run_tag}"

		self.api_key = f"api_key_{self._run_tag}_SecretKeyToken"
		self.api_secret = f"api_sec_{self._run_tag}_UltraSecretHmac!"
		self.other_key = f"oth_key_{self._run_tag}"
		self.other_secret = f"oth_sec_{self._run_tag}"
		self.inactive_key = f"off_key_{self._run_tag}"
		self.inactive_secret = f"off_sec_{self._run_tag}"

		self.branch_name = self._create_branch(self.branch_id)
		self.other_branch_name = self._create_branch(self.other_branch_id)

		self._create_cloud_branch_master(self.branch_id, self.api_key, self.api_secret, is_active=1)
		self._create_cloud_branch_master(self.other_branch_id, self.other_key, self.other_secret, is_active=1)
		self._create_cloud_branch_master(self.inactive_branch_id, self.inactive_key, self.inactive_secret, is_active=0)

		self._set_cloud_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, replay_window=300)
		frappe.db.commit()

	def tearDown(self) -> None:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		for conf_key, (existed, orig_val) in self._orig_site_conf_keys.items():
			if existed:
				frappe.conf[conf_key] = orig_val
			else:
				frappe.conf.pop(conf_key, None)

		sn_pattern = f"SN-API-{self._run_tag}%"
		for dt, field in (
			("Attendance Sync Inbox", "device_serial_number"),
			("Attendance Sync Outbox", "device_serial_number"),
			("Biometric Punch Log", "device_serial_number"),
			("Employee Checkin", "device_id"),
		):
			frappe.db.sql(f"DELETE FROM `tab{dt}` WHERE `{field}` LIKE %s", (sn_pattern,))

		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `branch_id` IN (%s, %s, %s) OR `message` LIKE %s",
			(self.branch_id, self.other_branch_id, self.inactive_branch_id, f"%{self._run_tag}%"),
		)
		frappe.db.sql(
			"DELETE FROM `tabAttendance Sync Run Log` WHERE `run_type` = %s AND `branch_id` = ''",
			(inbox.RUN_TYPE_CLOUD_INBOX_PROCESS,),
		)
		frappe.db.sql(
			"DELETE FROM `tabError Log` WHERE `method` LIKE 'Biometric Cloud API Error%' OR `method` LIKE 'Biometric Cloud Inbox%'"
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

	def _set_cloud_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_CLOUD,
		replay_window: int = 300,
		max_retry_attempts: int = 3,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.hmac_replay_window_seconds = replay_window
		cfg.max_retry_attempts = max_retry_attempts
		cfg.default_debounce_minutes = 5
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str = "01", **overrides):
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-API-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"SN-API-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.60.201",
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

	def _create_employee(self, *, pin: str, status: str = "Active", suffix: str = "A"):
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"ApiEmp{suffix}_{self._run_tag}",
				"employee_number": f"APIE-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1993-04-12",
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
				"name": f"_JK_API_SHIFT_{self._run_tag}_{suffix}",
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
		)
		return {
			"event_id": uid,
			"punch_uid": uid,
			**canonical,
			"payload_hash": inbox.compute_event_payload_hash(canonical),
		}

	def _make_transport_cfg(
		self,
		*,
		cloud_url: str = "https://erp.jahankodak.com",
		branch_id: str | None = None,
		api_key: str | None = None,
		api_secret: str | None = None,
		use_gzip: bool = True,
		allow_insecure_http: bool = True,
	) -> transport.TransportConfig:
		return transport.TransportConfig(
			cloud_url=cloud_url,
			branch_id=branch_id or self.branch_id,
			api_key=api_key or self.api_key,
			api_secret=api_secret or self.api_secret,
			use_gzip=use_gzip,
			http_timeout_seconds=15,
			connect_timeout_seconds=10,
			verify_tls=True,
			allow_insecure_http=allow_insecure_http,
		)

	def _dispatch_frappe_http(
		self,
		*,
		method: str,
		url: str,
		headers: dict[str, str] | list[tuple[str, str]],
		data: bytes,
		run_make_form_dict: bool = True,
		as_guest: bool = True,
		remote_addr: str | None = "203.0.113.50",
		environ_overrides: dict[str, Any] | None = None,
		drop_environ_keys: tuple[str, ...] = (),
		apply_proxy_fix: bool = False,
		**_ignored,
	) -> SimpleNamespace:
		"""Execute a real Frappe RPC HTTP request through Werkzeug Request + handler.handle() + response.as_json()."""
		parsed = urlparse(url)
		path = parsed.path
		cmd = path.split("/api/method/", 1)[1] if "/api/method/" in path else ""
		base_url = f"{parsed.scheme}://{parsed.netloc}"

		builder = EnvironBuilder(
			path=path,
			base_url=base_url,
			method=method,
			headers=headers,
			data=data,
		)
		environ = builder.get_environ()
		if remote_addr is not None:
			environ["REMOTE_ADDR"] = remote_addr
		else:
			environ.pop("REMOTE_ADDR", None)

		if environ_overrides:
			environ.update(environ_overrides)
		for drop_key in drop_environ_keys:
			environ.pop(drop_key, None)

		if apply_proxy_fix:
			# Apply the exact ProxyFix configuration used by frappe.app.serve(--proxy).
			captured_env: dict[str, Any] = {}

			def _capture_app(env, start_response):
				captured_env.update(env)
				start_response("200 OK", [])
				return [b""]

			wrapped = ProxyFix(_capture_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)
			list(wrapped(environ, lambda status, hdrs: None))
			environ = captured_env

		req = Request(environ)

		prev_request = getattr(frappe.local, "request", None)
		prev_response = getattr(frappe.local, "response", None)
		prev_form_dict = getattr(frappe.local, "form_dict", None)
		prev_user = frappe.session.user

		try:
			if as_guest:
				frappe.set_user("Guest")

			frappe.local.request = req
			frappe.local.response = frappe._dict()
			if run_make_form_dict:
				frappe.app.make_form_dict(req)
			else:
				frappe.local.form_dict = frappe._dict()
			frappe.local.form_dict["cmd"] = cmd

			frappe.handler.handle()
			werkzeug_resp = frappe.utils.response.as_json()
			return SimpleNamespace(
				status_code=werkzeug_resp.status_code,
				headers=dict(werkzeug_resp.headers),
				text=werkzeug_resp.get_data(as_text=True),
			)
		finally:
			frappe.set_user(prev_user)
			frappe.local.request = prev_request
			frappe.local.response = prev_response if prev_response is not None else frappe._dict()
			frappe.local.form_dict = prev_form_dict if prev_form_dict is not None else frappe._dict()

	def _sign_raw_bytes(
		self,
		*,
		endpoint: str,
		raw_body: bytes,
		content_encoding: str,
		content_type: str,
		branch_id: str | None = None,
		api_key: str | None = None,
		api_secret: str | None = None,
		timestamp: int | None = None,
		nonce: str | None = None,
		extra_headers: dict[str, str] | None = None,
	) -> dict[str, str]:
		bid = branch_id or self.branch_id
		key = api_key or self.api_key
		sec = api_secret or self.api_secret
		ts_str = str(int(time.time()) if timestamp is None else int(timestamp))
		nonce_str = nonce or secrets.token_hex(16)
		sig = auth.compute_hmac_signature(
			api_secret=sec,
			method="POST",
			endpoint=endpoint,
			branch_id=bid,
			api_key=key,
			timestamp=ts_str,
			nonce=nonce_str,
			content_encoding=content_encoding,
			raw_body=raw_body,
		)
		hdrs = {
			"Content-Type": content_type,
			"Content-Encoding": content_encoding,
			constants.HEADER_BRANCH: bid,
			constants.HEADER_API_KEY: key,
			constants.HEADER_TIMESTAMP: ts_str,
			constants.HEADER_NONCE: nonce_str,
			constants.HEADER_SIGNATURE: sig,
		}
		if extra_headers:
			hdrs.update(extra_headers)
		return hdrs

	# ------------------------------------------------------------------
	# 1. Authentication, Replay, Branch Status, Cross-Endpoint & D3 HTTPS Guard
	# ------------------------------------------------------------------
	def test_authentication_hmac_replay_window_branch_status_and_d3_https_guard(self):
		# 1. Valid HTTPS request succeeds
		cfg = self._make_transport_cfg(cloud_url="https://erp.jahankodak.com", use_gzip=True)
		ok_resp = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id, "branch_time_utc_ts": int(time.time())},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(ok_resp.ok, ok_resp.error_message)
		self.assertEqual(ok_resp.http_status, 200)

		# 2. Invalid signature (wrong secret) -> 401 INVALID_SIGNATURE
		bad_sig_cfg = self._make_transport_cfg(api_secret="wrong_secret_value_12345")
		r_sig = transport.post_signed_json(
			bad_sig_cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertFalse(r_sig.ok)
		self.assertEqual(r_sig.http_status, 401)
		self.assertEqual(r_sig.error_code, "INVALID_SIGNATURE")
		self.assertEqual(r_sig.failure_class, transport.FAILURE_AUTH_HOLD)

		# 3. Unknown branch -> 401 UNAUTHORIZED_BRANCH
		unk_cfg = self._make_transport_cfg(branch_id=f"UNKNOWN_{self._run_tag}")
		r_unk = transport.post_signed_json(
			unk_cfg,
			transport.ENDPOINT_PING,
			{"branch_id": f"UNKNOWN_{self._run_tag}"},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_unk.http_status, 401)
		self.assertEqual(r_unk.error_code, "UNAUTHORIZED_BRANCH")

		# 4. Inactive branch -> 403 BRANCH_DISABLED
		off_cfg = self._make_transport_cfg(
			branch_id=self.inactive_branch_id,
			api_key=self.inactive_key,
			api_secret=self.inactive_secret,
		)
		r_off = transport.post_signed_json(
			off_cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.inactive_branch_id},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_off.http_status, 403)
		self.assertEqual(r_off.error_code, "BRANCH_DISABLED")

		# 5. Timestamp outside replay window -> 401 TIMESTAMP_OUT_OF_RANGE (classified as CLOCK_OR_REPLAY)
		r_old = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			clock_fn=lambda: time.time() - 900,
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_old.http_status, 401)
		self.assertEqual(r_old.error_code, "TIMESTAMP_OUT_OF_RANGE")
		self.assertEqual(r_old.failure_class, transport.FAILURE_CLOCK_OR_REPLAY)

		# 6. Replayed nonce -> 401 REPLAY_DETECTED
		fixed_nonce = secrets.token_hex(16)
		r_n1 = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			nonce_fn=lambda: fixed_nonce,
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r_n1.ok)
		r_n2 = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			nonce_fn=lambda: fixed_nonce,
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_n2.http_status, 401)
		self.assertEqual(r_n2.error_code, "REPLAY_DETECTED")
		self.assertEqual(r_n2.failure_class, transport.FAILURE_CLOCK_OR_REPLAY)

		# 7. Cross-endpoint signature replay (signed for ping, sent to receive_attendance_batch) -> 401 INVALID_SIGNATURE
		raw_payload = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id, "events": []}))
		hdrs_for_ping = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_PING,
			raw_body=raw_payload,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_cross = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_for_ping,
			data=raw_payload,
		)
		self.assertEqual(r_cross.status_code, 401)
		self.assertEqual(json.loads(r_cross.text)["message"]["error_code"], "INVALID_SIGNATURE")

		# 8. Payload branch_id mismatch -> 403 BRANCH_MISMATCH
		r_bm = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.other_branch_id},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_bm.http_status, 403)
		self.assertEqual(r_bm.error_code, "BRANCH_MISMATCH")

		# 9. Transport policy: plain HTTP accepted by default (e.g., http://92.112.180.114),
		# while opt-in enforce_attendance_sync_https=1 enforces strict HTTPS + anti-spoofing + loopback exemption
		raw_ping = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id}))
		default_http_hdrs = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_PING,
			raw_body=raw_ping,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		resp_default_http = self._dispatch_frappe_http(
			method="POST",
			url=f"http://92.112.180.114{transport.ENDPOINT_PING}",
			headers=default_http_hdrs,
			data=raw_ping,
			remote_addr="203.0.113.50",
		)
		self.assertEqual(resp_default_http.status_code, 200, resp_default_http.text)

		frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
		try:
			for url, peer_ip, extra_hdrs, exp_code in (
				(f"http://erp.jahankodak.com{transport.ENDPOINT_PING}", "203.0.113.50", {}, 403),
				(f"http://192.168.10.20:8000{transport.ENDPOINT_PING}", "192.168.10.99", {}, 403),
				(f"http://erp.jahankodak.com{transport.ENDPOINT_PING}", "203.0.113.50", {"X-Forwarded-Proto": "https"}, 403),
				(f"http://127.0.0.1:8000{transport.ENDPOINT_PING}", "203.0.113.50", {}, 403),
				(f"http://localhost:8000{transport.ENDPOINT_PING}", "203.0.113.50", {}, 403),
				(f"http://127.0.0.1:8000{transport.ENDPOINT_PING}", "127.0.0.1", {}, 200),
				(f"http://[::1]:8000{transport.ENDPOINT_PING}", "::1", {}, 200),
				(f"http://localhost:8000{transport.ENDPOINT_PING}", "127.0.0.1", {}, 200),
			):
				hdrs = self._sign_raw_bytes(
					endpoint=transport.ENDPOINT_PING,
					raw_body=raw_ping,
					content_encoding="gzip",
					content_type="application/octet-stream",
					extra_headers=extra_hdrs,
				)
				resp_d3 = self._dispatch_frappe_http(
					method="POST",
					url=url,
					headers=hdrs,
					data=raw_ping,
					remote_addr=peer_ip,
				)
				self.assertEqual(
					resp_d3.status_code,
					exp_code,
					f"D3 mismatch for {url} peer={peer_ip} hdrs={extra_hdrs}: {resp_d3.text}",
				)
				if exp_code == 403:
					self.assertEqual(json.loads(resp_d3.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")
		finally:
			frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)

		# 10. Cloud config disabled / Local Branch role rejected with 403
		self._set_cloud_config(enabled=0, server_role=constants.SERVER_ROLE_CLOUD)
		r_dis = transport.post_signed_json(
			cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id}, http_sender=self._dispatch_frappe_http
		)
		self.assertEqual(r_dis.http_status, 403)
		self.assertEqual(r_dis.error_code, "ATTENDANCE_SYNC_DISABLED")

		self._set_cloud_config(enabled=1, server_role=constants.SERVER_ROLE_BRANCH)
		r_role = transport.post_signed_json(
			cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id}, http_sender=self._dispatch_frappe_http
		)
		self.assertEqual(r_role.http_status, 403)
		self.assertEqual(r_role.error_code, "NOT_CLOUD_SERVER")

	# ------------------------------------------------------------------
	# 2. Ping Endpoint End-to-End With Step 3.1 transport.ping_cloud()
	# ------------------------------------------------------------------
	def test_ping_endpoint_and_step_3_1_transport_ping_cloud_integration(self):
		cfg = self._make_transport_cfg(cloud_url="https://erp.jahankodak.com", use_gzip=True)
		now_ts = int(time.time())

		ping_res = transport.ping_cloud(
			cfg,
			delivery_mode=constants.DELIVERY_MODE_OUTBOX,
			clock_fn=lambda: float(now_ts - 3),
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(ping_res["ok"], ping_res.get("error_message"))
		self.assertEqual(ping_res["http_status"], 200)
		self.assertEqual(ping_res["branch_id"], self.branch_id)
		self.assertEqual(ping_res["cloud_server_role"], constants.SERVER_ROLE_CLOUD)
		self.assertIsNotNone(ping_res["cloud_site_time"])
		self.assertIsInstance(ping_res["clock_skew_seconds"], int)
		self.assertGreaterEqual(ping_res["clock_skew_seconds"], 2)
		self.assertLessEqual(ping_res["clock_skew_seconds"], 6)
		self.assertEqual(ping_res["max_batch_events"], constants.MAX_BATCH_EVENTS)

		# Invalid branch_time_utc_ts type rejected with 400 INVALID_PAYLOAD
		r_bad_ts = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id, "branch_time_utc_ts": True},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_bad_ts.http_status, 400)
		self.assertEqual(r_bad_ts.error_code, "INVALID_PAYLOAD")

	# ------------------------------------------------------------------
	# 3. Mode B receive_attendance_batch (gzip & identity, D1, duplicates, conflicts, enqueue)
	# ------------------------------------------------------------------
	def test_receive_attendance_batch_gzip_identity_duplicates_conflicts_and_enqueue(self):
		dev = self._create_device("BATCH01")
		other_dev = self._create_device("OTH01", branch=self.other_branch_name, branch_id=self.other_branch_id)
		unreg_sn = f"SN-API-{self._run_tag}-UNREG"
		frappe.db.commit()

		t1 = datetime(2026, 12, 23, 8, 10, 0)
		t2 = datetime(2026, 12, 23, 8, 20, 0)

		ev_valid = self._make_event(device_serial=dev.serial_number, pin="101", punch_time=t1)
		ev_unreg = self._make_event(device_serial=unreg_sn, pin="102", punch_time=t2)
		ev_other = self._make_event(device_serial=other_dev.serial_number, pin="103", punch_time=t1)
		ev_invalid = {"event_id": "BIO-bad", "branch_id": self.branch_id}

		# 1. Gzip batch submission with mixed valid, D1 unregistered, cross-branch, and malformed items
		cfg_gz = self._make_transport_cfg(use_gzip=True)
		with patch.object(frappe, "enqueue") as mock_enq:
			resp1 = transport.post_signed_json(
				cfg_gz,
				transport.ENDPOINT_RECEIVE_BATCH,
				{
					"branch_id": self.branch_id,
					"batch_id": f"B1-{self._run_tag}",
					"delivery_origin": "Async Outbox",
					"events": [ev_valid, ev_unreg, ev_other, ev_invalid],
				},
				http_sender=self._dispatch_frappe_http,
			)
		self.assertTrue(resp1.ok, resp1.error_message)
		self.assertEqual(resp1.http_status, 200)
		body1 = resp1.data
		self.assertEqual(body1["status"], "PARTIAL")
		self.assertEqual(body1["accepted"], 2)
		self.assertEqual(body1["rejected"], 2)
		self.assertEqual(body1["results"][0]["status"], "ACCEPTED")
		self.assertEqual(body1["results"][1]["status"], "ACCEPTED")
		self.assertFalse(body1["results"][1]["device_registered"])
		self.assertIn("DEVICE_NOT_REGISTERED_ON_CLOUD", body1["results"][1]["warning"] or "")
		self.assertEqual(body1["results"][2]["error_code"], "DEVICE_BRANCH_MISMATCH")
		self.assertEqual(body1["results"][3]["error_code"], "INVALID_PUNCH_PAYLOAD")

		# Enqueue triggered once for newly accepted rows
		mock_enq.assert_called_once()
		self.assertEqual(mock_enq.call_args.args[0], "jahan_kodak.biometric.inbox.process_inbox_batch")
		self.assertTrue(mock_enq.call_args.kwargs.get("deduplicate"))

		# Verify D1 unregistered punch durably stored with device=None
		unreg_doc = frappe.get_doc("Attendance Sync Inbox", ev_unreg["event_id"])
		self.assertIsNone(unreg_doc.device)
		self.assertEqual(unreg_doc.device_serial_number, unreg_sn)

		# 2. Identity (non-gzip) re-submission with duplicate + conflicting payload -> ZERO enqueue (accepted == 0)
		ev_conflict = self._make_event(
			device_serial=dev.serial_number, pin="101", punch_time=t1, punch_state_code=1
		)
		cfg_plain = self._make_transport_cfg(use_gzip=False)
		with patch.object(frappe, "enqueue") as mock_enq2:
			resp2 = transport.post_signed_json(
				cfg_plain,
				transport.ENDPOINT_RECEIVE_BATCH,
				{
					"branch_id": self.branch_id,
					"batch_id": f"B2-{self._run_tag}",
					"events": [ev_valid, ev_conflict],
				},
				http_sender=self._dispatch_frappe_http,
			)
		self.assertTrue(resp2.ok, resp2.error_message)
		self.assertEqual(resp2.data["status"], "PARTIAL")
		self.assertEqual(resp2.data["accepted"], 0)
		self.assertEqual(resp2.data["duplicates"], 1)
		self.assertEqual(resp2.data["rejected"], 1)
		self.assertEqual(resp2.data["results"][0]["status"], "DUPLICATE_INBOX")
		self.assertEqual(resp2.data["results"][1]["error_code"], "PAYLOAD_CONFLICT")
		mock_enq2.assert_not_called()

		# 3. Complete underlying durable capture failure -> HTTP 503 FAILED (NO false HTTP 200 success!)
		with patch.object(
			api,
			"ingest_inbox_batch",
			return_value={
				"status": "OK",
				"batch_id": "B3",
				"branch_id": self.branch_id,
				"accepted": 0,
				"duplicates": 0,
				"rejected": 0,
				"retryable_errors": 1,
				"results": [{"event_id": ev_valid["event_id"], "status": "RETRYABLE_ERROR", "error_code": "INBOX_INSERT_ERROR"}],
			},
		):
			resp_fail = transport.post_signed_json(
				cfg_gz,
				transport.ENDPOINT_RECEIVE_BATCH,
				{"branch_id": self.branch_id, "events": [ev_valid]},
				http_sender=self._dispatch_frappe_http,
			)
		self.assertFalse(resp_fail.ok)
		self.assertEqual(resp_fail.http_status, 503)
		self.assertEqual(resp_fail.failure_class, transport.FAILURE_SERVER_ERROR)
		self.assertTrue(resp_fail.retryable)

	# ------------------------------------------------------------------
	# 4. Oversized Payloads, Unsupported Content-Type/Encoding & Malformed Gzip/JSON
	# ------------------------------------------------------------------
	def test_oversized_media_types_encodings_and_malformed_gzip_json(self):
		cfg = self._make_transport_cfg(use_gzip=True)

		# 1. Empty batch & >250 events batch rejected with 400
		r_empty = transport.post_signed_json(
			cfg, transport.ENDPOINT_RECEIVE_BATCH, {"branch_id": self.branch_id, "events": []}, http_sender=self._dispatch_frappe_http
		)
		self.assertEqual(r_empty.http_status, 400)
		self.assertEqual(r_empty.error_code, "INVALID_BATCH_EVENTS")

		r_too_many = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_RECEIVE_BATCH,
			{"branch_id": self.branch_id, "events": [{"x": i} for i in range(constants.MAX_BATCH_EVENTS + 1)]},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_too_many.http_status, 400)
		self.assertEqual(r_too_many.error_code, "BATCH_TOO_LARGE")

		# 2. Unsupported Content-Type -> 415 UNSUPPORTED_MEDIA_TYPE
		raw_json = constants.canonical_json_bytes({"branch_id": self.branch_id})
		for bad_ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
			hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_json,
				content_encoding="identity",
				content_type=bad_ct,
			)
			r_ct = self._dispatch_frappe_http(
				method="POST",
				url=f"https://erp.jahankodak.com{transport.ENDPOINT_PING}",
				headers=hdrs,
				data=raw_json,
			)
			self.assertEqual(r_ct.status_code, 415, f"Expected 415 for {bad_ct}")
			self.assertEqual(json.loads(r_ct.text)["message"]["error_code"], "UNSUPPORTED_MEDIA_TYPE")

		# 3. Unsupported Content-Encoding -> 400 UNSUPPORTED_CONTENT_ENCODING
		for bad_enc in ("br", "deflate"):
			hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_json,
				content_encoding=bad_enc,
				content_type="application/octet-stream",
			)
			r_enc = self._dispatch_frappe_http(
				method="POST",
				url=f"https://erp.jahankodak.com{transport.ENDPOINT_PING}",
				headers=hdrs,
				data=raw_json,
			)
			self.assertEqual(r_enc.status_code, 400)
			self.assertEqual(json.loads(r_enc.text)["message"]["error_code"], "UNSUPPORTED_CONTENT_ENCODING")

		# 4. Malformed gzip (validly signed!) -> 400 INVALID_GZIP
		bad_gz = b"definitely-not-valid-gzip-bytes"
		hdrs_gz = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=bad_gz,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_gz = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_gz,
			data=bad_gz,
		)
		self.assertEqual(r_gz.status_code, 400)
		self.assertEqual(json.loads(r_gz.text)["message"]["error_code"], "INVALID_GZIP")

		# 5. Malformed JSON (validly signed gzipped AND identity) -> 400 INVALID_JSON; JSON list -> 400 INVALID_PAYLOAD
		bad_json_gz = gzip.compress(b"{broken-json")
		hdrs_jgz = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=bad_json_gz,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_jgz = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_jgz,
			data=bad_json_gz,
		)
		self.assertEqual(r_jgz.status_code, 400)
		self.assertEqual(json.loads(r_jgz.text)["message"]["error_code"], "INVALID_JSON")

		# Identity malformed JSON bypassing make_form_dict verifies api/auth direct rejection
		bad_json_plain = b"{broken-json"
		hdrs_jp = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=bad_json_plain,
			content_encoding="identity",
			content_type="application/json",
		)
		r_jp = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_jp,
			data=bad_json_plain,
			run_make_form_dict=False,
		)
		self.assertEqual(r_jp.status_code, 400)
		self.assertEqual(json.loads(r_jp.text)["message"]["error_code"], "INVALID_JSON")

		# Validly signed JSON array (not object) -> 400 INVALID_PAYLOAD
		list_gz = gzip.compress(b"[1, 2, 3]")
		hdrs_list = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=list_gz,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_list = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_list,
			data=list_gz,
		)
		self.assertEqual(r_list.status_code, 400)
		self.assertEqual(json.loads(r_list.text)["message"]["error_code"], "INVALID_PAYLOAD")

		# 6. Oversized compressed body (>4 MiB) -> 413 PAYLOAD_TOO_LARGE
		big_raw = b"x" * (constants.MAX_COMPRESSED_BODY_BYTES + 10)
		hdrs_big = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=big_raw,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_big = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_big,
			data=big_raw,
		)
		self.assertEqual(r_big.status_code, 413)
		self.assertEqual(json.loads(r_big.text)["message"]["error_code"], "PAYLOAD_TOO_LARGE")

		# 7. Gzip zip-bomb (<50 KiB compressed -> >16 MiB decompressed, validly signed!) -> 413 DECOMPRESSED_PAYLOAD_TOO_LARGE
		bomb_uncompressed = b'{"branch_id":"' + self.branch_id.encode() + b'","pad":"' + (b"A" * (constants.MAX_DECOMPRESSED_BODY_BYTES + 4096)) + b'"}'
		bomb_gz = gzip.compress(bomb_uncompressed, compresslevel=6)
		self.assertLess(len(bomb_gz), 100 * 1024)
		hdrs_bomb = self._sign_raw_bytes(
			endpoint=transport.ENDPOINT_RECEIVE_BATCH,
			raw_body=bomb_gz,
			content_encoding="gzip",
			content_type="application/octet-stream",
		)
		r_bomb = self._dispatch_frappe_http(
			method="POST",
			url=f"https://erp.jahankodak.com{transport.ENDPOINT_RECEIVE_BATCH}",
			headers=hdrs_bomb,
			data=bomb_gz,
		)
		self.assertEqual(r_bomb.status_code, 413)
		self.assertEqual(json.loads(r_bomb.text)["message"]["error_code"], "DECOMPRESSED_PAYLOAD_TOO_LARGE")

		# 8. HTTP GET rejected by Frappe method guard
		with self.assertRaises(frappe.PermissionError):
			self._dispatch_frappe_http(
				method="GET",
				url=f"https://erp.jahankodak.com{transport.ENDPOINT_PING}",
				headers={},
				data=b"",
			)

	# ------------------------------------------------------------------
	# 5. Mode A push_direct_attendance (Processing, Dedup, Partial, Retry & No False Success)
	# ------------------------------------------------------------------
	def test_push_direct_attendance_processing_reconciliation_failure_and_no_false_success(self):
		dev = self._create_device("DIR01")
		other_dev = self._create_device("DIROTH", branch=self.other_branch_name, branch_id=self.other_branch_id)
		emp = self._create_employee(pin="7701", suffix="DIR")
		frappe.db.commit()

		cfg = self._make_transport_cfg(use_gzip=True)
		ts1 = datetime(2026, 12, 23, 8, 30, 0)
		ts2 = datetime(2026, 12, 23, 8, 40, 0)
		ts3 = datetime(2026, 12, 23, 9, 0, 0)

		ev1 = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts1)
		ev_unmapped = self._make_event(device_serial=dev.serial_number, pin="998877", punch_time=ts2)
		ev_other = self._make_event(device_serial=other_dev.serial_number, pin=emp.attendance_device_id, punch_time=ts2)

		# 1. Successful direct processing (single clean event -> status=OK + Employee Checkin created)
		r_ok = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PUSH_DIRECT,
			{"branch_id": self.branch_id, "batch_id": f"D1-{self._run_tag}", "events": [ev1]},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r_ok.ok, r_ok.error_message)
		self.assertEqual(r_ok.http_status, 200)
		self.assertEqual(r_ok.data["status"], "OK")
		self.assertEqual(r_ok.data["processed"], 1)
		checkin_name = r_ok.data["results"][0]["employee_checkin"]
		self.assertIsNotNone(checkin_name)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# 2. Duplicate reconciliation + partial batch (ev1 duplicate + unmapped + cross-branch rejected)
		r_part = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_PUSH_DIRECT,
			{"branch_id": self.branch_id, "batch_id": f"D2-{self._run_tag}", "events": [ev1, ev_unmapped, ev_other]},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r_part.ok)
		self.assertEqual(r_part.data["status"], "PARTIAL")
		self.assertEqual(r_part.data["results"][0]["status"], "PROCESSED")
		self.assertEqual(r_part.data["results"][0]["employee_checkin"], checkin_name)
		self.assertEqual(r_part.data["results"][1]["status"], "UNMAPPED_EMPLOYEE")
		self.assertEqual(r_part.data["results"][2]["error_code"], "DEVICE_BRANCH_MISMATCH")
		# Zero duplicate Employee Checkin created!
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# 3. TX #2 processing failure -> TX #1 durable Inbox Retry + ACCEPTED_QUEUED (PARTIAL) -> later worker recovers!
		ev3 = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=ts3)
		with patch.object(inbox, "process_punch_on_cloud", side_effect=RuntimeError("Transient DB lock wait")):
			r_tx2_fail = transport.post_signed_json(
				cfg,
				transport.ENDPOINT_PUSH_DIRECT,
				{"branch_id": self.branch_id, "batch_id": f"D3-{self._run_tag}", "events": [ev3]},
				http_sender=self._dispatch_frappe_http,
			)
		self.assertTrue(r_tx2_fail.ok)
		self.assertEqual(r_tx2_fail.data["status"], "PARTIAL")
		self.assertEqual(r_tx2_fail.data["accepted_queued"], 1)
		self.assertEqual(r_tx2_fail.data["results"][0]["status"], "ACCEPTED_QUEUED")
		self.assertEqual(
			frappe.db.get_value("Attendance Sync Inbox", ev3["event_id"], "status"),
			constants.INBOX_STATUS_RETRY,
		)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 1)

		# Background Inbox worker completes the deferred punch cleanly once retry window passes
		inbox.process_inbox_batch(reference_now=datetime.now() + timedelta(minutes=10), max_batches=1)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), 2)

		# 4. Complete TX #1 capture failure -> HTTP 503 FAILED (NO false HTTP 200 success!)
		with patch.object(
			api,
			"capture_and_process_direct_batch",
			return_value={
				"status": "OK",
				"batch_id": "D4",
				"branch_id": self.branch_id,
				"processed": 0,
				"accepted_queued": 0,
				"business_exceptions": 0,
				"rejected": 0,
				"retryable_errors": 1,
				"results": [{"event_id": ev3["event_id"], "status": "RETRYABLE_ERROR", "error_code": "INBOX_CAPTURE_ERROR"}],
			},
		):
			r_503 = transport.post_signed_json(
				cfg,
				transport.ENDPOINT_PUSH_DIRECT,
				{"branch_id": self.branch_id, "events": [ev3]},
				http_sender=self._dispatch_frappe_http,
			)
		self.assertFalse(r_503.ok)
		self.assertEqual(r_503.http_status, 503)
		self.assertEqual(r_503.failure_class, transport.FAILURE_SERVER_ERROR)
		self.assertTrue(r_503.retryable)

	# ------------------------------------------------------------------
	# 6. sync_device_watermark (Ownership, Monotonicity, Invalid Timestamp & Shift Isolation)
	# ------------------------------------------------------------------
	def test_sync_device_watermark_monotonicity_ownership_and_invalid_timestamps(self):
		shift_orig = "2026-12-20 00:00:00"
		shift = self._create_shift_type("WMAPI", last_sync=shift_orig)
		dev = self._create_device("WM01")
		other_dev = self._create_device("WMOTH", branch=self.other_branch_name, branch_id=self.other_branch_id)
		frappe.db.commit()

		cfg = self._make_transport_cfg(use_gzip=True)
		wm1 = "2026-12-23 17:30:00"
		wm_older = "2026-12-22 10:00:00"

		# 1. Valid authenticated watermark update
		r1 = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_SYNC_WATERMARK,
			{
				"branch_id": self.branch_id,
				"delivery_mode": constants.DELIVERY_MODE_OUTBOX,
				"reported_at": "2026-12-23 18:00:00",
				"devices": [
					{
						"serial_number": dev.serial_number,
						"connection_status": "Online",
						"device_user_count": 30,
						"device_log_count": 1200,
						"device_log_capacity": 80000,
						"confirmed_sync_watermark": wm1,
						"unsynced_punch_count": 0,
					}
				],
			},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r1.ok, r1.error_message)
		self.assertEqual(r1.data["status"], "OK")
		self.assertEqual(r1.data["updated"], 1)
		self.assertEqual(r1.data["results"][0]["effective_cloud_watermark"], wm1)
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")),
			wm1,
		)

		# 2. Monotonicity: older watermark MUST NOT move Cloud watermark backwards
		r2 = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_SYNC_WATERMARK,
			{
				"branch_id": self.branch_id,
				"devices": [
					{
						"serial_number": dev.serial_number,
						"connection_status": "Online",
						"confirmed_sync_watermark": wm_older,
						"unsynced_punch_count": 0,
					}
				],
			},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r2.ok)
		self.assertFalse(r2.data["results"][0]["watermark_advanced"])
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Biometric Device", dev.name, "last_sync_watermark")),
			wm1,
		)

		# 3. Invalid & far-future watermark timestamps rejected upfront with 400 INVALID_WATERMARK_TIMESTAMP
		for bad_ts in ("not-a-timestamp", "2099-01-01 00:00:00"):
			r_bad = transport.post_signed_json(
				cfg,
				transport.ENDPOINT_SYNC_WATERMARK,
				{
					"branch_id": self.branch_id,
					"devices": [
						{
							"serial_number": dev.serial_number,
							"connection_status": "Online",
							"confirmed_sync_watermark": bad_ts,
							"unsynced_punch_count": 0,
						}
					],
				},
				http_sender=self._dispatch_frappe_http,
			)
			self.assertEqual(r_bad.http_status, 400)
			self.assertEqual(r_bad.error_code, "INVALID_WATERMARK_TIMESTAMP")

		# 4. Submitting ONLY another branch's device -> HTTP 403 DEVICE_BRANCH_MISMATCH
		r_oth = transport.post_signed_json(
			cfg,
			transport.ENDPOINT_SYNC_WATERMARK,
			{
				"branch_id": self.branch_id,
				"devices": [
					{
						"serial_number": other_dev.serial_number,
						"connection_status": "Online",
						"confirmed_sync_watermark": "2026-12-23 17:45:00",
						"unsynced_punch_count": 0,
					}
				],
			},
			http_sender=self._dispatch_frappe_http,
		)
		self.assertFalse(r_oth.ok)
		self.assertEqual(r_oth.http_status, 403)
		self.assertEqual(r_oth.error_code, "DEVICE_BRANCH_MISMATCH")
		self.assertIsNone(frappe.db.get_value("Biometric Device", other_dev.name, "last_sync_watermark"))

		# 5. Shift Type.last_sync_of_checkin MUST remain completely untouched!
		self.assertEqual(
			constants.format_punch_time(frappe.db.get_value("Shift Type", shift.name, "last_sync_of_checkin")),
			shift_orig,
		)

	# ------------------------------------------------------------------
	# 7. Exact Whitelisted Endpoint Surface & Zero Secret / Traceback Leakage
	# ------------------------------------------------------------------
	def test_exact_whitelisted_surface_and_zero_secret_leakage_on_errors(self):
		whitelisted = set(frappe.whitelisted)
		exposed = set()
		for attr_name in dir(api):
			obj = getattr(api, attr_name)
			if not callable(obj) or getattr(obj, "__module__", None) != api.__name__:
				continue
			if obj in whitelisted:
				exposed.add(attr_name)
				# Every Cloud API endpoint MUST take zero parameters (never trusts form_dict kwargs)
				self.assertEqual(
					len(inspect.signature(obj).parameters),
					0,
					f"api.{attr_name} must accept zero Python parameters.",
				)
				# Every Cloud API endpoint MUST be restricted to HTTP POST only
				self.assertEqual(
					set(frappe.allowed_http_methods_for_whitelisted_func[obj]),
					{"POST"},
					f"api.{attr_name} must allow POST only.",
				)

		self.assertEqual(
			exposed,
			{"ping", "receive_attendance_batch", "push_direct_attendance", "sync_device_watermark"},
		)

		# Simulated internal crash embedding api_secret & api_key MUST return generic HTTP 500 with zero leakage
		cfg = self._make_transport_cfg(use_gzip=True)
		with patch.object(
			api,
			"ingest_inbox_batch",
			side_effect=RuntimeError(f"DB boom secret={self.api_secret} key={self.api_key}"),
		):
			r_500 = transport.post_signed_json(
				cfg,
				transport.ENDPOINT_RECEIVE_BATCH,
				{"branch_id": self.branch_id, "events": [{"event_id": "BIO-0123456789abcdef01234567"}]},
				http_sender=self._dispatch_frappe_http,
			)

		self.assertFalse(r_500.ok)
		self.assertEqual(r_500.http_status, 500)
		self.assertEqual(r_500.error_code, "INTERNAL_SERVER_ERROR")
		self.assertEqual(r_500.failure_class, transport.FAILURE_SERVER_ERROR)
		serialized = json.dumps(r_500.data or {}) + (r_500.error_message or "")
		self.assertNotIn(self.api_secret, serialized)
		self.assertNotIn(self.api_key, serialized)
		self.assertNotIn("Traceback", serialized)
		self.assertNotIn("DB boom", serialized)

	# ------------------------------------------------------------------
	# 8. HTTPS Hardening: Untrusted Forwarded Headers, ProxyFix & Gunicorn Promotion
	# ------------------------------------------------------------------
	def test_https_guard_rejects_untrusted_forwarded_headers_proxyfix_and_gunicorn_promotion(self):
		frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
		raw_ping = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id}))
		http_url = f"http://erp.jahankodak.com{transport.ENDPOINT_PING}"
		https_url = f"https://erp.jahankodak.com{transport.ENDPOINT_PING}"

		def _send_ping(
			*,
			url: str = http_url,
			remote_addr: str | None = "203.0.113.50",
			extra_headers: dict[str, str] | None = None,
			header_tuples: list[tuple[str, str]] | None = None,
			environ_overrides: dict[str, Any] | None = None,
			drop_environ_keys: tuple[str, ...] = (),
			apply_proxy_fix: bool = False,
		) -> SimpleNamespace:
			base_hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_ping,
				content_encoding="gzip",
				content_type="application/octet-stream",
				extra_headers=extra_headers,
			)
			headers_arg: dict[str, str] | list[tuple[str, str]]
			if header_tuples is not None:
				headers_arg = list(base_hdrs.items()) + list(header_tuples)
			else:
				headers_arg = base_hdrs
			return self._dispatch_frappe_http(
				method="POST",
				url=url,
				headers=headers_arg,
				data=raw_ping,
				remote_addr=remote_addr,
				environ_overrides=environ_overrides,
				drop_environ_keys=drop_environ_keys,
				apply_proxy_fix=apply_proxy_fix,
			)

		# 1. Non-loopback HTTP without forwarded headers -> rejected 403
		r_plain = _send_ping(url=http_url, remote_addr="203.0.113.50")
		self.assertEqual(r_plain.status_code, 403)
		self.assertEqual(json.loads(r_plain.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 2a. Non-loopback HTTP with forged X-Forwarded-Proto: https from untrusted peer -> rejected 403
		r_forged = _send_ping(url=http_url, remote_addr="203.0.113.50", extra_headers={"X-Forwarded-Proto": "https"})
		self.assertEqual(r_forged.status_code, 403)
		self.assertEqual(json.loads(r_forged.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 2b. Real Werkzeug ProxyFix middleware with untrusted peer forging proto + IP + Host -> rejected 403
		r_proxyfix_forged = _send_ping(
			url=http_url,
			remote_addr="203.0.113.50",
			extra_headers={
				"X-Forwarded-Proto": "https",
				"X-Forwarded-For": "127.0.0.1",
				"X-Forwarded-Host": "127.0.0.1:8000",
			},
			apply_proxy_fix=True,
		)
		self.assertEqual(r_proxyfix_forged.status_code, 403)
		self.assertEqual(json.loads(r_proxyfix_forged.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 2c. Simulated Gunicorn forwarded_allow_ips=* promoting wsgi.url_scheme="https" from untrusted peer -> rejected 403
		for forged_hdr in (
			{"X-Forwarded-Proto": "https"},
			{"X-Forwarded-Ssl": "on"},
			{"X-Forwarded-Protocol": "ssl"},
			{"Front-End-Https": "on"},
			{"Forwarded": "proto=https"},
		):
			r_guni = _send_ping(url=https_url, remote_addr="203.0.113.50", extra_headers=forged_hdr)
			self.assertEqual(r_guni.status_code, 403, f"Expected 403 for untrusted promoted scheme with {forged_hdr}")
			self.assertEqual(json.loads(r_guni.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 2d. Loopback peer (127.0.0.1) NOT in attendance_sync_trusted_proxies + Gunicorn promoted scheme -> rejected 403
		r_local_unopted = _send_ping(
			url=https_url,
			remote_addr="127.0.0.1",
			extra_headers={"X-Forwarded-Proto": "https"},
		)
		self.assertEqual(r_local_unopted.status_code, 403)
		self.assertEqual(json.loads(r_local_unopted.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 3. Non-loopback HTTP with X-Forwarded-Proto: http -> rejected 403
		r_http_hdr = _send_ping(url=http_url, remote_addr="203.0.113.50", extra_headers={"X-Forwarded-Proto": "http"})
		self.assertEqual(r_http_hdr.status_code, 403)
		self.assertEqual(json.loads(r_http_hdr.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 4. Multiple / comma-separated forwarded values from untrusted peer -> rejected 403
		for multi_val in ("https, http", "http, https", "https, https"):
			r_multi = _send_ping(url=http_url, remote_addr="203.0.113.50", extra_headers={"X-Forwarded-Proto": multi_val})
			self.assertEqual(r_multi.status_code, 403)
			self.assertEqual(json.loads(r_multi.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		r_dup_hdr = _send_ping(
			url=http_url,
			remote_addr="203.0.113.50",
			header_tuples=[("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
		)
		self.assertEqual(r_dup_hdr.status_code, 403)
		self.assertEqual(json.loads(r_dup_hdr.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 5. Malformed forwarded values from untrusted peer -> rejected 403
		for bad_val in ("", "   ", "ftp", "wss", "https;proto=http", "https http", "javascript"):
			r_bad = _send_ping(url=http_url, remote_addr="203.0.113.50", extra_headers={"X-Forwarded-Proto": bad_val})
			self.assertEqual(r_bad.status_code, 403, f"Expected 403 for malformed XFP {bad_val!r}")
			self.assertEqual(json.loads(r_bad.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

	# ------------------------------------------------------------------
	# 9. HTTPS Hardening: Trusted Proxy Allowlist (Valid, Malformed Config & Bad Headers)
	# ------------------------------------------------------------------
	def test_https_guard_trusted_proxy_allowlist_valid_and_malformed_configs(self):
		frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
		raw_ping = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id}))
		http_url = f"http://erp.jahankodak.com{transport.ENDPOINT_PING}"
		https_url = f"https://erp.jahankodak.com{transport.ENDPOINT_PING}"

		def _send_ping(
			*,
			url: str = http_url,
			remote_addr: str | None = "10.10.0.5",
			extra_headers: dict[str, str] | None = None,
			header_tuples: list[tuple[str, str]] | None = None,
			apply_proxy_fix: bool = False,
		) -> SimpleNamespace:
			base_hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_ping,
				content_encoding="gzip",
				content_type="application/octet-stream",
				extra_headers=extra_headers,
			)
			headers_arg: dict[str, str] | list[tuple[str, str]]
			if header_tuples is not None:
				headers_arg = list(base_hdrs.items()) + list(header_tuples)
			else:
				headers_arg = base_hdrs
			return self._dispatch_frappe_http(
				method="POST",
				url=url,
				headers=headers_arg,
				data=raw_ping,
				remote_addr=remote_addr,
				apply_proxy_fix=apply_proxy_fix,
			)

		# 6a. Explicitly configured exact IPv4 trusted proxy with single exact 'https' -> accepted 200
		frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = ["10.10.0.5"]
		for valid_proto in ("https", "HTTPS", " https "):
			r_ok = _send_ping(remote_addr="10.10.0.5", extra_headers={"X-Forwarded-Proto": valid_proto})
			self.assertEqual(r_ok.status_code, 200, f"Expected 200 for trusted proxy proto={valid_proto!r}: {r_ok.text}")

		# 6b. Non-matching peer IP outside allowlist -> rejected 403
		r_other_peer = _send_ping(remote_addr="10.10.0.6", extra_headers={"X-Forwarded-Proto": "https"})
		self.assertEqual(r_other_peer.status_code, 403)
		self.assertEqual(json.loads(r_other_peer.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 6c. Strict CIDR IPv4 & exact IPv6 trusted proxies -> accepted 200
		frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = ["10.10.0.0/24", "fd00::1"]
		self.assertEqual(_send_ping(remote_addr="10.10.0.42", extra_headers={"X-Forwarded-Proto": "https"}).status_code, 200)
		self.assertEqual(_send_ping(remote_addr="fd00::1", extra_headers={"X-Forwarded-Proto": "https"}).status_code, 200)
		self.assertEqual(_send_ping(remote_addr="10.10.1.1", extra_headers={"X-Forwarded-Proto": "https"}).status_code, 403)

		# 6d. Local Nginx reverse proxy on 127.0.0.1 with Gunicorn wsgi.url_scheme="https" -> accepted 200
		frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = ["127.0.0.1", "::1"]
		r_nginx = _send_ping(url=https_url, remote_addr="127.0.0.1", extra_headers={"X-Forwarded-Proto": "https"})
		self.assertEqual(r_nginx.status_code, 200, r_nginx.text)

		# 6e. Trusted proxy behind ProxyFix with single valid X-Forwarded-Proto -> accepted 200;
		# comma-separated header through ProxyFix -> still rejected 403!
		frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = ["10.10.0.5"]
		r_pf_ok = _send_ping(
			remote_addr="10.10.0.5",
			extra_headers={"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Proto": "https"},
			apply_proxy_fix=True,
		)
		self.assertEqual(r_pf_ok.status_code, 200, r_pf_ok.text)
		r_pf_multi = _send_ping(
			remote_addr="10.10.0.5",
			extra_headers={"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Proto": "http, https"},
			apply_proxy_fix=True,
		)
		self.assertEqual(r_pf_multi.status_code, 403)
		self.assertEqual(json.loads(r_pf_multi.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 3 (trusted proxy). X-Forwarded-Proto: http from trusted proxy -> rejected 403 (even on Host: 127.0.0.1!)
		frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = ["127.0.0.1"]
		r_tp_http = _send_ping(url=http_url, remote_addr="127.0.0.1", extra_headers={"X-Forwarded-Proto": "http"})
		self.assertEqual(r_tp_http.status_code, 403)
		r_tp_http_loop_host = _send_ping(
			url=f"http://127.0.0.1:8000{transport.ENDPOINT_PING}",
			remote_addr="127.0.0.1",
			extra_headers={"X-Forwarded-Proto": "http"},
		)
		self.assertEqual(r_tp_http_loop_host.status_code, 403)

		# 4 & 5 (trusted proxy). Multiple, comma-separated, duplicate, and malformed X-Forwarded-Proto -> rejected 403
		for bad_proto in ("https, http", "http, https", "https, https", "", "   ", "ftp", "wss", "https;bad", "https http"):
			r_tp_bad = _send_ping(remote_addr="127.0.0.1", extra_headers={"X-Forwarded-Proto": bad_proto})
			self.assertEqual(r_tp_bad.status_code, 403, f"Expected 403 from trusted proxy for XFP={bad_proto!r}")
			self.assertEqual(json.loads(r_tp_bad.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		r_tp_dup = _send_ping(
			remote_addr="127.0.0.1",
			header_tuples=[("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
		)
		self.assertEqual(r_tp_dup.status_code, 403)
		self.assertEqual(json.loads(r_tp_dup.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# Also verify direct Headers.getlist() multi-header enforcement when not WSGI-coalesced
		with self.assertRaises(auth.AttendanceAuthError) as ctx_dup:
			api._parse_trusted_forwarded_proto(
				Headers([("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "https")])
			)
		self.assertEqual(ctx_dup.exception.http_status, 403)
		self.assertEqual(ctx_dup.exception.error_code, "INSECURE_TRANSPORT_REQUIRED")

		# 7a. Invalid or malformed attendance_sync_trusted_proxies configuration -> rejected safely with 403 (never 500)
		for bad_cfg in (
			"127.0.0.1",
			123,
			{"ip": "127.0.0.1"},
			["not-an-ip"],
			["999.999.999.999"],
			["10.0.0.0/99"],
			["10.0.0.5/24"],
			["*"],
			["0.0.0.0/0"],
			["::/0"],
			[""],
			[123],
		):
			frappe.conf[api.SITE_CONFIG_TRUSTED_PROXIES] = bad_cfg
			r_cfg_bad = _send_ping(url=https_url, remote_addr="127.0.0.1", extra_headers={"X-Forwarded-Proto": "https"})
			self.assertEqual(r_cfg_bad.status_code, 403, f"Expected safe 403 for malformed proxy config {bad_cfg!r}")
			self.assertEqual(json.loads(r_cfg_bad.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 7b. Missing or malformed TCP peer address (REMOTE_ADDR) -> rejected safely with 403 (never 500)
		frappe.conf.pop(api.SITE_CONFIG_TRUSTED_PROXIES, None)
		for bad_peer in (None, "", "   ", "not-an-ip", "127.0.0.1, 10.0.0.1", "/var/run/gunicorn.sock", "fe80::1%eth0"):
			r_peer_bad = _send_ping(url=https_url, remote_addr=bad_peer)
			self.assertEqual(r_peer_bad.status_code, 403, f"Expected safe 403 for malformed peer {bad_peer!r}")
			self.assertEqual(json.loads(r_peer_bad.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

	# ------------------------------------------------------------------
	# 10. HTTPS Hardening: Missing/Empty Scheme, Loopback Spoofing & Explicit Override
	# ------------------------------------------------------------------
	def test_https_guard_loopback_spoofing_missing_scheme_and_explicit_override(self):
		frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
		raw_ping = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id}))

		def _send(
			url: str,
			*,
			remote_addr: str = "203.0.113.50",
			extra_headers: dict[str, str] | None = None,
			environ_overrides: dict[str, Any] | None = None,
			drop_environ_keys: tuple[str, ...] = (),
		) -> SimpleNamespace:
			hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_ping,
				content_encoding="gzip",
				content_type="application/octet-stream",
				extra_headers=extra_headers,
			)
			return self._dispatch_frappe_http(
				method="POST",
				url=url,
				headers=hdrs,
				data=raw_ping,
				remote_addr=remote_addr,
				environ_overrides=environ_overrides,
				drop_environ_keys=drop_environ_keys,
			)

		# 8. Missing, empty, or unexpected wsgi.url_scheme -> rejected 403 (fail-closed!)
		for overrides, drop_keys, label in (
			({"wsgi.url_scheme": ""}, (), "empty scheme"),
			({}, ("wsgi.url_scheme",), "missing scheme"),
			({"wsgi.url_scheme": "ftp"}, (), "unexpected ftp scheme"),
			({"wsgi.url_scheme": "ws"}, (), "unexpected ws scheme"),
		):
			r_sch = _send(
				f"http://erp.jahankodak.com{transport.ENDPOINT_PING}",
				remote_addr="203.0.113.50",
				environ_overrides=overrides,
				drop_environ_keys=drop_keys,
			)
			self.assertEqual(r_sch.status_code, 403, f"Expected fail-closed 403 for {label}: {r_sch.text}")
			self.assertEqual(json.loads(r_sch.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

			# Even on loopback peer+host, empty/missing/unexpected scheme MUST fail closed
			r_sch_loop = _send(
				f"http://127.0.0.1:8000{transport.ENDPOINT_PING}",
				remote_addr="127.0.0.1",
				environ_overrides=overrides,
				drop_environ_keys=drop_keys,
			)
			self.assertEqual(r_sch_loop.status_code, 403, f"Expected fail-closed 403 on loopback for {label}")

		# 9. Remote peer spoofing Host: 127.0.0.1 (and [::1]) -> rejected 403
		for spoof_url in (
			f"http://127.0.0.1{transport.ENDPOINT_PING}",
			f"http://127.0.0.1:8000{transport.ENDPOINT_PING}",
			f"http://[::1]:8000{transport.ENDPOINT_PING}",
		):
			r_sp = _send(spoof_url, remote_addr="203.0.113.50")
			self.assertEqual(r_sp.status_code, 403, f"Expected 403 for spoofed loopback host {spoof_url}")
			self.assertEqual(json.loads(r_sp.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 10. Remote peer spoofing Host: localhost -> rejected 403; loopback peer + non-loopback Host -> rejected 403
		for spoof_local in (
			f"http://localhost{transport.ENDPOINT_PING}",
			f"http://localhost:8000{transport.ENDPOINT_PING}",
		):
			r_sl = _send(spoof_local, remote_addr="203.0.113.50")
			self.assertEqual(r_sl.status_code, 403, f"Expected 403 for spoofed localhost {spoof_local}")
			self.assertEqual(json.loads(r_sl.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		r_nonloop_host = _send(f"http://erp.jahankodak.com{transport.ENDPOINT_PING}", remote_addr="127.0.0.1")
		self.assertEqual(r_nonloop_host.status_code, 403)
		self.assertEqual(json.loads(r_nonloop_host.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

		# 11. Genuine IPv4 loopback HTTP (127.0.0.1, 127.0.0.2, IPv4-mapped ::ffff:127.0.0.1) -> permitted 200
		self.assertEqual(
			_send(f"http://127.0.0.1:8000{transport.ENDPOINT_PING}", remote_addr="127.0.0.1").status_code, 200
		)
		self.assertEqual(
			_send(f"http://127.0.0.2:8000{transport.ENDPOINT_PING}", remote_addr="127.0.0.2").status_code, 200
		)
		self.assertEqual(
			_send(f"http://127.0.0.1:8000{transport.ENDPOINT_PING}", remote_addr="::ffff:127.0.0.1").status_code, 200
		)

		# 12. Genuine IPv6 loopback HTTP -> permitted 200
		self.assertEqual(
			_send(f"http://[::1]:8000{transport.ENDPOINT_PING}", remote_addr="::1").status_code, 200
		)

		# 13. Genuine localhost loopback HTTP (IPv4 & IPv6 loopback peers) -> permitted 200
		self.assertEqual(
			_send(f"http://localhost:8000{transport.ENDPOINT_PING}", remote_addr="127.0.0.1").status_code, 200
		)
		self.assertEqual(
			_send(f"http://localhost:8000{transport.ENDPOINT_PING}", remote_addr="::1").status_code, 200
		)

		# 14. Explicit site-level insecure HTTP override (allow_insecure_attendance_sync_http = 1) -> permitted 200
		self.assertEqual(
			_send(f"http://erp.jahankodak.com{transport.ENDPOINT_PING}", remote_addr="203.0.113.50").status_code, 403
		)
		frappe.conf[transport.SITE_CONFIG_ALLOW_INSECURE_HTTP] = 1
		self.assertEqual(
			_send(f"http://erp.jahankodak.com{transport.ENDPOINT_PING}", remote_addr="203.0.113.50").status_code, 200
		)
		self.assertEqual(
			_send(f"http://192.168.10.20:8000{transport.ENDPOINT_PING}", remote_addr="192.168.10.99").status_code, 200
		)
		# Even with explicit HTTP override, missing/empty scheme MUST still fail closed!
		self.assertEqual(
			_send(
				f"http://erp.jahankodak.com{transport.ENDPOINT_PING}",
				remote_addr="203.0.113.50",
				environ_overrides={"wsgi.url_scheme": ""},
			).status_code,
			403,
		)

	# ------------------------------------------------------------------
	# 11. HTTPS Hardening Enforced Uniformly Across All Four Endpoints
	# ------------------------------------------------------------------
	def test_https_guard_enforced_uniformly_across_all_four_endpoints(self):
		frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
		dev = self._create_device("ALL4")
		emp = self._create_employee(pin="8801", suffix="ALL4")
		frappe.db.commit()

		ev_batch = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=datetime(2026, 12, 23, 10, 0, 0))
		ev_direct = self._make_event(device_serial=dev.serial_number, pin=emp.attendance_device_id, punch_time=datetime(2026, 12, 23, 11, 0, 0))

		endpoint_payloads = (
			(transport.ENDPOINT_PING, {"branch_id": self.branch_id, "branch_time_utc_ts": int(time.time())}),
			(transport.ENDPOINT_RECEIVE_BATCH, {"branch_id": self.branch_id, "events": [ev_batch]}),
			(transport.ENDPOINT_PUSH_DIRECT, {"branch_id": self.branch_id, "events": [ev_direct]}),
			(
				transport.ENDPOINT_SYNC_WATERMARK,
				{
					"branch_id": self.branch_id,
					"devices": [
						{
							"serial_number": dev.serial_number,
							"connection_status": "Online",
							"confirmed_sync_watermark": "2026-12-23 11:00:00",
							"unsynced_punch_count": 0,
						}
					],
				},
			),
		)

		for endpoint, payload in endpoint_payloads:
			raw_body = gzip.compress(constants.canonical_json_bytes(payload))
			fixed_nonce = secrets.token_hex(16)

			# Forged X-Forwarded-Proto: https from untrusted peer -> 403 BEFORE consuming HMAC nonce
			hdrs_forged = self._sign_raw_bytes(
				endpoint=endpoint,
				raw_body=raw_body,
				content_encoding="gzip",
				content_type="application/octet-stream",
				nonce=fixed_nonce,
				extra_headers={"X-Forwarded-Proto": "https"},
			)
			r_forged = self._dispatch_frappe_http(
				method="POST",
				url=f"http://erp.jahankodak.com{endpoint}",
				headers=hdrs_forged,
				data=raw_body,
				remote_addr="203.0.113.50",
			)
			self.assertEqual(r_forged.status_code, 403, f"Forged XFP not rejected on {endpoint}")
			self.assertEqual(json.loads(r_forged.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

			# Remote peer spoofing Host: 127.0.0.1 -> 403 BEFORE consuming HMAC nonce
			hdrs_spoof = self._sign_raw_bytes(
				endpoint=endpoint,
				raw_body=raw_body,
				content_encoding="gzip",
				content_type="application/octet-stream",
				nonce=fixed_nonce,
			)
			r_spoof = self._dispatch_frappe_http(
				method="POST",
				url=f"http://127.0.0.1:8000{endpoint}",
				headers=hdrs_spoof,
				data=raw_body,
				remote_addr="203.0.113.50",
			)
			self.assertEqual(r_spoof.status_code, 403, f"Spoofed Host not rejected on {endpoint}")
			self.assertEqual(json.loads(r_spoof.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")

			# Genuine HTTPS with the exact same signed payload & nonce now succeeds (200 OK),
			# confirming transport guard ran prior to nonce consumption and auth still works!
			with patch.object(frappe, "enqueue"):
				r_https = self._dispatch_frappe_http(
					method="POST",
					url=f"https://erp.jahankodak.com{endpoint}",
					headers=hdrs_spoof,
					data=raw_body,
					remote_addr="203.0.113.50",
				)
			self.assertEqual(r_https.status_code, 200, f"Genuine HTTPS failed on {endpoint}: {r_https.text}")

			# Replaying the exact same nonce over HTTPS is still rejected (401 REPLAY_DETECTED)
			r_replay = self._dispatch_frappe_http(
				method="POST",
				url=f"https://erp.jahankodak.com{endpoint}",
				headers=hdrs_spoof,
				data=raw_body,
				remote_addr="203.0.113.50",
			)
			self.assertEqual(r_replay.status_code, 401, f"Nonce replay not rejected on {endpoint}")
			self.assertEqual(json.loads(r_replay.text)["message"]["error_code"], "REPLAY_DETECTED")

	# ------------------------------------------------------------------
	# 12. Unrestricted Dual HTTP + HTTPS Accepted By Default Across All Four Endpoints
	# ------------------------------------------------------------------
	def test_dual_http_and_https_accepted_by_default_across_all_four_endpoints(self):
		# Ensure neither override flag is set in site_config
		frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)
		frappe.conf.pop(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP, None)

		dev = self._create_device("DUAL4")
		emp = self._create_employee(pin="8802", suffix="DUAL4")
		frappe.db.commit()

		# End-to-end client (transport.py) + Cloud HQ server (api.py) over plain HTTP IP, HTTP host:port, HTTP domain, and HTTPS
		for idx, base_url in enumerate(
			(
				"http://92.112.180.114",
				"http://192.168.10.20:8000",
				"http://erp.jahankodak.com",
				"https://erp.jahankodak.com",
			)
		):
			cfg = self._make_transport_cfg(cloud_url=base_url, use_gzip=True)
			ev_batch = self._make_event(
				device_serial=dev.serial_number,
				pin=emp.attendance_device_id,
				punch_time=datetime(2026, 12, 23, 8, idx, 0),
			)
			ev_direct = self._make_event(
				device_serial=dev.serial_number,
				pin=emp.attendance_device_id,
				punch_time=datetime(2026, 12, 23, 9, idx, 0),
			)
			wm_ts = f"2026-12-23 09:0{idx}:00"

			with patch.object(frappe, "enqueue"):
				r_ping = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_PING,
					{"branch_id": self.branch_id, "branch_time_utc_ts": int(time.time())},
					http_sender=self._dispatch_frappe_http,
				)
				self.assertTrue(r_ping.ok, f"ping failed for {base_url}: {r_ping.error_message}")
				self.assertEqual(r_ping.http_status, 200)

				r_batch = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_RECEIVE_BATCH,
					{"branch_id": self.branch_id, "events": [ev_batch]},
					http_sender=self._dispatch_frappe_http,
				)
				self.assertTrue(r_batch.ok, f"batch failed for {base_url}: {r_batch.error_message}")
				self.assertEqual(r_batch.http_status, 200)

				r_direct = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_PUSH_DIRECT,
					{"branch_id": self.branch_id, "events": [ev_direct]},
					http_sender=self._dispatch_frappe_http,
				)
				self.assertTrue(r_direct.ok, f"direct push failed for {base_url}: {r_direct.error_message}")
				self.assertEqual(r_direct.http_status, 200)

				r_wm = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_SYNC_WATERMARK,
					{
						"branch_id": self.branch_id,
						"devices": [
							{
								"serial_number": dev.serial_number,
								"connection_status": "Online",
								"confirmed_sync_watermark": wm_ts,
								"unsynced_punch_count": 0,
							}
						],
					},
					http_sender=self._dispatch_frappe_http,
				)
				self.assertTrue(r_wm.ok, f"watermark failed for {base_url}: {r_wm.error_message}")
				self.assertEqual(r_wm.http_status, 200)

		# HMAC authentication and replay protection remain strictly enforced over plain HTTP
		http_cfg = self._make_transport_cfg(cloud_url="http://92.112.180.114", use_gzip=True)
		fixed_nonce = secrets.token_hex(16)
		r_first = transport.post_signed_json(
			http_cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			nonce_fn=lambda: fixed_nonce,
			http_sender=self._dispatch_frappe_http,
		)
		self.assertTrue(r_first.ok)
		r_replay = transport.post_signed_json(
			http_cfg,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			nonce_fn=lambda: fixed_nonce,
			http_sender=self._dispatch_frappe_http,
		)
		self.assertEqual(r_replay.http_status, 401)
		self.assertEqual(r_replay.error_code, "REPLAY_DETECTED")

		# Missing, empty, or non-HTTP(S) WSGI schemes still fail closed with 403 even in default dual-protocol mode
		raw_ping = gzip.compress(constants.canonical_json_bytes({"branch_id": self.branch_id}))
		for overrides, drop_keys, label in (
			({"wsgi.url_scheme": ""}, (), "empty scheme"),
			({}, ("wsgi.url_scheme",), "missing scheme"),
			({"wsgi.url_scheme": "ftp"}, (), "ftp scheme"),
			({"wsgi.url_scheme": "ws"}, (), "ws scheme"),
		):
			hdrs = self._sign_raw_bytes(
				endpoint=transport.ENDPOINT_PING,
				raw_body=raw_ping,
				content_encoding="gzip",
				content_type="application/octet-stream",
			)
			r_bad = self._dispatch_frappe_http(
				method="POST",
				url=f"http://92.112.180.114{transport.ENDPOINT_PING}",
				headers=hdrs,
				data=raw_ping,
				remote_addr="203.0.113.50",
				environ_overrides=overrides,
				drop_environ_keys=drop_keys,
			)
			self.assertEqual(r_bad.status_code, 403, f"Expected fail-closed 403 for {label}: {r_bad.text}")
			self.assertEqual(json.loads(r_bad.text)["message"]["error_code"], "INSECURE_TRANSPORT_REQUIRED")


