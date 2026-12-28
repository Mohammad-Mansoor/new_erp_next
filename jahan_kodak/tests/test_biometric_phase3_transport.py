# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 3.1 automated tests for Branch-to-Cloud signed HTTP transport (transport.py).

Verification scope:
- Runs strictly on ``development.localhost`` (never touches ``branch01.local``).
- Uses controlled in-process loopback HTTP/HTTPS servers (IPv4 & IPv6) to verify
  real ``requests.Session`` wire behavior, canonical HMAC-SHA256 signing over
  exact transmitted bytes (``identity`` & ``gzip``), TLS certificate verification,
  redirect blocking without credential leakage, ``max_retries=0``, timeouts,
  HTTP status classification, ``Retry-After``, exponential backoff + bounded
  jitter, malformed response handling, secret redaction, ``ping_cloud()``, and
  System Manager RBAC / server-role enforcement on ``test_cloud_connection()``.
- Cleans up all temporary fixtures, test users, temp certs, and config changes.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import http.server
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any
from unittest.mock import patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import auth, constants, transport


class _CapturedRequest:
	def __init__(self, method: str, path: str, headers: dict[str, str], raw_body: bytes):
		self.method = method
		self.path = path
		self.headers = headers
		self.raw_body = raw_body


class _ControlledHTTPServer:
	"""Thread-backed loopback HTTP/HTTPS test server supporting IPv4, IPv6, TLS, delays, and socket drops."""

	def __init__(
		self,
		handler_fn,
		*,
		host: str = "127.0.0.1",
		ipv6: bool = False,
		ssl_context: ssl.SSLContext | None = None,
	):
		self.handler_fn = handler_fn
		self.host = host
		self.ipv6 = ipv6
		self.ssl_context = ssl_context
		self.captured: list[_CapturedRequest] = []
		self._lock = threading.Lock()
		self._httpd: http.server.ThreadingHTTPServer | None = None
		self._thread: threading.Thread | None = None

	@property
	def port(self) -> int:
		assert self._httpd is not None
		return int(self._httpd.server_address[1])

	@property
	def base_url(self) -> str:
		scheme = "https" if self.ssl_context else "http"
		host_part = f"[{self.host}]" if self.ipv6 else self.host
		return f"{scheme}://{host_part}:{self.port}"

	def __enter__(self) -> _ControlledHTTPServer:
		parent = self

		class _Handler(http.server.BaseHTTPRequestHandler):
			protocol_version = "HTTP/1.1"

			def log_message(self, format, *args):  # noqa: A002
				return

			def do_POST(self):  # noqa: N802
				length = int(self.headers.get("Content-Length") or "0")
				raw_body = self.rfile.read(length) if length > 0 else b""
				hdrs = {k: v for k, v in self.headers.items()}
				req = _CapturedRequest("POST", self.path, hdrs, raw_body)
				with parent._lock:
					parent.captured.append(req)

				result = parent.handler_fn(req, self)
				if result is None:
					# Handler intentionally closed/aborted socket directly.
					return

				status_code, resp_headers, body_bytes = result
				try:
					self.send_response(status_code)
					has_cl = any(k.lower() == "content-length" for k in resp_headers)
					for k, v in resp_headers.items():
						self.send_header(k, v)
					if not has_cl:
						self.send_header("Content-Length", str(len(body_bytes)))
					self.send_header("Connection", "close")
					self.end_headers()
					if body_bytes:
						self.wfile.write(body_bytes)
				except (BrokenPipeError, ConnectionResetError, OSError):
					# Expected when a test client enforces ReadTimeout and closes the socket early.
					return

			def do_GET(self):  # noqa: N802
				self.do_POST()

		server_cls = http.server.ThreadingHTTPServer
		if self.ipv6:

			class _IPv6Server(http.server.ThreadingHTTPServer):
				address_family = socket.AF_INET6

			server_cls = _IPv6Server

		self._httpd = server_cls((self.host, 0), _Handler)
		if self.ssl_context is not None:
			self._httpd.socket = self.ssl_context.wrap_socket(self._httpd.socket, server_side=True)

		self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
		self._thread.start()
		return self

	def __exit__(self, exc_type, exc, tb) -> None:
		if self._httpd is not None:
			self._httpd.shutdown()
			self._httpd.server_close()
		if self._thread is not None:
			self._thread.join(timeout=3)


def _json_response(status_code: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None):
	raw = json.dumps(body).encode("utf-8")
	headers = {"Content-Type": "application/json"}
	if extra_headers:
		headers.update(extra_headers)
	return status_code, headers, raw


class TestBiometricPhase3Transport(FrappeTestCase):
	"""Comprehensive Step 3.1 tests for Branch-to-Cloud signed HTTP transport."""

	def setUp(self) -> None:
		super().setUp()
		frappe.set_user("Administrator")
		self._run_tag = secrets.token_hex(4).upper()
		self._created_users: list[str] = []
		self._created_branches: list[str] = []
		self._created_cbm: list[str] = []
		self._temp_dirs: list[str] = []

		# Snapshot existing Attendance Sync Config so tearDown restores exact prior state.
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
			"enable_gzip_compression": cfg.enable_gzip_compression,
			"http_timeout_seconds": cfg.http_timeout_seconds,
			"max_retry_attempts": cfg.max_retry_attempts,
			"hmac_replay_window_seconds": cfg.hmac_replay_window_seconds,
		}

		self.branch_id = f"TR_BR_{self._run_tag}"
		self.api_key = f"tr_key_{self._run_tag}_SensitiveKeyToken"
		self.api_secret = f"tr_sec_{self._run_tag}_UltraSecretHmacValue!"

	def tearDown(self) -> None:
		frappe.set_user("Administrator")

		# Restore Attendance Sync Config cleanly.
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

		for cbm in self._created_cbm:
			if frappe.db.exists("Cloud Branch Master", cbm):
				frappe.delete_doc("Cloud Branch Master", cbm, force=True, ignore_permissions=True)

		for user in self._created_users:
			if frappe.db.exists("User", user):
				frappe.delete_doc("User", user, force=True, ignore_permissions=True)

		for br in self._created_branches:
			if frappe.db.exists("Branch", br):
				frappe.delete_doc("Branch", br, force=True, ignore_permissions=True)

		for dpath in self._temp_dirs:
			shutil.rmtree(dpath, ignore_errors=True)

		frappe.db.commit()
		super().tearDown()

	def _create_branch(self, suffix: str = "MAIN") -> str:
		name = f"TR_BR_{self._run_tag}_{suffix}"
		if not frappe.db.exists("Branch", name):
			doc_data: dict[str, Any] = {"doctype": "Branch", "branch": name}
			if frappe.get_meta("Branch").has_field("custom_company"):
				company = frappe.db.get_value("Company", {}, "name")
				if company:
					doc_data["custom_company"] = company
			doc = frappe.get_doc(doc_data)
			doc.insert(ignore_permissions=True)
			self._created_branches.append(name)
		return name

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"tr_test_{self._run_tag.lower()}_{suffix}@example.invalid"
		doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"TransportTest{suffix}",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_users.append(email)
		return email

	def _configure_branch_sync(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_BRANCH,
		cloud_url: str = "http://127.0.0.1:8000",
		use_gzip: int = 1,
		http_timeout_seconds: int = 15,
	) -> None:
		branch_doc_name = self._create_branch()
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = branch_doc_name
		cfg.branch_id = self.branch_id
		cfg.cloud_url = cloud_url
		cfg.api_key = self.api_key
		cfg.api_secret = self.api_secret
		cfg.enable_gzip_compression = use_gzip
		cfg.http_timeout_seconds = http_timeout_seconds
		cfg.flags.ignore_validate = False
		cfg.save(ignore_permissions=True)

	def _make_config(
		self,
		cloud_url: str,
		*,
		use_gzip: bool = True,
		http_timeout_seconds: float = 5,
		connect_timeout_seconds: float = 5,
		verify_tls: bool | str = True,
		allow_insecure_http: bool = False,
	) -> transport.TransportConfig:
		return transport.TransportConfig(
			cloud_url=cloud_url,
			branch_id=self.branch_id,
			api_key=self.api_key,
			api_secret=self.api_secret,
			use_gzip=use_gzip,
			http_timeout_seconds=http_timeout_seconds,  # type: ignore[arg-type]
			connect_timeout_seconds=connect_timeout_seconds,  # type: ignore[arg-type]
			verify_tls=verify_tls,
			allow_insecure_http=allow_insecure_http,
		)

	# ------------------------------------------------------------------
	# 1. Identity & Gzip Wire Transmission + Canonical HMAC + Fresh Nonce/Timestamp
	# ------------------------------------------------------------------
	def test_identity_and_gzip_wire_hmac_and_fresh_nonce_timestamp(self):
		payload = {
			"branch_id": self.branch_id,
			"batch_id": f"BATCH-{self._run_tag}",
			"events": [{"punch_uid": "BIO-0123456789abcdef01234567", "device_user_id": "101"}],
		}

		def _handler(req: _CapturedRequest, _h):
			return _json_response(200, {"message": {"status": "OK", "received_len": len(req.raw_body)}})

		with _ControlledHTTPServer(_handler) as srv:
			# Test both gzip=True and gzip=False over real loopback TCP socket
			for use_gzip, exp_encoding, exp_ct in (
				(True, "gzip", "application/octet-stream"),
				(False, "identity", "application/json"),
			):
				cfg = self._make_config(srv.base_url, use_gzip=use_gzip)
				ticks = iter([1798030001.0, 1798030005.0])
				resp1 = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_RECEIVE_BATCH,
					payload,
					clock_fn=lambda: next(ticks),
				)
				resp2 = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_RECEIVE_BATCH,
					payload,
					clock_fn=lambda: next(ticks),
				)

				self.assertTrue(resp1.ok, resp1.error_message)
				self.assertTrue(resp2.ok, resp2.error_message)
				self.assertEqual(resp1.content_encoding, exp_encoding)
				self.assertEqual(resp2.content_encoding, exp_encoding)

				# Fresh timestamp & cryptographically unique nonce on every individual call
				self.assertEqual(resp1.request_timestamp, "1798030001")
				self.assertEqual(resp2.request_timestamp, "1798030005")
				self.assertNotEqual(resp1.request_nonce, resp2.request_nonce)
				self.assertEqual(len(resp1.request_nonce), 32)
				self.assertEqual(len(resp2.request_nonce), 32)

				cap1, cap2 = srv.captured[-2], srv.captured[-1]
				for cap in (cap1, cap2):
					self.assertEqual(cap.method, "POST")
					self.assertEqual(cap.path, transport.ENDPOINT_RECEIVE_BATCH)
					self.assertEqual(cap.headers.get("Content-Encoding"), exp_encoding)
					self.assertEqual(cap.headers.get("Content-Type"), exp_ct)
					self.assertNotIn("Authorization", cap.headers)
					self.assertNotIn("Cookie", cap.headers)

					# Verify canonical HMAC-SHA256 over the EXACT transmitted raw wire bytes
					expected_sig = auth.compute_hmac_signature(
						api_secret=self.api_secret,
						method=cap.method,
						endpoint=cap.path,
						branch_id=cap.headers[constants.HEADER_BRANCH],
						api_key=cap.headers[constants.HEADER_API_KEY],
						timestamp=cap.headers[constants.HEADER_TIMESTAMP],
						nonce=cap.headers[constants.HEADER_NONCE],
						content_encoding=cap.headers["Content-Encoding"],
						raw_body=cap.raw_body,
					)
					self.assertTrue(hmac.compare_digest(expected_sig, cap.headers[constants.HEADER_SIGNATURE]))

					if use_gzip:
						self.assertTrue(cap.raw_body.startswith(b"\x1f\x8b"))
						decoded = json.loads(gzip.decompress(cap.raw_body).decode("utf-8"))
					else:
						decoded = json.loads(cap.raw_body.decode("utf-8"))
					self.assertEqual(decoded, payload)

				# Different nonces/timestamps must produce distinct HMAC signatures
				self.assertNotEqual(
					cap1.headers[constants.HEADER_SIGNATURE],
					cap2.headers[constants.HEADER_SIGNATURE],
				)

	# ------------------------------------------------------------------
	# 2. Cross-Verification With Phase 1 auth.verify_request() Over Exact Wire Bytes
	# ------------------------------------------------------------------
	def test_transmitted_wire_bytes_pass_phase1_auth_verify_request(self):
		# Create temporary Cloud Branch Master & verify captured wire bytes directly with auth.verify_request()
		cbm = frappe.get_doc(
			{
				"doctype": "Cloud Branch Master",
				"branch_id": self.branch_id,
				"api_key": self.api_key,
				"api_secret": self.api_secret,
				"is_active": 1,
			}
		)
		cbm.insert(ignore_permissions=True)
		self._created_cbm.append(cbm.name)

		fixed_ts = 1798031000
		payload = {"branch_id": self.branch_id, "branch_time_utc_ts": fixed_ts, "delivery_mode": "Direct"}

		def _handler(req: _CapturedRequest, _h):
			return _json_response(200, {"message": {"status": "OK"}})

		with _ControlledHTTPServer(_handler) as srv:
			for use_gzip in (True, False):
				cfg = self._make_config(srv.base_url, use_gzip=use_gzip)
				resp = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_PING,
					payload,
					clock_fn=lambda: float(fixed_ts),
				)
				self.assertTrue(resp.ok)

			captured_gzip, captured_plain = srv.captured[0], srv.captured[1]

		# Switch config to Cloud (HQ) solely to invoke Phase 1 auth.verify_request() on exact wire bytes
		self._configure_branch_sync(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)

		for cap in (captured_gzip, captured_plain):
			verified = auth.verify_request(
				method=cap.method,
				endpoint=cap.path,
				headers=cap.headers,
				raw_body=cap.raw_body,
				now_ts=fixed_ts + 2,
			)
			self.assertEqual(verified.branch_id, self.branch_id)
			self.assertEqual(verified.payload, payload)
			self.assertEqual(verified.raw_body_sha256, hashlib.sha256(cap.raw_body).hexdigest())

			# Exact same wire bytes replayed must be rejected by Phase 1 nonce protection
			with self.assertRaises(auth.AttendanceAuthError) as ctx:
				auth.verify_request(
					method=cap.method,
					endpoint=cap.path,
					headers=cap.headers,
					raw_body=cap.raw_body,
					now_ts=fixed_ts + 3,
				)
			self.assertEqual(ctx.exception.error_code, "REPLAY_DETECTED")

	# ------------------------------------------------------------------
	# 3. IPv4 Loopback, IPv6 Loopback, localhost, Non-Loopback HTTP Rejection & Override
	# ------------------------------------------------------------------
	def test_loopback_policy_ipv4_ipv6_localhost_and_insecure_http_override(self):
		# Loopback classifier checks
		for allowed_host in ("localhost", "LOCALHOST", "127.0.0.1", "127.0.0.2", "127.255.255.254", "::1", "[::1]"):
			self.assertTrue(transport.is_loopback_host(allowed_host), f"Expected loopback: {allowed_host}")

		for non_loopback in (
			"0.0.0.0",
			"::",
			"192.168.1.10",
			"10.0.0.5",
			"172.16.0.5",
			"169.254.1.1",
			"fe80::1",
			"erp.jahankodak.com",
			"localhost.evil.com",
			"127.0.0.1.nip.io",
			"",
			None,
		):
			self.assertFalse(transport.is_loopback_host(non_loopback), f"Must NOT be loopback: {non_loopback}")

		# HTTPS non-loopback always permitted
		self.assertEqual(
			transport.validate_cloud_url("https://erp.jahankodak.com/"),
			"https://erp.jahankodak.com",
		)

		# By default (no restriction), BOTH http:// and https:// are permitted for any valid host (public IP, LAN IP, domain, loopback)
		orig_enforce = frappe.conf.get(transport.SITE_CONFIG_ENFORCE_HTTPS)
		orig_allow = frappe.conf.get(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP)
		try:
			frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)
			frappe.conf.pop(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP, None)
			self.assertFalse(transport.is_https_enforcement_enabled())
			self.assertTrue(transport.is_insecure_http_override_enabled())

			for default_ok_url, expected in (
				("http://92.112.180.114/", "http://92.112.180.114"),
				("http://92.112.180.114:8000/", "http://92.112.180.114:8000"),
				("http://erp.jahankodak.com/", "http://erp.jahankodak.com"),
				("https://erp.jahankodak.com/", "https://erp.jahankodak.com"),
				("http://192.168.1.10:8000", "http://192.168.1.10:8000"),
				("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
				("http://[::1]:8000/", "http://[::1]:8000"),
				("http://localhost:8000", "http://localhost:8000"),
			):
				self.assertEqual(transport.validate_cloud_url(default_ok_url), expected)

			# HTTP loopback (IPv4, IPv6, localhost) permitted even when allow_insecure_http=False
			self.assertEqual(transport.validate_cloud_url("http://127.0.0.1:8000", allow_insecure_http=False), "http://127.0.0.1:8000")
			self.assertEqual(transport.validate_cloud_url("http://[::1]:8000/", allow_insecure_http=False), "http://[::1]:8000")
			self.assertEqual(transport.validate_cloud_url("http://localhost:8000", allow_insecure_http=False), "http://localhost:8000")

			# Explicit allow_insecure_http=False still rejects non-loopback HTTP
			for bad_http in (
				"http://erp.jahankodak.com",
				"http://92.112.180.114",
				"http://192.168.1.10:8000",
				"http://10.0.0.5",
				"http://0.0.0.0:8000",
				"http://[::]:8000",
			):
				with self.assertRaises(transport.TransportSecurityError) as ctx:
					transport.validate_cloud_url(bad_http, allow_insecure_http=False)
				self.assertEqual(ctx.exception.error_code, "INSECURE_CLOUD_URL")

			# Disallowed URL forms (embedded credentials, path prefix, query string, bad scheme) ALWAYS rejected
			for malformed_url in (
				"https://user:pass@erp.jahankodak.com",
				"http://user:pass@92.112.180.114",
				"https://erp.jahankodak.com/subpath",
				"https://erp.jahankodak.com?x=1",
				"ftp://erp.jahankodak.com",
				"https://erp.jahankodak.com\r\nX-Injected: 1",
			):
				with self.assertRaises(transport.TransportSecurityError):
					transport.validate_cloud_url(malformed_url, allow_insecure_http=True)

			# Optional opt-in site_config HTTPS enforcement (enforce_attendance_sync_https=1) rejects non-loopback HTTP
			frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
			self.assertTrue(transport.is_https_enforcement_enabled())
			self.assertFalse(transport.is_insecure_http_override_enabled())
			with self.assertRaises(transport.TransportSecurityError) as ctx:
				transport.validate_cloud_url("http://192.168.1.50:8000")
			self.assertEqual(ctx.exception.error_code, "INSECURE_CLOUD_URL")

			# Explicit allow_insecure_attendance_sync_http=1 overrides enforce_attendance_sync_https=1
			frappe.conf[transport.SITE_CONFIG_ALLOW_INSECURE_HTTP] = 1
			self.assertFalse(transport.is_https_enforcement_enabled())
			self.assertTrue(transport.is_insecure_http_override_enabled())
			self.assertEqual(
				transport.validate_cloud_url("http://192.168.1.50:8000/"),
				"http://192.168.1.50:8000",
			)
		finally:
			if orig_enforce is None:
				frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)
			else:
				frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = orig_enforce
			if orig_allow is None:
				frappe.conf.pop(transport.SITE_CONFIG_ALLOW_INSECURE_HTTP, None)
			else:
				frappe.conf[transport.SITE_CONFIG_ALLOW_INSECURE_HTTP] = orig_allow

		# Real IPv6 loopback wire transmission (if kernel supports IPv6 loopback)
		ipv6_available = False
		try:
			s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
			s.bind(("::1", 0))
			s.close()
			ipv6_available = True
		except OSError:
			ipv6_available = False

		if ipv6_available:
			def _v6_handler(req: _CapturedRequest, _h):
				return _json_response(200, {"message": {"status": "OK", "v6": True}})

			with _ControlledHTTPServer(_v6_handler, host="::1", ipv6=True) as srv6:
				cfg6 = self._make_config(srv6.base_url, allow_insecure_http=False)
				resp6 = transport.post_signed_json(cfg6, transport.ENDPOINT_PING, {"branch_id": self.branch_id})
				self.assertTrue(resp6.ok, resp6.error_message)
				self.assertTrue(resp6.data and resp6.data.get("v6"))

	# ------------------------------------------------------------------
	# 4. Real HTTPS TLS Certificate Verification & Prohibition of verify_tls=False
	# ------------------------------------------------------------------
	def test_https_tls_certificate_verification_real_socket_and_no_disable(self):
		# Explicitly forbid verify_tls=False before any socket opens
		bad_cfg = self._make_config("https://127.0.0.1:443", verify_tls=False)
		with self.assertRaises(transport.TransportSecurityError) as ctx:
			transport.post_signed_json(bad_cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id})
		self.assertEqual(ctx.exception.error_code, "TLS_VERIFICATION_REQUIRED")

		# Generate ephemeral self-signed localhost/127.0.0.1 TLS cert using openssl for real TLS handshake tests
		tmp_dir = tempfile.mkdtemp(prefix="jk_bio_tls_")
		self._temp_dirs.append(tmp_dir)
		cert_path = os.path.join(tmp_dir, "cert.pem")
		key_path = os.path.join(tmp_dir, "key.pem")
		ext_path = os.path.join(tmp_dir, "ext.cnf")
		with open(ext_path, "w", encoding="utf-8") as fh:
			fh.write("subjectAltName=IP:127.0.0.1,DNS:localhost\n")

		proc = subprocess.run(
			[
				"openssl",
				"req",
				"-x509",
				"-newkey",
				"rsa:2048",
				"-keyout",
				key_path,
				"-out",
				cert_path,
				"-days",
				"1",
				"-nodes",
				"-subj",
				"/CN=127.0.0.1",
				"-addext",
				"subjectAltName=IP:127.0.0.1,DNS:localhost",
			],
			capture_output=True,
			text=True,
			check=False,
		)
		self.assertEqual(proc.returncode, 0, f"openssl failed: {proc.stderr}")

		ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
		ssl_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

		def _tls_handler(req: _CapturedRequest, _h):
			return _json_response(200, {"message": {"status": "OK", "tls": True}})

		with _ControlledHTTPServer(_tls_handler, host="127.0.0.1", ssl_context=ssl_ctx) as tls_srv:
			# 1. Default verify_tls=True MUST reject untrusted self-signed cert
			strict_cfg = self._make_config(tls_srv.base_url, verify_tls=True)
			resp_untrusted = transport.post_signed_json(
				strict_cfg,
				transport.ENDPOINT_PING,
				{"branch_id": self.branch_id},
			)
			self.assertFalse(resp_untrusted.ok)
			self.assertEqual(resp_untrusted.http_status, 0)
			self.assertEqual(resp_untrusted.failure_class, transport.FAILURE_TLS_ERROR)
			self.assertEqual(resp_untrusted.error_code, "TLS_VERIFICATION_FAILED")
			self.assertTrue(resp_untrusted.retryable)

			# 2. Trusting the exact test CA cert succeeds over real HTTPS
			trusted_cfg = self._make_config(tls_srv.base_url, verify_tls=cert_path)
			resp_trusted = transport.post_signed_json(
				trusted_cfg,
				transport.ENDPOINT_PING,
				{"branch_id": self.branch_id},
			)
			self.assertTrue(resp_trusted.ok, resp_trusted.error_message)
			self.assertEqual(resp_trusted.http_status, 200)
			self.assertTrue(resp_trusted.data and resp_trusted.data.get("tls"))

	# ------------------------------------------------------------------
	# 5. Redirect Rejection Without Credential Leakage (301/302/307/308)
	# ------------------------------------------------------------------
	def test_redirect_blocked_without_credential_leakage(self):
		sink_hits: list[_CapturedRequest] = []

		def _sink_handler(req: _CapturedRequest, _h):
			sink_hits.append(req)
			return _json_response(200, {"message": {"status": "OK"}})

		with _ControlledHTTPServer(_sink_handler) as sink_srv:
			for code in (301, 302, 307, 308):
				def _redir_handler(_req: _CapturedRequest, _h, status=code):
					return status, {"Location": f"{sink_srv.base_url}/steal-headers?token={self.api_secret}"}, b""

				with _ControlledHTTPServer(_redir_handler) as redir_srv:
					cfg = self._make_config(redir_srv.base_url)
					resp = transport.post_signed_json(cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id})

					self.assertFalse(resp.ok)
					self.assertEqual(resp.http_status, code)
					self.assertEqual(resp.failure_class, transport.FAILURE_REDIRECT_BLOCKED)
					self.assertEqual(resp.error_code, "HTTP_REDIRECT_BLOCKED")
					self.assertTrue(resp.retryable)
					# Secret embedded in Location header must be redacted
					self.assertNotIn(self.api_secret, resp.error_message or "")

		# Target redirect destination MUST receive ZERO requests (zero header leakage!)
		self.assertEqual(len(sink_hits), 0)

	# ------------------------------------------------------------------
	# 6. Automatic Retries Disabled (max_retries=0) + Connect & Read Timeouts
	# ------------------------------------------------------------------
	def test_auto_retries_disabled_and_connect_read_timeouts(self):
		# Verify urllib3 HTTPAdapter max_retries is strictly 0
		session = transport.build_http_session()
		try:
			self.assertFalse(session.trust_env)
			for prefix in ("http://", "https://"):
				adapter = session.adapters[prefix]
				self.assertEqual(adapter.max_retries.total, 0)
		finally:
			session.close()

		# 1. Abrupt socket close: server must see exactly ONE connection attempt (zero hidden retries)
		def _drop_handler(_req: _CapturedRequest, handler):
			handler.close_connection = True
			try:
				handler.connection.shutdown(socket.SHUT_RDWR)
			except OSError:
				pass
			handler.connection.close()
			return None

		with _ControlledHTTPServer(_drop_handler) as drop_srv:
			cfg = self._make_config(drop_srv.base_url)
			resp_drop = transport.post_signed_json(cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id})
			self.assertFalse(resp_drop.ok)
			self.assertEqual(resp_drop.failure_class, transport.FAILURE_TRANSIENT_NETWORK)
			self.assertEqual(resp_drop.error_code, "CONNECTION_ERROR")
			self.assertTrue(resp_drop.retryable)
			self.assertEqual(len(drop_srv.captured), 1)

		# 2. Real ReadTimeout over loopback socket
		def _slow_handler(_req: _CapturedRequest, _h):
			time.sleep(0.45)
			return _json_response(200, {"message": {"status": "OK"}})

		with _ControlledHTTPServer(_slow_handler) as slow_srv:
			cfg_slow = self._make_config(slow_srv.base_url, http_timeout_seconds=0.12, connect_timeout_seconds=1.0)
			resp_rt = transport.post_signed_json(cfg_slow, transport.ENDPOINT_PING, {"branch_id": self.branch_id})
			self.assertFalse(resp_rt.ok)
			self.assertEqual(resp_rt.http_status, 0)
			self.assertEqual(resp_rt.failure_class, transport.FAILURE_TRANSIENT_NETWORK)
			self.assertEqual(resp_rt.error_code, "READ_TIMEOUT")
			self.assertTrue(resp_rt.retryable)
			self.assertEqual(len(slow_srv.captured), 1)

		# 3. ConnectTimeout classification & exact (connect, read) timeout tuple propagation
		seen_timeout: list[Any] = []

		def _connect_timeout_sender(**kwargs):
			seen_timeout.append(kwargs["timeout"])
			raise requests.exceptions.ConnectTimeout(f"timed out contacting {self.api_secret}")

		cfg_ct = self._make_config("https://erp.jahankodak.com", http_timeout_seconds=45, connect_timeout_seconds=10)
		resp_ct = transport.post_signed_json(
			cfg_ct,
			transport.ENDPOINT_PING,
			{"branch_id": self.branch_id},
			http_sender=_connect_timeout_sender,
		)
		self.assertEqual(seen_timeout, [(10, 45)])
		self.assertFalse(resp_ct.ok)
		self.assertEqual(resp_ct.failure_class, transport.FAILURE_TRANSIENT_NETWORK)
		self.assertEqual(resp_ct.error_code, "CONNECT_TIMEOUT")
		self.assertTrue(resp_ct.retryable)
		self.assertNotIn(self.api_secret, resp_ct.error_message or "")

	# ------------------------------------------------------------------
	# 7. HTTP 401, 403, 413, 429, 5xx Classification & Retry-After Parsing
	# ------------------------------------------------------------------
	def test_http_status_classification_and_retry_after_handling(self):
		fixed_now = 1798035000.0
		future_http_date = format_datetime(
			datetime.fromtimestamp(fixed_now + 95, tz=timezone.utc), usegmt=True
		)

		scenarios = [
			(401, {"status": "REJECTED", "error_code": "INVALID_SIGNATURE", "message": "Bad HMAC"}, {}, transport.FAILURE_AUTH_HOLD, True, False, None),
			(401, {"status": "REJECTED", "error_code": "TIMESTAMP_OUT_OF_RANGE", "message": "Clock skew"}, {}, transport.FAILURE_CLOCK_OR_REPLAY, True, False, None),
			(401, {"status": "REJECTED", "error_code": "REPLAY_DETECTED", "message": "Nonce used"}, {}, transport.FAILURE_CLOCK_OR_REPLAY, True, False, None),
			(403, {"status": "REJECTED", "error_code": "BRANCH_DISABLED", "message": "Branch off"}, {}, transport.FAILURE_AUTH_HOLD, True, False, None),
			(413, {"status": "REJECTED", "error_code": "PAYLOAD_TOO_LARGE", "message": "Too big"}, {}, transport.FAILURE_PAYLOAD_TOO_LARGE, False, True, None),
			(429, {"status": "REJECTED", "error_code": "RATE_LIMITED", "message": "Slow down"}, {"Retry-After": "120"}, transport.FAILURE_RATE_LIMITED, True, False, 120),
			(503, {"status": "ERROR", "message": "Maintenance"}, {"Retry-After": future_http_date}, transport.FAILURE_SERVER_ERROR, True, False, 95),
			(500, {"status": "ERROR", "message": "Server crash"}, {}, transport.FAILURE_SERVER_ERROR, True, False, None),
			(502, {"status": "ERROR", "message": "Bad gateway"}, {}, transport.FAILURE_SERVER_ERROR, True, False, None),
			(504, {"status": "ERROR", "message": "Gateway timeout"}, {}, transport.FAILURE_SERVER_ERROR, True, False, None),
			(400, {"status": "REJECTED", "error_code": "INVALID_JSON", "message": "Bad payload"}, {}, transport.FAILURE_CLIENT_REJECTED, False, False, None),
		]

		for status_code, body, extra_hdrs, exp_cls, exp_retry, exp_split, exp_ra in scenarios:
			def _err_handler(_req, _h, sc=status_code, b=body, eh=extra_hdrs):
				return _json_response(sc, {"message": b}, extra_headers=eh)

			with _ControlledHTTPServer(_err_handler) as srv:
				cfg = self._make_config(srv.base_url)
				resp = transport.post_signed_json(
					cfg,
					transport.ENDPOINT_RECEIVE_BATCH,
					{"branch_id": self.branch_id},
					clock_fn=lambda: fixed_now,
				)
				self.assertFalse(resp.ok, f"Expected failure for HTTP {status_code}")
				self.assertEqual(resp.http_status, status_code)
				self.assertEqual(resp.failure_class, exp_cls, f"Mismatch for HTTP {status_code}")
				self.assertEqual(resp.retryable, exp_retry, f"Retryable mismatch for HTTP {status_code}")
				self.assertEqual(resp.should_split_batch, exp_split, f"Split mismatch for HTTP {status_code}")
				self.assertEqual(resp.retry_after_seconds, exp_ra, f"Retry-After mismatch for HTTP {status_code}")

		# Direct parse_retry_after_seconds edge cases (cap, past date, invalid/negative)
		self.assertEqual(transport.parse_retry_after_seconds("99999"), 3600)
		self.assertEqual(transport.parse_retry_after_seconds("0"), 0)
		self.assertIsNone(transport.parse_retry_after_seconds("-10"))
		self.assertIsNone(transport.parse_retry_after_seconds("not-a-date"))
		past_date = format_datetime(datetime.fromtimestamp(fixed_now - 60, tz=timezone.utc), usegmt=True)
		self.assertEqual(transport.parse_retry_after_seconds(past_date, now_ts=fixed_now), 0)

		# Pre-flight local body size guard triggers 413 + should_split_batch without network I/O
		called = []
		oversized_payload = {"branch_id": self.branch_id, "blob": "A" * (constants.MAX_DECOMPRESSED_BODY_BYTES + 100)}
		cfg_local = self._make_config("https://erp.jahankodak.com")
		resp_413_local = transport.post_signed_json(
			cfg_local,
			transport.ENDPOINT_RECEIVE_BATCH,
			oversized_payload,
			http_sender=lambda **kw: called.append(kw),
		)
		self.assertEqual(called, [])
		self.assertFalse(resp_413_local.ok)
		self.assertEqual(resp_413_local.http_status, 413)
		self.assertEqual(resp_413_local.failure_class, transport.FAILURE_PAYLOAD_TOO_LARGE)
		self.assertTrue(resp_413_local.should_split_batch)

	# ------------------------------------------------------------------
	# 8. Exponential Backoff, Bounded Jitter & Retry-After Precedence
	# ------------------------------------------------------------------
	def test_exponential_backoff_jitter_boundaries_and_retry_after(self):
		# Zero-jitter midpoint (rand_fn=0.5 -> factor=1.0) verifies exact exponential progression & 3600s cap
		expected_progression = [
			(1, 30),
			(2, 60),
			(3, 120),
			(4, 240),
			(5, 480),
			(6, 960),
			(7, 1920),
			(8, 3600),
			(15, 3600),
		]
		for attempt, exp_sec in expected_progression:
			got = transport.compute_backoff_seconds(attempt, rand_fn=lambda: 0.5)
			self.assertEqual(got, exp_sec, f"Attempt {attempt} expected {exp_sec}s, got {got}s")

		# Jitter bounds (+/-15%): rand_fn=0.0 -> 0.85x, rand_fn=1.0 -> 1.15x
		low = transport.compute_backoff_seconds(3, jitter_ratio=0.15, rand_fn=lambda: 0.0)
		high = transport.compute_backoff_seconds(3, jitter_ratio=0.15, rand_fn=lambda: 1.0)
		self.assertEqual(low, int(round(120 * 0.85)))   # 102s
		self.assertEqual(high, int(round(120 * 1.15)))  # 138s

		# Slow-hold floor (>=300s) for AUTH_HOLD, TLS_ERROR, REDIRECT_BLOCKED
		for slow_cls in (
			transport.FAILURE_AUTH_HOLD,
			transport.FAILURE_TLS_ERROR,
			transport.FAILURE_REDIRECT_BLOCKED,
		):
			self.assertEqual(
				transport.compute_backoff_seconds(1, failure_class=slow_cls, rand_fn=lambda: 0.0),
				300,
			)

		# Retry-After takes precedence when larger than exponential backoff, still capped at 3600s
		self.assertEqual(
			transport.compute_backoff_seconds(1, retry_after_seconds=180, rand_fn=lambda: 0.5),
			180,
		)
		self.assertEqual(
			transport.compute_backoff_seconds(1, retry_after_seconds=99999, rand_fn=lambda: 0.5),
			3600,
		)

		# compute_next_retry_at deterministic offset
		ref_dt = datetime(2026, 12, 23, 12, 0, 0)
		next_dt = transport.compute_next_retry_at(2, now_dt=ref_dt, rand_fn=lambda: 0.5)
		self.assertEqual(next_dt, ref_dt + timedelta(seconds=60))

	# ------------------------------------------------------------------
	# 9. Malformed Responses, Unexpected Shapes & Secret Redaction
	# ------------------------------------------------------------------
	def test_malformed_responses_and_secret_redaction(self):
		# Test HTML splash page, empty body, JSON list, JSON scalar message, and proxy-rewritten 200 REJECTED
		malformed_bodies = [
			(b"<html><body>502 Maintenance</body></html>", "text/html", transport.FAILURE_MALFORMED_RESPONSE),
			(b"", "application/json", transport.FAILURE_MALFORMED_RESPONSE),
			(b"[1, 2, 3]", "application/json", transport.FAILURE_MALFORMED_RESPONSE),
			(json.dumps({"message": "plain string not dict"}).encode(), "application/json", transport.FAILURE_MALFORMED_RESPONSE),
			(
				json.dumps({"message": {"status": "REJECTED", "error_code": "INVALID_SIGNATURE", "message": f"bad {self.api_secret}"}}).encode(),
				"application/json",
				transport.FAILURE_AUTH_HOLD,
			),
		]

		for raw_body, content_type, exp_cls in malformed_bodies:
			def _bad_handler(_req, _h, rb=raw_body, ct=content_type):
				return 200, {"Content-Type": ct}, rb

			with _ControlledHTTPServer(_bad_handler) as srv:
				cfg = self._make_config(srv.base_url)
				resp = transport.post_signed_json(cfg, transport.ENDPOINT_PING, {"branch_id": self.branch_id})
				self.assertFalse(resp.ok)
				self.assertEqual(resp.failure_class, exp_cls)
				self.assertTrue(resp.retryable)
				self.assertNotIn(self.api_secret, resp.error_message or "")
				self.assertNotIn(self.api_key, resp.error_message or "")

		# Direct secret redaction & TransportConfig __repr__ masking
		cfg_repr = repr(self._make_config("https://erp.jahankodak.com"))
		self.assertNotIn(self.api_key, cfg_repr)
		self.assertNotIn(self.api_secret, cfg_repr)
		self.assertIn("[REDACTED]", cfg_repr)

		noisy = (
			f"Failed POST https://admin:topsecret@erp.jahankodak.com with "
			f"X-Attendance-Key: {self.api_key}, X-Attendance-Signature=deadbeef1234, "
			f"raw_secret={self.api_secret}"
		)
		cleaned = transport.redact_transport_text(noisy, secrets_to_mask=(self.api_key, self.api_secret))
		self.assertNotIn("topsecret", cleaned)
		self.assertNotIn(self.api_key, cleaned)
		self.assertNotIn(self.api_secret, cleaned)
		self.assertNotIn("deadbeef1234", cleaned)

	# ------------------------------------------------------------------
	# 10. ping_cloud() Contract & test_cloud_connection() RBAC + Server Role Guard
	# ------------------------------------------------------------------
	def test_ping_cloud_and_test_cloud_connection_rbac_and_role_guard(self):
		fixed_ts = 1798040000

		def _ping_handler(req: _CapturedRequest, _h):
			body = json.loads(gzip.decompress(req.raw_body).decode("utf-8"))
			return _json_response(
				200,
				{
					"message": {
						"status": "OK",
						"branch_id": body["branch_id"],
						"server_role": constants.SERVER_ROLE_CLOUD,
						"cloud_time_utc_ts": fixed_ts + 4,
						"cloud_site_time": "2026-12-23 19:00:04",
						"clock_skew_seconds": 4,
						"max_batch_events": constants.MAX_BATCH_EVENTS,
					}
				},
			)

		with _ControlledHTTPServer(_ping_handler) as srv:
			# 1. Happy-path ping_cloud() even while enabled=0 (pre-activation verification!)
			self._configure_branch_sync(enabled=0, server_role=constants.SERVER_ROLE_BRANCH, cloud_url=srv.base_url, use_gzip=1)

			sys_user = self._create_user_with_roles("sys", ["System Manager"])
			hr_user = self._create_user_with_roles("hr", ["HR Manager"])
			br_user = self._create_user_with_roles("br", ["Branch Manager"])

			# Guest, HR Manager, and Branch Manager MUST be rejected
			for forbidden_user in ("Guest", hr_user, br_user):
				frappe.set_user(forbidden_user)
				with self.assertRaises(frappe.PermissionError):
					transport.test_cloud_connection()

			# System Manager succeeds on Local Branch (even when enabled=0) and receives zero secrets
			frappe.set_user(sys_user)
			with patch.object(time, "time", return_value=float(fixed_ts)):
				res = transport.test_cloud_connection()

			self.assertTrue(res["ok"], res.get("error_message"))
			self.assertEqual(res["http_status"], 200)
			self.assertEqual(res["branch_id"], self.branch_id)
			self.assertEqual(res["cloud_server_role"], constants.SERVER_ROLE_CLOUD)
			self.assertEqual(res["clock_skew_seconds"], 4)
			self.assertEqual(res["max_batch_events"], constants.MAX_BATCH_EVENTS)
			serialized = json.dumps(res)
			self.assertNotIn(self.api_key, serialized)
			self.assertNotIn(self.api_secret, serialized)
			for forbidden_key in ("api_key", "api_secret", "signature", "headers"):
				self.assertNotIn(forbidden_key, res)

			# Cloud (HQ) server role MUST be rejected by test_cloud_connection()
			frappe.set_user("Administrator")
			self._configure_branch_sync(enabled=1, server_role=constants.SERVER_ROLE_CLOUD, cloud_url=srv.base_url)
			frappe.set_user(sys_user)
			with self.assertRaises(frappe.PermissionError):
				transport.test_cloud_connection()

			# Disabled sync is rejected by load_transport_config(require_enabled=True)
			frappe.set_user("Administrator")
			self._configure_branch_sync(enabled=0, server_role=constants.SERVER_ROLE_BRANCH, cloud_url=srv.base_url)
			with self.assertRaises(transport.TransportConfigError) as dis_ctx:
				transport.load_transport_config(require_enabled=True)
			self.assertEqual(dis_ctx.exception.error_code, "ATTENDANCE_SYNC_DISABLED")

			# Plain http:// non-loopback cloud_url is accepted by default (e.g. http://92.112.180.114 or http://192.168.10.50:8000)
			self._configure_branch_sync(
				enabled=0,
				server_role=constants.SERVER_ROLE_BRANCH,
				cloud_url="http://192.168.10.50:8000",
			)
			cfg_http_default = transport.load_transport_config(require_enabled=False)
			self.assertEqual(cfg_http_default.cloud_url, "http://192.168.10.50:8000")

			# Opt-in enforce_attendance_sync_https=1 still rejects non-loopback http:// in test_cloud_connection()
			frappe.conf[transport.SITE_CONFIG_ENFORCE_HTTPS] = 1
			try:
				frappe.set_user(sys_user)
				with self.assertRaises(frappe.ValidationError):
					transport.test_cloud_connection()
			finally:
				frappe.conf.pop(transport.SITE_CONFIG_ENFORCE_HTTPS, None)

		# Unexpected ping response (wrong branch_id or wrong server_role) fails safely
		def _wrong_ping_handler(_req, _h):
			return _json_response(
				200,
				{
					"message": {
						"status": "OK",
						"branch_id": "DIFFERENT_BRANCH",
						"server_role": constants.SERVER_ROLE_BRANCH,
					}
				},
			)

		with _ControlledHTTPServer(_wrong_ping_handler) as bad_srv:
			cfg = self._make_config(bad_srv.base_url)
			bad_res = transport.ping_cloud(cfg)
			self.assertFalse(bad_res["ok"])
			self.assertEqual(bad_res["failure_class"], transport.FAILURE_MALFORMED_RESPONSE)
			self.assertEqual(bad_res["error_code"], "INVALID_PING_RESPONSE")
