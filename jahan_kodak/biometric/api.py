# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Authenticated Cloud HQ HTTP API layer for isolated biometric attendance synchronization.

Step 3.3 responsibilities:
- Expose ONLY the four approved Cloud HQ POST endpoints:
  1. ``ping``
  2. ``receive_attendance_batch``
  3. ``push_direct_attendance``
  4. ``sync_device_watermark``
- Reuse Phase 1 ``auth.verify_request()`` & ``auth.validate_branch_ownership()``,
  Step 3.1 ``transport`` path/loopback/TLS constants & policies, and Step 3.2
  ``inbox`` / ``watermark`` services without duplicating business or locking logic.
- Enforce D1 (preserve punches from unregistered devices of authenticated active
  branches; reject cross-branch devices), D3 (HTTPS required for non-loopback
  requests unless explicit site-level override is enabled), strict Content-Type /
  Content-Encoding validation, canonical path binding, and zero secret/traceback
  leakage in HTTP responses.
- Never modify ``Shift Type.last_sync_of_checkin`` (Phase 4 only).
"""

from __future__ import annotations

import ipaddress
import time
from datetime import timedelta
from typing import Any

import frappe
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.auth import (
	AttendanceAuthError,
	AuthenticatedBranchRequest,
	validate_branch_ownership,
	verify_request,
)
from jahan_kodak.biometric.constants import (
	MAX_BATCH_EVENTS,
	SERVER_ROLE_CLOUD,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.inbox import (
	DELIVERY_MODE_INBOX_OUTBOX,
	capture_and_process_direct_batch,
	ingest_inbox_batch,
)
from jahan_kodak.biometric.locks import make_site_lock_key
from jahan_kodak.biometric.transport import (
	ENDPOINT_PING,
	ENDPOINT_PUSH_DIRECT,
	ENDPOINT_RECEIVE_BATCH,
	ENDPOINT_SYNC_WATERMARK,
	is_https_enforcement_enabled,
	is_insecure_http_override_enabled,
	is_loopback_host,
)
from jahan_kodak.biometric.watermark import apply_cloud_device_watermarks

MAX_WATERMARK_DEVICES_PER_REQUEST = 50
MAX_WATERMARK_FUTURE_DRIFT = timedelta(hours=24)

# Optional site_config.json list of exact IP addresses or strict CIDR networks
# belonging to trusted TLS-terminating reverse proxies (used when enforce_attendance_sync_https=1).
SITE_CONFIG_TRUSTED_PROXIES = "attendance_sync_trusted_proxies"

_VALID_FORWARDED_PROTOS = frozenset({"https", "http"})
# Forwarding headers that Gunicorn (secure_scheme_headers), Werkzeug ProxyFix, or
# upstream proxies can use to promote wsgi.url_scheme from "http" to "https".
_SCHEME_PROMOTION_HEADERS = (
	"X-Forwarded-Proto",
	"X-Forwarded-Protocol",
	"X-Forwarded-Ssl",
	"Front-End-Https",
	"Forwarded",
)

_ALLOWED_IDENTITY_CONTENT_TYPES = frozenset({"application/json"})
_ALLOWED_GZIP_CONTENT_TYPES = frozenset({"application/octet-stream", "application/json"})

_WATERMARK_DATETIME_FIELDS = (
	"confirmed_sync_watermark",
	"last_pulled_punch_time",
	"last_device_time",
	"last_heartbeat_at",
	"last_successful_pull_at",
	"oldest_unsynced_punch_time",
)


def _set_http_status(status_code: int) -> None:
	frappe.local.response["http_status_code"] = int(status_code)


def _reject_response(http_status: int, error_code: str, message: str) -> dict[str, Any]:
	_set_http_status(http_status)
	return {
		"status": "REJECTED",
		"error_code": str(error_code).strip().upper(),
		"message": redact_sensitive_text(message, max_length=400),
	}


def _load_trusted_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
	"""Parse site-level ``attendance_sync_trusted_proxies`` into strict IP/CIDR networks (fail-closed)."""
	conf = getattr(frappe, "conf", None) or {}
	raw_proxies = conf.get(SITE_CONFIG_TRUSTED_PROXIES)
	if raw_proxies is None:
		return ()
	if not isinstance(raw_proxies, (list, tuple)):
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Invalid attendance_sync_trusted_proxies configuration; rejecting request fail-closed.",
		)

	networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
	for entry in raw_proxies:
		if not isinstance(entry, str):
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Invalid attendance_sync_trusted_proxies entry; expected IP address or CIDR string.",
			)
		token = entry.strip()
		if not token:
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Empty entry in attendance_sync_trusted_proxies configuration.",
			)
		try:
			net = ipaddress.ip_network(token, strict=True)
		except ValueError:
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Malformed IP or CIDR entry in attendance_sync_trusted_proxies configuration.",
			)
		# Reject catch-all wildcard networks (0.0.0.0/0, ::/0) that would trust the entire internet.
		if net.prefixlen == 0:
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Wildcard CIDR networks are not permitted in attendance_sync_trusted_proxies.",
			)
		if (
			isinstance(net, ipaddress.IPv6Network)
			and net.prefixlen == 128
			and net.network_address.ipv4_mapped is not None
		):
			net = ipaddress.ip_network(net.network_address.ipv4_mapped, strict=True)
		networks.append(net)

	return tuple(networks)


def _parse_peer_ip(raw_peer: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
	"""Strictly parse the actual TCP peer IP address using Python ``ipaddress`` (fail-closed)."""
	if not isinstance(raw_peer, str):
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Unable to verify a valid TCP peer address for transport security enforcement.",
		)
	token = raw_peer.strip()
	if not token or "," in token or "%" in token or any(ch.isspace() for ch in token):
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Malformed TCP peer address; rejecting request fail-closed.",
		)
	try:
		parsed_ip = ipaddress.ip_address(token)
	except ValueError:
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Malformed TCP peer address; rejecting request fail-closed.",
		)
	if isinstance(parsed_ip, ipaddress.IPv6Address) and parsed_ip.ipv4_mapped is not None:
		return parsed_ip.ipv4_mapped
	return parsed_ip


def _get_header_values(headers: Any, header_name: str) -> list[str]:
	"""Return all values for ``header_name`` case-insensitively without splitting or coalescing."""
	if headers is None:
		return []
	if hasattr(headers, "getlist"):
		return [str(v) for v in headers.getlist(header_name)]
	target = header_name.lower()
	values: list[str] = []
	if hasattr(headers, "items"):
		for key, val in headers.items():
			if str(key).lower() == target and val is not None:
				values.append(str(val))
	return values


def _has_any_scheme_promotion_header(headers: Any) -> bool:
	"""Return True if any WSGI/proxy scheme-promotion header is present on the request."""
	return any(_get_header_values(headers, hdr) for hdr in _SCHEME_PROMOTION_HEADERS)


def _parse_trusted_forwarded_proto(headers: Any) -> str | None:
	"""Validate ``X-Forwarded-Proto`` from an explicitly trusted proxy (single exact https/http only)."""
	values = _get_header_values(headers, "X-Forwarded-Proto")
	if not values:
		return None
	if len(values) != 1:
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Multiple X-Forwarded-Proto headers are not permitted.",
		)
	raw_val = values[0]
	if "," in raw_val:
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Multiple or comma-separated X-Forwarded-Proto values are not permitted.",
		)
	normalized = raw_val.strip().lower()
	if normalized not in _VALID_FORWARDED_PROTOS:
		raise AttendanceAuthError(
			403,
			"INSECURE_TRANSPORT_REQUIRED",
			"Malformed X-Forwarded-Proto header value.",
		)
	return normalized


def _extract_request_hostname(request: Any, *, raw_host_override: str | None = None) -> str:
	"""Extract and validate host without port for IPv4, bracketed IPv6 ([::1]:8000), and DNS names."""
	raw_source = raw_host_override if raw_host_override is not None else getattr(request, "host", None)
	if not isinstance(raw_source, str):
		return ""
	raw_host = raw_source.strip()
	if not raw_host or any(ch.isspace() or ord(ch) < 32 or ch in "/\\@" for ch in raw_host):
		return ""

	if raw_host.startswith("["):
		end_bracket = raw_host.find("]")
		if end_bracket <= 1:
			return ""
		host_part = raw_host[1:end_bracket].strip()
		remainder = raw_host[end_bracket + 1 :]
		if remainder:
			if not remainder.startswith(":"):
				return ""
			port_str = remainder[1:]
			if not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
				return ""
		try:
			ipaddress.ip_address(host_part)
		except ValueError:
			return ""
		return host_part.lower()

	colon_count = raw_host.count(":")
	if colon_count == 1:
		host_part, port_str = raw_host.split(":", 1)
		if not host_part or not port_str.isdigit() or not (1 <= int(port_str) <= 65535):
			return ""
		return host_part.strip().lower()
	if colon_count > 1:
		# Unbracketed bare IPv6 literal without port (e.g. '::1').
		try:
			ipaddress.ip_address(raw_host)
		except ValueError:
			return ""
		return raw_host.lower()

	return raw_host.lower()


def _validate_transport_security_and_media_type(request: Any) -> None:
	"""Validate HTTP/HTTPS transport scheme, optional strict HTTPS mode, and strict media-type pairing.

	Default policy:
	- Accepts both ``http`` and ``https`` requests from any Local Branch server (IP, domain,
	  loopback, or reverse proxy) while always validating a genuine ``http``/``https`` scheme
	  and strict Content-Encoding / Content-Type pairing (HMAC-SHA256 + replay protection
	  remains mandatory on every request).
	- Optional opt-in HTTPS-only hardening: when ``enforce_attendance_sync_https = 1`` is set
	  in ``site_config.json`` (and ``allow_insecure_attendance_sync_http`` is not 1), enforces
	  strict HTTPS + ``attendance_sync_trusted_proxies`` allowlist + ProxyFix/Gunicorn anti-spoofing
	  + dual-check loopback exemption.
	"""
	headers = getattr(request, "headers", None) or {}
	environ = getattr(request, "environ", None)
	if not isinstance(environ, dict):
		environ = {}

	proxy_fix_orig = environ.get("werkzeug.proxy_fix.orig")
	has_proxy_fix = isinstance(proxy_fix_orig, dict)

	if not is_https_enforcement_enabled():
		# Default dual-protocol mode: allow both http and https while still rejecting missing/invalid schemes.
		if has_proxy_fix:
			raw_scheme_val = proxy_fix_orig.get("wsgi.url_scheme")
		else:
			raw_scheme_val = environ.get("wsgi.url_scheme") if environ else getattr(request, "scheme", None)
		raw_wsgi_scheme = raw_scheme_val.strip().lower() if isinstance(raw_scheme_val, str) else ""
		if raw_wsgi_scheme not in _VALID_FORWARDED_PROTOS:
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Unable to verify a valid HTTP or HTTPS transport scheme for this biometric attendance request.",
			)
	else:
		# Strict opt-in HTTPS-only mode (enforce_attendance_sync_https = 1):
		# Step 1: Parse and validate site-level trusted proxy allowlist (fail-closed on bad config).
		trusted_proxy_networks = _load_trusted_proxy_networks()

		# Step 2: Recover the true TCP peer IP and pre-ProxyFix WSGI scheme.
		if has_proxy_fix:
			raw_peer = proxy_fix_orig.get("REMOTE_ADDR")
			raw_scheme_val = proxy_fix_orig.get("wsgi.url_scheme")
			is_proxy_protocol = False
		else:
			if environ.get("PROXY_ADDR"):
				raw_peer = environ.get("PROXY_ADDR")
				is_proxy_protocol = True
			else:
				raw_peer = environ.get("REMOTE_ADDR") if environ else getattr(request, "remote_addr", None)
				is_proxy_protocol = False
			# When a WSGI environ dict is present, read wsgi.url_scheme directly without falling back
			# to Werkzeug's Request.scheme (which silently defaults missing wsgi.url_scheme to "http").
			raw_scheme_val = environ.get("wsgi.url_scheme") if environ else getattr(request, "scheme", None)

		peer_ip = _parse_peer_ip(raw_peer)
		raw_wsgi_scheme = raw_scheme_val.strip().lower() if isinstance(raw_scheme_val, str) else ""

		peer_is_trusted_proxy = any(
			peer_ip.version == net.version and peer_ip in net
			for net in trusted_proxy_networks
		)

		# Step 3: Resolve effective transport scheme with fail-closed proxy & WSGI trust checks.
		proxied_via_trusted_header = False
		if peer_is_trusted_proxy:
			trusted_proto = _parse_trusted_forwarded_proto(headers)
			if trusted_proto is not None:
				effective_scheme = trusted_proto
				proxied_via_trusted_header = True
			elif raw_wsgi_scheme == "https" and _has_any_scheme_promotion_header(headers):
				effective_scheme = ""
			else:
				effective_scheme = raw_wsgi_scheme
		else:
			if raw_wsgi_scheme == "https" and _has_any_scheme_promotion_header(headers):
				effective_scheme = ""
			else:
				effective_scheme = raw_wsgi_scheme

		# Step 4: Extract validated request hostname (using pre-ProxyFix Host for untrusted peers).
		if has_proxy_fix and not peer_is_trusted_proxy:
			hostname = _extract_request_hostname(request, raw_host_override=proxy_fix_orig.get("HTTP_HOST"))
		else:
			hostname = _extract_request_hostname(request)

		# Step 5: Enforce fail-closed HTTPS requirement, dual-check loopback exemption, and explicit override.
		if effective_scheme == "https":
			pass
		elif effective_scheme == "http":
			is_genuine_loopback = (
				not proxied_via_trusted_header
				and not is_proxy_protocol
				and bool(peer_ip.is_loopback)
				and is_loopback_host(hostname)
			)
			if not is_genuine_loopback and not is_insecure_http_override_enabled():
				raise AttendanceAuthError(
					403,
					"INSECURE_TRANSPORT_REQUIRED",
					"HTTPS is required for non-loopback biometric attendance synchronization requests.",
				)
		else:
			raise AttendanceAuthError(
				403,
				"INSECURE_TRANSPORT_REQUIRED",
				"Unable to verify a valid HTTPS transport scheme for this biometric attendance request.",
			)

	content_encoding = (headers.get("Content-Encoding") or "identity").strip().lower()
	if content_encoding not in ("identity", "gzip"):
		raise AttendanceAuthError(
			400,
			"UNSUPPORTED_CONTENT_ENCODING",
			f"Unsupported Content-Encoding '{content_encoding}'.",
		)

	raw_ct = (headers.get("Content-Type") or "").strip()
	media_type = raw_ct.split(";", 1)[0].strip().lower()
	allowed_cts = _ALLOWED_GZIP_CONTENT_TYPES if content_encoding == "gzip" else _ALLOWED_IDENTITY_CONTENT_TYPES
	if media_type not in allowed_cts:
		raise AttendanceAuthError(
			415,
			"UNSUPPORTED_MEDIA_TYPE",
			f"Unsupported Content-Type '{media_type or '<missing>'}' for Content-Encoding '{content_encoding}'.",
		)


def _authenticate_cloud_request(expected_endpoint: str) -> AuthenticatedBranchRequest:
	"""Verify HTTP method, D3 scheme, media type, canonical path, HMAC, replay, and top-level branch_id."""
	request = getattr(frappe.local, "request", None)
	if request is None:
		raise AttendanceAuthError(400, "MISSING_HTTP_REQUEST", "HTTP request context is required.")

	method = (getattr(request, "method", "") or "").strip().upper()
	if method != "POST":
		raise AttendanceAuthError(405, "METHOD_NOT_ALLOWED", "Only HTTP POST is permitted.")

	actual_path = (getattr(request, "path", "") or "").strip()
	normalized_path = actual_path.rstrip("/") if len(actual_path) > 1 else actual_path
	if normalized_path != expected_endpoint:
		raise AttendanceAuthError(
			400,
			"ENDPOINT_PATH_MISMATCH",
			"Request path does not match the canonical attendance sync endpoint.",
		)

	_validate_transport_security_and_media_type(request)

	raw_body = request.get_data(cache=True, as_text=False)
	if not isinstance(raw_body, bytes):
		raw_body = bytes(raw_body)

	auth_req = verify_request(
		method=method,
		endpoint=normalized_path,
		headers=request.headers,
		raw_body=raw_body,
	)

	# Enforce mandatory top-level branch_id matching the authenticated Cloud Branch Master.
	payload_branch_id = auth_req.payload.get("branch_id")
	if not isinstance(payload_branch_id, str) or not payload_branch_id.strip():
		raise AttendanceAuthError(
			400,
			"MISSING_BRANCH_ID",
			"Payload must include a non-empty branch_id matching the authenticated branch.",
		)
	validate_branch_ownership(auth_req.branch_id, payload_branch_id=payload_branch_id.strip())
	return auth_req


def _validate_events_batch(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
	"""Validate bounded batch structure (1..MAX_BATCH_EVENTS) and optional batch_id."""
	events = payload.get("events")
	if not isinstance(events, list) or not events:
		raise AttendanceAuthError(
			400,
			"INVALID_BATCH_EVENTS",
			"Payload must contain a non-empty 'events' list.",
		)
	if len(events) > MAX_BATCH_EVENTS:
		raise AttendanceAuthError(
			400,
			"BATCH_TOO_LARGE",
			f"Batch contains {len(events)} events, exceeding maximum allowed limit of {MAX_BATCH_EVENTS}.",
		)

	raw_batch_id = payload.get("batch_id")
	if raw_batch_id is None or raw_batch_id == "":
		batch_id = None
	elif isinstance(raw_batch_id, str) and len(raw_batch_id.strip()) <= 140:
		batch_id = raw_batch_id.strip()
	else:
		raise AttendanceAuthError(400, "INVALID_BATCH_ID", "batch_id must be a string up to 140 characters.")

	return events, batch_id


def _handle_unexpected_api_error(endpoint_label: str, exc: Exception) -> dict[str, Any]:
	"""Roll back any uncommitted work, log redacted diagnostics internally, and return safe HTTP 500."""
	try:
		frappe.db.rollback()
	except Exception:
		pass

	safe_err = redact_sensitive_text(f"{exc.__class__.__name__}: {exc}", max_length=1000)
	try:
		frappe.log_error(
			title=f"Biometric Cloud API Error ({endpoint_label})",
			message=safe_err,
		)
	except Exception:
		pass

	return _reject_response(
		500,
		"INTERNAL_SERVER_ERROR",
		"Internal attendance synchronization error on Cloud HQ.",
	)


# ----------------------------------------------------------------------
# Endpoint 1: Authenticated Branch Connectivity & Clock-Skew Ping
# ----------------------------------------------------------------------
@frappe.whitelist(allow_guest=True, methods=["POST"])
def ping() -> dict[str, Any]:
	"""Authenticated Cloud HQ health & clock-skew endpoint for Step 3.1 ``transport.ping_cloud()``."""
	try:
		auth_req = _authenticate_cloud_request(ENDPOINT_PING)

		cloud_utc_ts = int(time.time())
		branch_ts_raw = auth_req.payload.get("branch_time_utc_ts")
		clock_skew: int | None = None
		if branch_ts_raw is not None:
			if isinstance(branch_ts_raw, bool) or not isinstance(branch_ts_raw, (int, float)):
				return _reject_response(
					400,
					"INVALID_PAYLOAD",
					"branch_time_utc_ts must be an integer Unix timestamp.",
				)
			clock_skew = cloud_utc_ts - int(branch_ts_raw)

		_set_http_status(200)
		return {
			"status": "OK",
			"branch_id": auth_req.branch_id,
			"server_role": SERVER_ROLE_CLOUD,
			"cloud_time_utc_ts": cloud_utc_ts,
			"cloud_site_time": format_punch_time(now_datetime()),
			"clock_skew_seconds": clock_skew,
			"max_batch_events": MAX_BATCH_EVENTS,
		}
	except AttendanceAuthError as exc:
		return _reject_response(exc.http_status, exc.error_code, exc.message)
	except Exception as exc:
		return _handle_unexpected_api_error("ping", exc)


# ----------------------------------------------------------------------
# Endpoint 2: Mode B — Durable Attendance Sync Inbox Batch Ingestion
# ----------------------------------------------------------------------
@frappe.whitelist(allow_guest=True, methods=["POST"])
def receive_attendance_batch() -> dict[str, Any]:
	"""Authenticate and durably ingest 1..250 branch punches into Cloud ``Attendance Sync Inbox``."""
	try:
		auth_req = _authenticate_cloud_request(ENDPOINT_RECEIVE_BATCH)
		events, batch_id = _validate_events_batch(auth_req.payload)

		batch_res = ingest_inbox_batch(
			auth_req.branch_id,
			events,
			batch_id=batch_id,
			delivery_mode=DELIVERY_MODE_INBOX_OUTBOX,
			record_run_log=True,
		)
		frappe.db.commit()

		# Trigger near-immediate background Inbox processing when new rows were durably captured.
		if cint(batch_res.get("accepted")) > 0:
			try:
				frappe.enqueue(
					"jahan_kodak.biometric.inbox.process_inbox_batch",
					queue="default",
					timeout=300,
					job_id=make_site_lock_key("cloud_inbox_process_now"),
					deduplicate=True,
					enqueue_after_commit=False,
				)
			except Exception as enqueue_exc:
				# Non-fatal: Inbox rows are already durably committed and scheduled worker will process them.
				frappe.log_error(
					title="Biometric Cloud Inbox Enqueue Warning",
					message=redact_sensitive_text(str(enqueue_exc), max_length=500),
				)

		accepted = cint(batch_res.get("accepted"))
		duplicates = cint(batch_res.get("duplicates"))
		rejected = cint(batch_res.get("rejected"))
		retryable_errors = cint(batch_res.get("retryable_errors"))

		# Never return false success when every event failed durable capture.
		if retryable_errors == len(events) and accepted == 0 and duplicates == 0:
			_set_http_status(503)
			batch_res["status"] = "FAILED"
			batch_res["error_code"] = "INBOX_INGEST_FAILED"
			batch_res["message"] = "Cloud HQ could not durably store any event in the batch; retry safely."
			return batch_res

		_set_http_status(200)
		batch_res["status"] = "PARTIAL" if (rejected > 0 or retryable_errors > 0) else "OK"
		return batch_res
	except AttendanceAuthError as exc:
		return _reject_response(exc.http_status, exc.error_code, exc.message)
	except Exception as exc:
		return _handle_unexpected_api_error("receive_attendance_batch", exc)


# ----------------------------------------------------------------------
# Endpoint 3: Mode A — Two-Phase Direct Push Capture & Synchronous Processing
# ----------------------------------------------------------------------
@frappe.whitelist(allow_guest=True, methods=["POST"])
def push_direct_attendance() -> dict[str, Any]:
	"""Authenticate, durably capture (TX #1), and synchronously process (TX #2) 1..250 branch punches."""
	try:
		auth_req = _authenticate_cloud_request(ENDPOINT_PUSH_DIRECT)
		events, batch_id = _validate_events_batch(auth_req.payload)

		direct_res = capture_and_process_direct_batch(
			auth_req.branch_id,
			events,
			batch_id=batch_id,
			record_run_log=True,
		)
		frappe.db.commit()

		processed = cint(direct_res.get("processed"))
		business_exceptions = cint(direct_res.get("business_exceptions"))
		accepted_queued = cint(direct_res.get("accepted_queued"))
		rejected = cint(direct_res.get("rejected"))
		retryable_errors = cint(direct_res.get("retryable_errors"))

		# Never return false HTTP 200 success when zero events were durably captured or processed.
		if retryable_errors == len(events) and processed == 0 and business_exceptions == 0 and accepted_queued == 0:
			_set_http_status(503)
			direct_res["status"] = "FAILED"
			direct_res["error_code"] = "DIRECT_CAPTURE_FAILED"
			direct_res["message"] = "Cloud HQ could not durably capture any punch in the direct push batch; retry safely."
			return direct_res

		_set_http_status(200)
		if rejected > 0 or retryable_errors > 0 or accepted_queued > 0:
			direct_res["status"] = "PARTIAL"
		else:
			direct_res["status"] = "OK"
		return direct_res
	except AttendanceAuthError as exc:
		return _reject_response(exc.http_status, exc.error_code, exc.message)
	except Exception as exc:
		return _handle_unexpected_api_error("push_direct_attendance", exc)


# ----------------------------------------------------------------------
# Endpoint 4: Dual-Guarded Device Telemetry & Confirmed Watermark Sync
# ----------------------------------------------------------------------
def _validate_watermark_devices_payload(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None, str | None]:
	"""Validate watermark report payload structure and reject malformed or far-future timestamps."""
	devices = payload.get("devices")
	if not isinstance(devices, list) or not devices:
		raise AttendanceAuthError(
			400,
			"INVALID_WATERMARK_PAYLOAD",
			"Payload must contain a non-empty 'devices' list.",
		)
	if len(devices) > MAX_WATERMARK_DEVICES_PER_REQUEST:
		raise AttendanceAuthError(
			400,
			"TOO_MANY_DEVICES",
			f"Watermark report contains {len(devices)} devices, exceeding limit of {MAX_WATERMARK_DEVICES_PER_REQUEST}.",
		)

	max_future_dt = normalize_punch_time(now_datetime()) + MAX_WATERMARK_FUTURE_DRIFT

	reported_at_raw = payload.get("reported_at")
	reported_at_norm: str | None = None
	if reported_at_raw is not None and reported_at_raw != "":
		try:
			reported_dt = normalize_punch_time(reported_at_raw)
		except Exception:
			raise AttendanceAuthError(400, "INVALID_WATERMARK_TIMESTAMP", "Invalid reported_at timestamp.")
		if reported_dt > max_future_dt:
			raise AttendanceAuthError(
				400,
				"INVALID_WATERMARK_TIMESTAMP",
				"reported_at timestamp exceeds maximum permitted future drift (+24h).",
			)
		reported_at_norm = format_punch_time(reported_dt)

	for idx, item in enumerate(devices):
		if not isinstance(item, dict):
			raise AttendanceAuthError(
				400,
				"INVALID_WATERMARK_PAYLOAD",
				f"devices[{idx}] must be a JSON object.",
			)
		sn = item.get("serial_number")
		if not isinstance(sn, str) or not sn.strip():
			raise AttendanceAuthError(
				400,
				"MISSING_SERIAL_NUMBER",
				f"devices[{idx}] requires a non-empty serial_number.",
			)
		for dt_field in _WATERMARK_DATETIME_FIELDS:
			val = item.get(dt_field)
			if val is None or val == "":
				continue
			try:
				parsed_dt = normalize_punch_time(val)
			except Exception:
				raise AttendanceAuthError(
					400,
					"INVALID_WATERMARK_TIMESTAMP",
					f"devices[{idx}].{dt_field} is not a valid datetime.",
				)
			if dt_field == "confirmed_sync_watermark" and parsed_dt > max_future_dt:
				raise AttendanceAuthError(
					400,
					"INVALID_WATERMARK_TIMESTAMP",
					f"devices[{idx}].confirmed_sync_watermark exceeds maximum permitted future drift (+24h).",
				)

	delivery_mode = payload.get("delivery_mode")
	if delivery_mode is not None and not isinstance(delivery_mode, str):
		raise AttendanceAuthError(400, "INVALID_WATERMARK_PAYLOAD", "delivery_mode must be a string.")

	return devices, delivery_mode, reported_at_norm


@frappe.whitelist(allow_guest=True, methods=["POST"])
def sync_device_watermark() -> dict[str, Any]:
	"""Authenticate and apply Branch telemetry & dual-guarded Cloud device watermarks."""
	try:
		auth_req = _authenticate_cloud_request(ENDPOINT_SYNC_WATERMARK)
		devices, delivery_mode, reported_at = _validate_watermark_devices_payload(auth_req.payload)

		wm_res = apply_cloud_device_watermarks(
			auth_req.branch_id,
			devices,
			delivery_mode=delivery_mode,
			reported_at=reported_at,
		)
		frappe.db.commit()

		updated = cint(wm_res.get("updated"))
		unregistered = cint(wm_res.get("unregistered"))
		rejected = cint(wm_res.get("rejected"))

		# If every single device belonged to another branch, return explicit HTTP 403 rejection.
		if rejected == len(devices) and updated == 0 and unregistered == 0:
			_set_http_status(403)
			wm_res["status"] = "REJECTED"
			wm_res["error_code"] = "DEVICE_BRANCH_MISMATCH"
			wm_res["message"] = "All submitted devices failed branch ownership validation."
			return wm_res

		_set_http_status(200)
		wm_res["status"] = "PARTIAL" if (rejected > 0 or unregistered > 0) else "OK"
		return wm_res
	except AttendanceAuthError as exc:
		return _reject_response(exc.http_status, exc.error_code, exc.message)
	except Exception as exc:
		return _handle_unexpected_api_error("sync_device_watermark", exc)
