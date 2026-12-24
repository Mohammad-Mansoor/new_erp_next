# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Branch-to-Cloud signed HTTP transport foundation for isolated biometric attendance sync.

Step 3.1 responsibilities:
- Reuse Phase 1 ``auth.sign_request()`` canonical HMAC-SHA256 signing over exact
  transmitted HTTP bytes (both ``gzip`` and ``identity``).
- Generate a fresh timestamp, CSPRNG nonce, and HMAC signature for every single
  HTTP request; disable urllib3 auto-retries (``max_retries=0``) so a nonce is
  never replayed on wire retry.
- Enforce strict HTTPS for all non-loopback hosts, explicitly permitting IPv4
  (``127.0.0.0/8``), IPv6 (``::1``), and ``localhost`` loopback addresses, with
  non-loopback HTTP permitted only via explicit site-level config override
  (``allow_insecure_attendance_sync_http = 1``).
- Enforce TLS verification (``verify=True``) and block HTTP redirects
  (``allow_redirects=False``) to prevent SSRF and authentication header leakage.
- Provide deterministic failure classification, exponential backoff with bounded
  jitter, RFC 9110 ``Retry-After`` parsing, secret redaction, ``ping_cloud()``,
  and the System Manager ``test_cloud_connection()`` operation.

Architectural boundaries:
- Local Branch outbound transport only; never implements Cloud endpoints,
  Outbox/Direct Push queues, Inbox workers, watermarks, retention, or schedulers.
- Uses zero ``jk_sync`` components and never mutates Phase 1/Phase 2 modules.
"""

from __future__ import annotations

import ipaddress
import json
import random
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import frappe
import requests
from frappe import _
from frappe.utils import cint, now_datetime
from requests.adapters import HTTPAdapter

from jahan_kodak.biometric.auth import SignedAttendanceRequest, sign_request
from jahan_kodak.biometric.constants import (
	MAX_COMPRESSED_BODY_BYTES,
	MAX_DECOMPRESSED_BODY_BYTES,
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	canonical_json_bytes,
	redact_sensitive_text,
)

# Canonical Cloud HQ endpoint paths (implemented in Step 3.3 api.py).
ENDPOINT_PING = "/api/method/jahan_kodak.biometric.api.ping"
ENDPOINT_RECEIVE_BATCH = "/api/method/jahan_kodak.biometric.api.receive_attendance_batch"
ENDPOINT_PUSH_DIRECT = "/api/method/jahan_kodak.biometric.api.push_direct_attendance"
ENDPOINT_SYNC_WATERMARK = "/api/method/jahan_kodak.biometric.api.sync_device_watermark"

# Optional site_config.json keys for transport scheme policy.
# By default BOTH http:// and https:// are permitted for Branch-to-Cloud sync.
# Set ``enforce_attendance_sync_https: 1`` in site_config.json to opt into strict HTTPS-only mode.
SITE_CONFIG_ENFORCE_HTTPS = "enforce_attendance_sync_https"
SITE_CONFIG_ALLOW_INSECURE_HTTP = "allow_insecure_attendance_sync_http"

DEFAULT_HTTP_TIMEOUT_SECONDS = 30
MIN_HTTP_TIMEOUT_SECONDS = 5
MAX_HTTP_TIMEOUT_SECONDS = 120
MAX_CONNECT_TIMEOUT_SECONDS = 10

BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600
BACKOFF_SLOW_FLOOR_SECONDS = 300
DEFAULT_JITTER_RATIO = 0.15

# Structured transport / HTTP failure classifications.
FAILURE_NONE = "NONE"
FAILURE_TRANSIENT_NETWORK = "TRANSIENT_NETWORK"
FAILURE_TLS_ERROR = "TLS_ERROR"
FAILURE_REDIRECT_BLOCKED = "REDIRECT_BLOCKED"
FAILURE_PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
FAILURE_RATE_LIMITED = "RATE_LIMITED"
FAILURE_SERVER_ERROR = "SERVER_ERROR"
FAILURE_CLOCK_OR_REPLAY = "CLOCK_OR_REPLAY"
FAILURE_AUTH_HOLD = "AUTH_HOLD"
FAILURE_CLIENT_REJECTED = "CLIENT_REJECTED"
FAILURE_MALFORMED_RESPONSE = "MALFORMED_RESPONSE"

RETRYABLE_FAILURE_CLASSES = frozenset(
	{
		FAILURE_TRANSIENT_NETWORK,
		FAILURE_TLS_ERROR,
		FAILURE_REDIRECT_BLOCKED,
		FAILURE_RATE_LIMITED,
		FAILURE_SERVER_ERROR,
		FAILURE_CLOCK_OR_REPLAY,
		FAILURE_AUTH_HOLD,
		FAILURE_MALFORMED_RESPONSE,
	}
)

SLOW_BACKOFF_FAILURE_CLASSES = frozenset(
	{
		FAILURE_AUTH_HOLD,
		FAILURE_TLS_ERROR,
		FAILURE_REDIRECT_BLOCKED,
	}
)

_CLOCK_OR_REPLAY_ERROR_CODES = frozenset({"TIMESTAMP_OUT_OF_RANGE", "REPLAY_DETECTED"})
_URL_USERINFO_RE = re.compile(r"(https?://)([^/@\s]+@)", re.IGNORECASE)
_FORBIDDEN_ENDPOINT_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s?#\\]")

USER_AGENT = "JahanKodak-BiometricSync/3.1"


class TransportError(Exception):
	"""Base exception for Branch-to-Cloud transport configuration and security checks."""

	def __init__(self, error_code: str, message: str):
		super().__init__(message)
		self.error_code = error_code
		self.message = message


class TransportSecurityError(TransportError):
	"""Raised when Cloud URL or transport parameters violate security boundaries."""


class TransportConfigError(TransportError):
	"""Raised when Attendance Sync Config is invalid or incomplete for transport."""


@dataclass(frozen=True)
class TransportConfig:
	"""Validated, immutable outbound transport settings for a Local Branch server."""

	cloud_url: str
	branch_id: str
	api_key: str
	api_secret: str
	use_gzip: bool = True
	http_timeout_seconds: int = DEFAULT_HTTP_TIMEOUT_SECONDS
	connect_timeout_seconds: int = MAX_CONNECT_TIMEOUT_SECONDS
	max_retry_attempts: int = 10
	verify_tls: bool | str = True
	allow_insecure_http: bool = True

	def __repr__(self) -> str:
		return (
			f"TransportConfig(cloud_url={self.cloud_url!r}, branch_id={self.branch_id!r}, "
			f"api_key='[REDACTED]', api_secret='[REDACTED]', use_gzip={self.use_gzip!r}, "
			f"http_timeout_seconds={self.http_timeout_seconds!r}, "
			f"connect_timeout_seconds={self.connect_timeout_seconds!r}, "
			f"verify_tls={bool(self.verify_tls)!r})"
		)


@dataclass(frozen=True)
class TransportResponse:
	"""Structured, secret-free outcome of a single signed HTTP POST to Cloud HQ."""

	ok: bool
	http_status: int
	failure_class: str
	error_code: str | None = None
	error_message: str | None = None
	retryable: bool = False
	should_split_batch: bool = False
	retry_after_seconds: int | None = None
	data: dict[str, Any] | None = None
	latency_ms: int = 0
	request_timestamp: str = ""
	request_nonce: str = ""
	content_encoding: str = "identity"
	payload_hash: str = ""
	request_bytes: int = 0

	def to_safe_dict(self) -> dict[str, Any]:
		return {
			"ok": self.ok,
			"http_status": self.http_status,
			"failure_class": self.failure_class,
			"error_code": self.error_code,
			"error_message": self.error_message,
			"retryable": self.retryable,
			"should_split_batch": self.should_split_batch,
			"retry_after_seconds": self.retry_after_seconds,
			"latency_ms": self.latency_ms,
			"content_encoding": self.content_encoding,
			"payload_hash": self.payload_hash,
			"request_bytes": self.request_bytes,
		}


def redact_transport_text(
	text: str | None,
	*,
	secrets_to_mask: Iterable[str | None] = (),
	max_length: int = 1000,
) -> str:
	"""Scrub credentials, URL userinfo, auth headers, and runtime secrets from text."""
	if not text:
		return ""

	cleaned = str(text)
	cleaned = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", cleaned)

	for secret in secrets_to_mask:
		if secret:
			token = str(secret).strip()
			if len(token) >= 4:
				cleaned = cleaned.replace(token, "[REDACTED]")

	return redact_sensitive_text(cleaned, max_length=max_length)


def is_loopback_host(hostname: str | None) -> bool:
	"""Return True strictly for localhost, IPv4 loopback (127.0.0.0/8), or IPv6 loopback (::1)."""
	if not hostname:
		return False

	clean = str(hostname).strip().lower()
	if clean.startswith("[") and clean.endswith("]"):
		clean = clean[1:-1]

	if not clean:
		return False

	if clean == "localhost":
		return True

	try:
		parsed_ip = ipaddress.ip_address(clean)
	except ValueError:
		return False

	return bool(parsed_ip.is_loopback)


def is_https_enforcement_enabled() -> bool:
	"""Return True only when site_config explicitly opts into strict HTTPS-only enforcement."""
	conf = getattr(frappe, "conf", None) or {}
	if cint(conf.get(SITE_CONFIG_ALLOW_INSECURE_HTTP, 0)) == 1:
		return False
	return cint(conf.get(SITE_CONFIG_ENFORCE_HTTPS, 0)) == 1


def is_insecure_http_override_enabled() -> bool:
	"""Return True when plain http:// is permitted for non-loopback hosts (default True unless HTTPS-only is opted in)."""
	conf = getattr(frappe, "conf", None) or {}
	if cint(conf.get(SITE_CONFIG_ALLOW_INSECURE_HTTP, 0)) == 1:
		return True
	return not is_https_enforcement_enabled()


def normalize_endpoint_path(endpoint: str) -> str:
	"""Validate and normalize a canonical API endpoint path for signing and dispatch."""
	clean = (endpoint or "").strip()
	if not clean or not clean.startswith("/"):
		raise TransportSecurityError(
			"INVALID_ENDPOINT_PATH",
			"Cloud endpoint path must start with '/'.",
		)
	if _FORBIDDEN_ENDPOINT_CHARS_RE.search(clean) or ".." in clean.split("/"):
		raise TransportSecurityError(
			"INVALID_ENDPOINT_PATH",
			"Cloud endpoint path contains disallowed characters or traversal segments.",
		)
	if len(clean) > 1:
		clean = clean.rstrip("/")
	return clean


def validate_cloud_url(
	cloud_url: str,
	*,
	allow_insecure_http: bool | None = None,
) -> str:
	"""Validate Cloud HQ base URL, accepting both http:// and https:// by default.

	Still strictly rejects non-HTTP(S) schemes, embedded credentials, query strings,
	fragments, path prefixes, whitespace/control characters, and invalid ports.
	If ``allow_insecure_http=False`` is explicitly passed or ``enforce_attendance_sync_https=1``
	is configured in site_config, non-loopback plain http:// is rejected.
	"""
	raw = (cloud_url or "").strip()
	if not raw:
		raise TransportSecurityError("MISSING_CLOUD_URL", "Cloud URL is required.")
	if any(ch in raw for ch in ("\r", "\n", "\x00", "\t", " ")):
		raise TransportSecurityError("INVALID_CLOUD_URL", "Cloud URL contains invalid whitespace or control characters.")

	cleaned = raw.rstrip("/")
	parsed = urlparse(cleaned)

	if parsed.scheme not in ("http", "https"):
		raise TransportSecurityError(
			"INVALID_CLOUD_URL",
			f"Unsupported Cloud URL scheme '{parsed.scheme or '<none>'}'; use http:// or https://.",
		)
	if not parsed.netloc or not parsed.hostname:
		raise TransportSecurityError("INVALID_CLOUD_URL", "Cloud URL must include a valid host.")
	if parsed.username is not None or parsed.password is not None:
		raise TransportSecurityError(
			"INVALID_CLOUD_URL",
			"Embedded credentials in Cloud URL are not permitted.",
		)
	if parsed.query or parsed.fragment:
		raise TransportSecurityError(
			"INVALID_CLOUD_URL",
			"Cloud URL must be a base origin without query parameters or fragments.",
		)
	if parsed.path not in ("", "/"):
		raise TransportSecurityError(
			"INVALID_CLOUD_URL",
			"Cloud URL must be a base origin (scheme://host[:port]) without a path prefix.",
		)

	try:
		_ = parsed.port
	except ValueError:
		raise TransportSecurityError("INVALID_CLOUD_URL", "Cloud URL contains an invalid port number.")

	if parsed.scheme == "http":
		if not is_loopback_host(parsed.hostname):
			allow_plain_http = (
				is_insecure_http_override_enabled()
				if allow_insecure_http is None
				else bool(allow_insecure_http)
			)
			if not allow_plain_http:
				raise TransportSecurityError(
					"INSECURE_CLOUD_URL",
					f"Non-loopback Cloud URL '{parsed.hostname}' must use https:// while "
					f"'{SITE_CONFIG_ENFORCE_HTTPS}: 1' is active.",
				)

	return cleaned


def load_transport_config(
	*,
	require_enabled: bool = True,
	allow_insecure_http: bool | None = None,
) -> TransportConfig:
	"""Load and validate Local Branch transport configuration from Attendance Sync Config."""
	config_doc = frappe.get_single("Attendance Sync Config")
	server_role = (getattr(config_doc, "server_role", "") or "").strip()
	if server_role != SERVER_ROLE_BRANCH:
		raise TransportConfigError(
			"NOT_LOCAL_BRANCH",
			f"Outbound Cloud transport is permitted only when Server Role is '{SERVER_ROLE_BRANCH}' "
			f"(current: '{server_role or '<unset>'}').",
		)

	if require_enabled and not cint(getattr(config_doc, "enabled", 0)):
		raise TransportConfigError(
			"ATTENDANCE_SYNC_DISABLED",
			"Attendance Sync is disabled in Attendance Sync Config.",
		)

	branch_id = (getattr(config_doc, "branch_id", "") or "").strip()
	api_key = (getattr(config_doc, "api_key", "") or "").strip()
	api_secret = config_doc.get_password("api_secret", raise_exception=False) or ""
	cloud_url_raw = (getattr(config_doc, "cloud_url", "") or "").strip()

	missing: list[str] = []
	if not branch_id:
		missing.append("branch_id")
	if not cloud_url_raw:
		missing.append("cloud_url")
	if not api_key:
		missing.append("api_key")
	if not api_secret:
		missing.append("api_secret")
	if missing:
		raise TransportConfigError(
			"INCOMPLETE_TRANSPORT_CONFIG",
			f"Missing required Attendance Sync Config fields for Cloud transport: {', '.join(missing)}.",
		)

	effective_insecure = (
		is_insecure_http_override_enabled()
		if allow_insecure_http is None
		else bool(allow_insecure_http)
	)
	validated_url = validate_cloud_url(cloud_url_raw, allow_insecure_http=effective_insecure)

	http_timeout = max(
		MIN_HTTP_TIMEOUT_SECONDS,
		min(MAX_HTTP_TIMEOUT_SECONDS, cint(getattr(config_doc, "http_timeout_seconds", DEFAULT_HTTP_TIMEOUT_SECONDS) or DEFAULT_HTTP_TIMEOUT_SECONDS)),
	)
	connect_timeout = min(MAX_CONNECT_TIMEOUT_SECONDS, http_timeout)
	max_retries = max(1, min(100, cint(getattr(config_doc, "max_retry_attempts", 10) or 10)))
	use_gzip = bool(cint(getattr(config_doc, "enable_gzip_compression", 1)))

	return TransportConfig(
		cloud_url=validated_url,
		branch_id=branch_id,
		api_key=api_key,
		api_secret=api_secret,
		use_gzip=use_gzip,
		http_timeout_seconds=http_timeout,
		connect_timeout_seconds=connect_timeout,
		max_retry_attempts=max_retries,
		verify_tls=True,
		allow_insecure_http=effective_insecure,
	)


def build_http_session() -> requests.Session:
	"""Construct a hardened requests.Session with zero automatic retries and no env/netrc leakage."""
	session = requests.Session()
	# Disable .netrc and environment proxy/auth injection so Frappe's Guest HMAC route
	# never receives unexpected Authorization/Cookie headers or proxy redirects.
	session.trust_env = False

	adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
	session.mount("http://", adapter)
	session.mount("https://", adapter)
	return session


def parse_retry_after_seconds(
	header_value: str | None,
	*,
	now_ts: float | None = None,
	max_seconds: int = BACKOFF_MAX_SECONDS,
) -> int | None:
	"""Parse an RFC 9110 Retry-After header (delta-seconds or HTTP-date) clamped to [0, max_seconds]."""
	if not header_value:
		return None

	raw = str(header_value).strip()
	if not raw:
		return None

	# 1. Integer delta-seconds format (e.g., "120")
	if raw.isdigit():
		return min(max_seconds, max(0, int(raw)))

	# Reject negative numbers explicitly rather than falling into date parsing
	if raw.startswith("-") and raw[1:].isdigit():
		return None

	# 2. HTTP-date format (e.g., "Wed, 23 Dec 2026 18:45:00 GMT")
	try:
		target_dt = parsedate_to_datetime(raw)
	except (TypeError, ValueError, IndexError):
		return None

	if target_dt is None:
		return None

	if target_dt.tzinfo is None:
		target_dt = target_dt.replace(tzinfo=timezone.utc)

	ref_ts = time.time() if now_ts is None else float(now_ts)
	delta = int(round(target_dt.timestamp() - ref_ts))
	return min(max_seconds, max(0, delta))


def compute_backoff_seconds(
	retry_count: int,
	*,
	failure_class: str = FAILURE_TRANSIENT_NETWORK,
	retry_after_seconds: int | None = None,
	jitter_ratio: float = DEFAULT_JITTER_RATIO,
	rand_fn: Callable[[], float] | None = None,
) -> int:
	"""Compute bounded exponential backoff in seconds with symmetric jitter and Retry-After support.

	Schedule before jitter: 30s, 60s, 120s, 240s, 480s, 960s, 1920s, 3600s (cap).
	Slow-hold failures (auth/TLS/redirect) enforce a minimum 300s delay floor so
	misconfigurations do not hammer Cloud HQ while still recovering automatically.
	"""
	effective_attempt = max(1, cint(retry_count))
	exponent = min(effective_attempt - 1, 7)
	base_delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2**exponent))

	bounded_jitter = max(0.0, min(0.5, float(jitter_ratio)))
	rng = rand_fn or random.random
	sample = float(rng())
	# Clamp sample to [0.0, 1.0] defensively for injectable test functions.
	sample = max(0.0, min(1.0, sample))
	jitter_factor = 1.0 + ((2.0 * sample - 1.0) * bounded_jitter)

	delay = max(1, min(BACKOFF_MAX_SECONDS, int(round(base_delay * jitter_factor))))

	if failure_class in SLOW_BACKOFF_FAILURE_CLASSES:
		delay = max(delay, BACKOFF_SLOW_FLOOR_SECONDS)

	if retry_after_seconds is not None:
		delay = max(delay, min(BACKOFF_MAX_SECONDS, max(0, cint(retry_after_seconds))))

	return min(BACKOFF_MAX_SECONDS, max(1, delay))


def compute_next_retry_at(
	retry_count: int,
	*,
	failure_class: str = FAILURE_TRANSIENT_NETWORK,
	retry_after_seconds: int | None = None,
	now_dt: datetime | None = None,
	jitter_ratio: float = DEFAULT_JITTER_RATIO,
	rand_fn: Callable[[], float] | None = None,
) -> datetime:
	"""Return the next retry timestamp using ``compute_backoff_seconds()``."""
	ref_now = now_dt or now_datetime()
	delay_sec = compute_backoff_seconds(
		retry_count,
		failure_class=failure_class,
		retry_after_seconds=retry_after_seconds,
		jitter_ratio=jitter_ratio,
		rand_fn=rand_fn,
	)
	return ref_now + timedelta(seconds=delay_sec)


def classify_http_failure(
	http_status: int,
	*,
	error_code: str | None = None,
) -> tuple[str, bool, bool]:
	"""Classify a non-200 HTTP status into ``(failure_class, retryable, should_split_batch)``."""
	status = cint(http_status)
	norm_code = (error_code or "").strip().upper()

	if 300 <= status < 400:
		return FAILURE_REDIRECT_BLOCKED, True, False

	if status == 413:
		return FAILURE_PAYLOAD_TOO_LARGE, False, True

	if status == 429:
		return FAILURE_RATE_LIMITED, True, False

	if status == 408 or status >= 500:
		return FAILURE_SERVER_ERROR, True, False

	if status == 401:
		if norm_code in _CLOCK_OR_REPLAY_ERROR_CODES:
			return FAILURE_CLOCK_OR_REPLAY, True, False
		return FAILURE_AUTH_HOLD, True, False

	if status == 403:
		return FAILURE_AUTH_HOLD, True, False

	return FAILURE_CLIENT_REJECTED, False, False


def _get_header_ci(headers: Mapping[str, Any] | None, target: str) -> str | None:
	if not headers:
		return None
	lower_target = target.lower()
	for k, v in headers.items():
		if str(k).lower() == lower_target:
			return None if v is None else str(v).strip()
	return None


def _parse_json_envelope(raw_text: str) -> tuple[dict[str, Any] | None, bool]:
	"""Parse JSON response and unwrap Frappe's ``{"message": {...}}`` envelope when present.

	Returns ``(unwrapped_dict_or_none, was_valid_json_dict)``.
	"""
	if not raw_text or not raw_text.strip():
		return None, False

	try:
		parsed = json.loads(raw_text)
	except Exception:
		return None, False

	if not isinstance(parsed, dict):
		return None, False

	if "message" in parsed:
		inner = parsed["message"]
		if isinstance(inner, dict):
			return inner, True
		# Frappe error responses may include non-dict message alongside exc_type/error_code
		if "error_code" in parsed or "exc_type" in parsed or "exception" in parsed:
			return parsed, True
		return None, False

	return parsed, True


def _extract_error_details(
	http_status: int,
	body_dict: dict[str, Any] | None,
	raw_text: str,
	*,
	secrets_to_mask: tuple[str, ...],
) -> tuple[str, str]:
	"""Extract a clean, redacted ``(error_code, error_message)`` from an HTTP error response."""
	code = ""
	msg = ""

	if isinstance(body_dict, dict):
		raw_code = body_dict.get("error_code") or body_dict.get("exc_type") or ""
		code = str(raw_code).strip().upper()
		raw_msg = body_dict.get("message") or body_dict.get("error") or body_dict.get("exception") or ""
		if isinstance(raw_msg, (dict, list)):
			msg = json.dumps(raw_msg, default=str)
		else:
			msg = str(raw_msg).strip()

	if not code:
		if http_status == 413:
			code = "PAYLOAD_TOO_LARGE"
		elif http_status == 429:
			code = "RATE_LIMITED"
		elif http_status == 401:
			code = "UNAUTHORIZED"
		elif http_status == 403:
			code = "FORBIDDEN"
		elif http_status >= 500:
			code = f"HTTP_{http_status}"
		else:
			code = f"HTTP_{http_status}"

	if not msg:
		snippet = (raw_text or "").strip()[:300]
		msg = f"Cloud HQ returned HTTP {http_status}" + (f": {snippet}" if snippet else ".")

	return code[:64], redact_transport_text(msg, secrets_to_mask=secrets_to_mask, max_length=500)


def _sign_fresh_request(
	*,
	config: TransportConfig,
	endpoint: str,
	payload: dict[str, Any],
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
) -> tuple[SignedAttendanceRequest, int]:
	"""Validate uncompressed size and sign a fresh request via Phase 1 ``auth.sign_request()``."""
	json_bytes = canonical_json_bytes(payload)
	uncompressed_len = len(json_bytes)
	if uncompressed_len > MAX_DECOMPRESSED_BODY_BYTES:
		raise TransportError(
			"LOCAL_DECOMPRESSED_PAYLOAD_TOO_LARGE",
			f"Uncompressed payload ({uncompressed_len} bytes) exceeds {MAX_DECOMPRESSED_BODY_BYTES} byte limit.",
		)

	ts_now = int(time.time() if clock_fn is None else clock_fn())
	nonce_val = (nonce_fn() if nonce_fn is not None else secrets.token_hex(16)).strip()
	if not nonce_val:
		nonce_val = secrets.token_hex(16)

	signed = sign_request(
		method="POST",
		endpoint=endpoint,
		branch_id=config.branch_id,
		api_key=config.api_key,
		api_secret=config.api_secret,
		payload=payload,
		use_gzip=config.use_gzip,
		timestamp=ts_now,
		nonce=nonce_val,
	)
	return signed, uncompressed_len


def post_signed_json(
	config: TransportConfig,
	endpoint: str,
	payload: dict[str, Any],
	*,
	session: requests.Session | None = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	http_sender: Callable[..., Any] | None = None,
) -> TransportResponse:
	"""Sign and POST a JSON payload to Cloud HQ with strict TLS, redirect, timeout, and retry guards."""
	if not isinstance(payload, dict):
		raise ValueError("Transport payload must be a dictionary.")

	started_mono = time.monotonic()
	secrets_to_mask = (config.api_key, config.api_secret)

	# Re-validate URL & endpoint defensively on every call.
	clean_base_url = validate_cloud_url(
		config.cloud_url,
		allow_insecure_http=config.allow_insecure_http,
	)
	clean_endpoint = normalize_endpoint_path(endpoint)
	if config.verify_tls is False:
		raise TransportSecurityError(
			"TLS_VERIFICATION_REQUIRED",
			"Disabling TLS certificate verification (verify_tls=False) is prohibited.",
		)

	# Pre-flight size validation & canonical Phase 1 HMAC signing.
	try:
		signed, _uncompressed_len = _sign_fresh_request(
			config=config,
			endpoint=clean_endpoint,
			payload=payload,
			clock_fn=clock_fn,
			nonce_fn=nonce_fn,
		)
	except TransportError as exc:
		return TransportResponse(
			ok=False,
			http_status=413,
			failure_class=FAILURE_PAYLOAD_TOO_LARGE,
			error_code=exc.error_code,
			error_message=redact_transport_text(exc.message, secrets_to_mask=secrets_to_mask),
			retryable=False,
			should_split_batch=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
		)

	if len(signed.raw_body) > MAX_COMPRESSED_BODY_BYTES:
		return TransportResponse(
			ok=False,
			http_status=413,
			failure_class=FAILURE_PAYLOAD_TOO_LARGE,
			error_code="LOCAL_PAYLOAD_TOO_LARGE",
			error_message=(
				f"Signed request body ({len(signed.raw_body)} bytes) exceeds "
				f"{MAX_COMPRESSED_BODY_BYTES} byte transport limit."
			),
			retryable=False,
			should_split_batch=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)

	req_headers = dict(signed.headers)
	req_headers["Accept"] = "application/json"
	req_headers["User-Agent"] = USER_AGENT
	# Explicitly strip any auth/cookie headers that could conflict with Frappe Guest HMAC auth.
	for forbidden in list(req_headers.keys()):
		if forbidden.lower() in ("authorization", "cookie"):
			req_headers.pop(forbidden, None)

	target_url = f"{clean_base_url}{clean_endpoint}"
	timeout_tuple = (config.connect_timeout_seconds, config.http_timeout_seconds)

	owned_session: requests.Session | None = None
	active_session = session
	if http_sender is None and active_session is None:
		owned_session = build_http_session()
		active_session = owned_session

	try:
		if http_sender is not None:
			raw_resp = http_sender(
				method="POST",
				url=target_url,
				headers=req_headers,
				data=signed.raw_body,
				timeout=timeout_tuple,
				allow_redirects=False,
				verify=config.verify_tls,
			)
		else:
			assert active_session is not None
			active_session.cookies.clear()
			raw_resp = active_session.post(
				target_url,
				headers=req_headers,
				data=signed.raw_body,
				timeout=timeout_tuple,
				allow_redirects=False,
				verify=config.verify_tls,
			)
	except requests.exceptions.SSLError as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TLS_ERROR,
			error_code="TLS_VERIFICATION_FAILED",
			error_message=redact_transport_text(
				f"TLS certificate verification failed: {exc}",
				secrets_to_mask=secrets_to_mask,
			),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	except requests.exceptions.ConnectTimeout as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TRANSIENT_NETWORK,
			error_code="CONNECT_TIMEOUT",
			error_message=redact_transport_text(
				f"Connection to Cloud HQ timed out after {config.connect_timeout_seconds}s: {exc}",
				secrets_to_mask=secrets_to_mask,
			),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	except requests.exceptions.ReadTimeout as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TRANSIENT_NETWORK,
			error_code="READ_TIMEOUT",
			error_message=redact_transport_text(
				f"Cloud HQ response timed out after {config.http_timeout_seconds}s: {exc}",
				secrets_to_mask=secrets_to_mask,
			),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	except requests.exceptions.Timeout as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TRANSIENT_NETWORK,
			error_code="HTTP_TIMEOUT",
			error_message=redact_transport_text(f"HTTP timeout contacting Cloud HQ: {exc}", secrets_to_mask=secrets_to_mask),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	except requests.exceptions.ConnectionError as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TRANSIENT_NETWORK,
			error_code="CONNECTION_ERROR",
			error_message=redact_transport_text(
				f"Network connection error contacting Cloud HQ: {exc}",
				secrets_to_mask=secrets_to_mask,
			),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	except requests.exceptions.RequestException as exc:
		return TransportResponse(
			ok=False,
			http_status=0,
			failure_class=FAILURE_TRANSIENT_NETWORK,
			error_code="TRANSPORT_ERROR",
			error_message=redact_transport_text(
				f"HTTP transport error contacting Cloud HQ: {exc}",
				secrets_to_mask=secrets_to_mask,
			),
			retryable=True,
			latency_ms=int((time.monotonic() - started_mono) * 1000),
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)
	finally:
		if owned_session is not None:
			owned_session.close()

	latency_ms = int((time.monotonic() - started_mono) * 1000)
	status_code = cint(getattr(raw_resp, "status_code", 0))
	resp_headers = getattr(raw_resp, "headers", None) or {}
	raw_text = getattr(raw_resp, "text", "") or ""
	retry_after_header = _get_header_ci(resp_headers, "Retry-After")
	retry_after = (
		parse_retry_after_seconds(
			retry_after_header,
			now_ts=time.time() if clock_fn is None else float(clock_fn()),
		)
		if retry_after_header
		else None
	)

	# Block HTTP redirects explicitly so auth headers are never forwarded to another origin.
	if 300 <= status_code < 400:
		location = redact_transport_text(
			_get_header_ci(resp_headers, "Location") or "<unspecified>",
			secrets_to_mask=secrets_to_mask,
			max_length=200,
		)
		return TransportResponse(
			ok=False,
			http_status=status_code,
			failure_class=FAILURE_REDIRECT_BLOCKED,
			error_code="HTTP_REDIRECT_BLOCKED",
			error_message=(
				f"Cloud HQ returned HTTP {status_code} redirect to '{location}'. "
				"Redirects are disabled to prevent credential leakage; update Cloud URL to the canonical HTTPS origin."
			),
			retryable=True,
			retry_after_seconds=retry_after,
			latency_ms=latency_ms,
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)

	body_dict, valid_json_dict = _parse_json_envelope(raw_text)

	if status_code != 200:
		err_code, err_msg = _extract_error_details(
			status_code,
			body_dict,
			raw_text,
			secrets_to_mask=secrets_to_mask,
		)
		failure_class, retryable, should_split = classify_http_failure(status_code, error_code=err_code)
		return TransportResponse(
			ok=False,
			http_status=status_code,
			failure_class=failure_class,
			error_code=err_code,
			error_message=err_msg,
			retryable=retryable,
			should_split_batch=should_split,
			retry_after_seconds=retry_after,
			data=body_dict,
			latency_ms=latency_ms,
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)

	if not valid_json_dict or body_dict is None:
		snippet = redact_transport_text(raw_text[:200], secrets_to_mask=secrets_to_mask)
		return TransportResponse(
			ok=False,
			http_status=status_code,
			failure_class=FAILURE_MALFORMED_RESPONSE,
			error_code="MALFORMED_CLOUD_RESPONSE",
			error_message=f"Cloud HQ returned HTTP 200 with invalid or non-object JSON response: {snippet}",
			retryable=True,
			latency_ms=latency_ms,
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)

	# Defensive check: if an upstream proxy rewrote a rejected JSON response to HTTP 200.
	if str(body_dict.get("status") or "").strip().upper() == "REJECTED":
		err_code, err_msg = _extract_error_details(
			403,
			body_dict,
			raw_text,
			secrets_to_mask=secrets_to_mask,
		)
		failure_class, retryable, should_split = classify_http_failure(403, error_code=err_code)
		return TransportResponse(
			ok=False,
			http_status=status_code,
			failure_class=failure_class,
			error_code=err_code,
			error_message=err_msg,
			retryable=retryable,
			should_split_batch=should_split,
			data=body_dict,
			latency_ms=latency_ms,
			request_timestamp=signed.timestamp,
			request_nonce=signed.nonce,
			content_encoding=signed.content_encoding,
			payload_hash=signed.payload_hash,
			request_bytes=len(signed.raw_body),
		)

	return TransportResponse(
		ok=True,
		http_status=status_code,
		failure_class=FAILURE_NONE,
		data=body_dict,
		latency_ms=latency_ms,
		request_timestamp=signed.timestamp,
		request_nonce=signed.nonce,
		content_encoding=signed.content_encoding,
		payload_hash=signed.payload_hash,
		request_bytes=len(signed.raw_body),
	)


def ping_cloud(
	config: TransportConfig | None = None,
	*,
	require_enabled: bool = False,
	delivery_mode: str | None = None,
	session: requests.Session | None = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	http_sender: Callable[..., Any] | None = None,
) -> dict[str, Any]:
	"""Send a signed ping request to Cloud HQ to verify connectivity, credentials, and clock skew."""
	cfg = config or load_transport_config(require_enabled=require_enabled)
	now_ts = int(time.time() if clock_fn is None else clock_fn())

	resolved_mode = delivery_mode
	if resolved_mode is None:
		resolved_mode = frappe.db.get_single_value("Attendance Sync Config", "delivery_mode") or ""

	payload: dict[str, Any] = {
		"branch_id": cfg.branch_id,
		"branch_time_utc_ts": now_ts,
		"delivery_mode": str(resolved_mode),
	}

	resp = post_signed_json(
		cfg,
		ENDPOINT_PING,
		payload,
		session=session,
		clock_fn=lambda: float(now_ts),
		nonce_fn=nonce_fn,
		http_sender=http_sender,
	)

	if not resp.ok:
		return {
			"ok": False,
			"branch_id": cfg.branch_id,
			"http_status": resp.http_status,
			"latency_ms": resp.latency_ms,
			"failure_class": resp.failure_class,
			"error_code": resp.error_code,
			"error_message": resp.error_message,
			"retryable": resp.retryable,
			"retry_after_seconds": resp.retry_after_seconds,
			"use_gzip": cfg.use_gzip,
		}

	data = resp.data or {}
	resp_status = str(data.get("status") or "").strip().upper()
	resp_role = str(data.get("server_role") or "").strip()
	resp_branch = str(data.get("branch_id") or "").strip()

	if resp_status != "OK" or resp_role != SERVER_ROLE_CLOUD or resp_branch != cfg.branch_id:
		return {
			"ok": False,
			"branch_id": cfg.branch_id,
			"http_status": resp.http_status,
			"latency_ms": resp.latency_ms,
			"failure_class": FAILURE_MALFORMED_RESPONSE,
			"error_code": "INVALID_PING_RESPONSE",
			"error_message": redact_transport_text(
				f"Unexpected Cloud HQ ping response (status={resp_status!r}, server_role={resp_role!r}, branch_id={resp_branch!r}).",
				secrets_to_mask=(cfg.api_key, cfg.api_secret),
			),
			"retryable": True,
			"use_gzip": cfg.use_gzip,
		}

	cloud_ts_raw = data.get("cloud_time_utc_ts")
	cloud_ts = int(cloud_ts_raw) if isinstance(cloud_ts_raw, (int, float)) and not isinstance(cloud_ts_raw, bool) else None

	skew_raw = data.get("clock_skew_seconds")
	if isinstance(skew_raw, (int, float)) and not isinstance(skew_raw, bool):
		clock_skew: int | None = int(skew_raw)
	elif cloud_ts is not None:
		clock_skew = cloud_ts - now_ts
	else:
		clock_skew = None

	return {
		"ok": True,
		"branch_id": cfg.branch_id,
		"http_status": resp.http_status,
		"latency_ms": resp.latency_ms,
		"failure_class": FAILURE_NONE,
		"error_code": None,
		"error_message": None,
		"retryable": False,
		"cloud_server_role": resp_role,
		"cloud_site_time": data.get("cloud_site_time"),
		"cloud_time_utc_ts": cloud_ts,
		"clock_skew_seconds": clock_skew,
		"max_batch_events": cint(data.get("max_batch_events")) or None,
		"use_gzip": cfg.use_gzip,
	}


def _assert_system_manager() -> None:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required to test Cloud HQ connectivity."), frappe.PermissionError)
	if user == "Administrator":
		return
	roles = set(frappe.get_roles(user))
	if "System Manager" not in roles:
		frappe.throw(
			_("Only System Manager may test Cloud HQ attendance sync connectivity."),
			frappe.PermissionError,
		)


@frappe.whitelist()
def test_cloud_connection() -> dict[str, Any]:
	"""System Manager Local Branch action to verify Cloud HQ reachability, HMAC auth, and clock skew.

	Permits execution even while ``Attendance Sync Config.enabled == 0`` so administrators
	can validate TLS and credentials before enabling automated synchronization.
	Never exposes ``api_key``, ``api_secret``, or raw HMAC signatures.
	"""
	_assert_system_manager()

	try:
		cfg = load_transport_config(require_enabled=False)
	except TransportConfigError as exc:
		if exc.error_code == "NOT_LOCAL_BRANCH":
			frappe.throw(_(exc.message), frappe.PermissionError)
		frappe.throw(_(exc.message))
	except TransportSecurityError as exc:
		frappe.throw(_(exc.message))

	delivery_mode = frappe.db.get_single_value("Attendance Sync Config", "delivery_mode") or ""
	return ping_cloud(cfg, delivery_mode=delivery_mode)
