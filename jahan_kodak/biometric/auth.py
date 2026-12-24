# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import frappe
from frappe.utils import cint

from jahan_kodak.biometric.constants import (
	HEADER_API_KEY,
	HEADER_BRANCH,
	HEADER_NONCE,
	HEADER_SIGNATURE,
	HEADER_TIMESTAMP,
	MAX_COMPRESSED_BODY_BYTES,
	MAX_DECOMPRESSED_BODY_BYTES,
	MAX_HEADER_VALUE_LEN,
	SERVER_ROLE_CLOUD,
	canonical_json_bytes,
)


class AttendanceAuthError(Exception):
	"""Structured authentication/authorization failure for attendance sync HTTP requests."""

	def __init__(self, http_status: int, error_code: str, message: str):
		super().__init__(message)
		self.http_status = http_status
		self.error_code = error_code
		self.message = message

	def to_response_dict(self) -> dict[str, Any]:
		return {
			"status": "REJECTED",
			"error_code": self.error_code,
			"message": self.message,
		}


@dataclass(frozen=True)
class SignedAttendanceRequest:
	headers: dict[str, str]
	raw_body: bytes
	payload_hash: str
	timestamp: str
	nonce: str
	content_encoding: str


@dataclass(frozen=True)
class AuthenticatedBranchRequest:
	branch_id: str
	payload: dict[str, Any]
	raw_body_sha256: str
	content_encoding: str
	timestamp: int
	nonce: str


def build_canonical_signing_bytes(
	*,
	method: str,
	endpoint: str,
	branch_id: str,
	api_key: str,
	timestamp: str,
	nonce: str,
	content_encoding: str,
	raw_body: bytes,
) -> bytes:
	"""Single canonical byte-sequence formula shared verbatim by sender and receiver."""
	if not isinstance(raw_body, bytes):
		raise TypeError("raw_body must be bytes.")
	header_block = "\n".join(
		[
			(method or "").strip().upper(),
			(endpoint or "").strip(),
			(branch_id or "").strip(),
			(api_key or "").strip(),
			(timestamp or "").strip(),
			(nonce or "").strip(),
			(content_encoding or "identity").strip().lower(),
			"",
		]
	).encode("utf-8")
	return header_block + raw_body


def compute_hmac_signature(
	*,
	api_secret: str,
	method: str,
	endpoint: str,
	branch_id: str,
	api_key: str,
	timestamp: str,
	nonce: str,
	content_encoding: str,
	raw_body: bytes,
) -> str:
	"""Compute hex HMAC-SHA256 over canonical headers and exact transmitted raw_body bytes."""
	canonical = build_canonical_signing_bytes(
		method=method,
		endpoint=endpoint,
		branch_id=branch_id,
		api_key=api_key,
		timestamp=timestamp,
		nonce=nonce,
		content_encoding=content_encoding,
		raw_body=raw_body,
	)
	return hmac.new(api_secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def sign_request(
	*,
	method: str,
	endpoint: str,
	branch_id: str,
	api_key: str,
	api_secret: str,
	payload: dict[str, Any],
	use_gzip: bool = True,
	timestamp: str | int | None = None,
	nonce: str | None = None,
) -> SignedAttendanceRequest:
	"""Serialize, optionally gzip-compress, and HMAC-SHA256 sign an outbound branch request."""
	json_bytes = canonical_json_bytes(payload)
	if use_gzip:
		raw_body = gzip.compress(json_bytes, compresslevel=6)
		content_encoding = "gzip"
		content_type = "application/octet-stream"
	else:
		raw_body = json_bytes
		content_encoding = "identity"
		content_type = "application/json"

	ts_str = str(int(time.time())) if timestamp is None else str(timestamp).strip()
	nonce_str = (nonce or secrets.token_hex(16)).strip()
	branch_str = (branch_id or "").strip()
	key_str = (api_key or "").strip()

	signature = compute_hmac_signature(
		api_secret=api_secret,
		method=method,
		endpoint=endpoint,
		branch_id=branch_str,
		api_key=key_str,
		timestamp=ts_str,
		nonce=nonce_str,
		content_encoding=content_encoding,
		raw_body=raw_body,
	)

	headers = {
		"Content-Type": content_type,
		"Content-Encoding": content_encoding,
		HEADER_BRANCH: branch_str,
		HEADER_API_KEY: key_str,
		HEADER_TIMESTAMP: ts_str,
		HEADER_NONCE: nonce_str,
		HEADER_SIGNATURE: signature,
	}
	return SignedAttendanceRequest(
		headers=headers,
		raw_body=raw_body,
		payload_hash=hashlib.sha256(json_bytes).hexdigest(),
		timestamp=ts_str,
		nonce=nonce_str,
		content_encoding=content_encoding,
	)


def _get_header_ci(headers: Mapping[str, Any], name: str) -> str:
	target = name.lower()
	for k, v in headers.items():
		if str(k).lower() == target:
			return "" if v is None else str(v).strip()
	return ""


def _read_cloud_branch_credentials(branch_id: str) -> tuple[dict[str, Any] | None, str | None]:
	"""Strictly read-only lookup of branch credentials from existing Cloud Branch Master."""
	if not frappe.db.exists("DocType", "Cloud Branch Master"):
		return None, None

	meta = frappe.db.get_value(
		"Cloud Branch Master",
		branch_id,
		["name", "branch_id", "api_key", "is_active"],
		as_dict=True,
	)
	if not meta:
		return None, None

	try:
		doc = frappe.get_doc("Cloud Branch Master", branch_id)
		secret = doc.get_password("api_secret", raise_exception=False)
	except Exception:
		secret = None
	return meta, secret


def _reserve_nonce(branch_id: str, nonce: str, ttl_seconds: int) -> bool:
	"""Atomically reserve (branch_id, nonce) in site-scoped Redis; returns False if replayed."""
	raw_key = frappe.cache.make_key(f"attendance_sync::nonce::{branch_id}::{nonce}")
	nonce_key = raw_key.decode("utf-8") if isinstance(raw_key, bytes) else str(raw_key)
	return bool(frappe.cache.set(nonce_key, "1", nx=True, ex=max(60, int(ttl_seconds))))


def _decompress_bounded_gzip(raw_body: bytes, max_bytes: int) -> bytes:
	"""Decompress gzip stream while capping output size to defend against zip bombs."""
	try:
		with gzip.GzipFile(fileobj=io.BytesIO(raw_body), mode="rb") as gz:
			data = gz.read(max_bytes + 1)
	except Exception:
		raise AttendanceAuthError(400, "INVALID_GZIP", "Request body is not valid gzip data.")

	if len(data) > max_bytes:
		raise AttendanceAuthError(
			413,
			"DECOMPRESSED_PAYLOAD_TOO_LARGE",
			f"Decompressed payload exceeds {max_bytes} byte limit.",
		)
	return data


def verify_request(
	*,
	method: str,
	endpoint: str,
	headers: Mapping[str, Any],
	raw_body: bytes,
	now_ts: int | None = None,
) -> AuthenticatedBranchRequest:
	"""Verify Cloud role, headers, body limit, timestamp, Cloud Branch Master HMAC, and nonce BEFORE decompressing."""
	if not isinstance(raw_body, bytes):
		raise AttendanceAuthError(400, "INVALID_BODY", "Raw HTTP request body bytes are required.")

	config = frappe.get_single("Attendance Sync Config")
	if not cint(getattr(config, "enabled", 0)):
		raise AttendanceAuthError(403, "ATTENDANCE_SYNC_DISABLED", "Attendance Sync is disabled on this server.")
	if getattr(config, "server_role", "") != SERVER_ROLE_CLOUD:
		raise AttendanceAuthError(403, "NOT_CLOUD_SERVER", "This endpoint is only enabled on Cloud (HQ).")

	branch_id = _get_header_ci(headers, HEADER_BRANCH)
	api_key = _get_header_ci(headers, HEADER_API_KEY)
	timestamp_str = _get_header_ci(headers, HEADER_TIMESTAMP)
	nonce = _get_header_ci(headers, HEADER_NONCE)
	signature = _get_header_ci(headers, HEADER_SIGNATURE)
	content_encoding = (_get_header_ci(headers, "Content-Encoding") or "identity").lower()

	if not (branch_id and api_key and timestamp_str and nonce and signature):
		raise AttendanceAuthError(
			401,
			"MISSING_AUTH_HEADERS",
			"Missing required attendance HMAC authentication headers.",
		)

	for val in (branch_id, api_key, timestamp_str, nonce, signature):
		if len(val) > MAX_HEADER_VALUE_LEN:
			raise AttendanceAuthError(401, "INVALID_AUTH_HEADERS", "Authentication header exceeds max length.")

	if content_encoding not in ("identity", "gzip"):
		raise AttendanceAuthError(
			400,
			"UNSUPPORTED_CONTENT_ENCODING",
			f"Unsupported Content-Encoding '{content_encoding}'.",
		)

	if len(raw_body) > MAX_COMPRESSED_BODY_BYTES:
		raise AttendanceAuthError(
			413,
			"PAYLOAD_TOO_LARGE",
			f"Request payload exceeds {MAX_COMPRESSED_BODY_BYTES} byte limit.",
		)

	try:
		ts_int = int(timestamp_str)
	except ValueError:
		raise AttendanceAuthError(401, "INVALID_TIMESTAMP", "Invalid X-Attendance-Timestamp header.")

	replay_window = max(30, cint(getattr(config, "hmac_replay_window_seconds", 300) or 300))
	ref_now = int(time.time()) if now_ts is None else int(now_ts)
	if abs(ref_now - ts_int) > replay_window:
		raise AttendanceAuthError(
			401,
			"TIMESTAMP_OUT_OF_RANGE",
			"Request timestamp is outside the permitted replay window.",
		)

	branch_meta, api_secret = _read_cloud_branch_credentials(branch_id)
	if not branch_meta or not api_secret:
		raise AttendanceAuthError(401, "UNAUTHORIZED_BRANCH", "Branch is not registered or missing credentials.")

	if cint(branch_meta.get("is_active")) != 1:
		raise AttendanceAuthError(403, "BRANCH_DISABLED", f"Branch '{branch_id}' is disabled in Cloud Branch Master.")

	stored_api_key = (branch_meta.get("api_key") or "").strip()
	if not stored_api_key or not hmac.compare_digest(stored_api_key, api_key):
		raise AttendanceAuthError(401, "INVALID_API_KEY", "Invalid branch API key.")

	expected_sig = compute_hmac_signature(
		api_secret=api_secret,
		method=method,
		endpoint=endpoint,
		branch_id=branch_id,
		api_key=api_key,
		timestamp=timestamp_str,
		nonce=nonce,
		content_encoding=content_encoding,
		raw_body=raw_body,
	)
	if not hmac.compare_digest(expected_sig, signature):
		raise AttendanceAuthError(401, "INVALID_SIGNATURE", "Invalid HMAC-SHA256 signature.")

	# Reserve nonce ONLY after cryptographic signature verification succeeds
	if not _reserve_nonce(branch_id, nonce, ttl_seconds=replay_window + 60):
		raise AttendanceAuthError(401, "REPLAY_DETECTED", "Duplicate request nonce rejected.")

	# Decompress and parse ONLY after full signature, timestamp, and replay verification
	decoded_bytes = (
		_decompress_bounded_gzip(raw_body, MAX_DECOMPRESSED_BODY_BYTES)
		if content_encoding == "gzip"
		else raw_body
	)
	if len(decoded_bytes) > MAX_DECOMPRESSED_BODY_BYTES:
		raise AttendanceAuthError(
			413,
			"DECOMPRESSED_PAYLOAD_TOO_LARGE",
			f"Payload exceeds {MAX_DECOMPRESSED_BODY_BYTES} byte limit.",
		)

	try:
		parsed = json.loads(decoded_bytes.decode("utf-8"))
	except Exception:
		raise AttendanceAuthError(400, "INVALID_JSON", "Request body is not valid UTF-8 JSON.")

	if not isinstance(parsed, dict):
		raise AttendanceAuthError(400, "INVALID_PAYLOAD", "Request payload must be a JSON object.")

	return AuthenticatedBranchRequest(
		branch_id=branch_id,
		payload=parsed,
		raw_body_sha256=hashlib.sha256(raw_body).hexdigest(),
		content_encoding=content_encoding,
		timestamp=ts_int,
		nonce=nonce,
	)


def validate_branch_ownership(
	authenticated_branch_id: str,
	*,
	payload_branch_id: str | None = None,
	device_serial_number: str | None = None,
) -> dict[str, Any] | None:
	"""Enforce that a branch may only submit attendance/devices belonging to itself."""
	auth_bid = (authenticated_branch_id or "").strip()
	if payload_branch_id is not None and (payload_branch_id or "").strip() != auth_bid:
		raise AttendanceAuthError(
			403,
			"BRANCH_MISMATCH",
			f"Payload branch_id '{payload_branch_id}' does not match authenticated branch '{auth_bid}'.",
		)

	if not device_serial_number:
		return None

	sn = device_serial_number.strip()
	device = frappe.db.get_value(
		"Biometric Device",
		{"serial_number": sn},
		["name", "branch", "branch_id", "enabled"],
		as_dict=True,
	)
	if device and (device.get("branch_id") or "").strip() != auth_bid:
		raise AttendanceAuthError(
			403,
			"DEVICE_BRANCH_MISMATCH",
			f"Biometric Device '{sn}' belongs to branch '{device.get('branch_id')}', not '{auth_bid}'.",
		)
	return device
