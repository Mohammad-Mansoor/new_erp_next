# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from frappe.utils import get_datetime, now_datetime

SERVER_ROLE_CLOUD = "Cloud (HQ)"
SERVER_ROLE_BRANCH = "Local Branch"
VALID_SERVER_ROLES = frozenset({SERVER_ROLE_CLOUD, SERVER_ROLE_BRANCH})

DELIVERY_MODE_DIRECT = "Direct to Cloud (Immediate Push)"
DELIVERY_MODE_OUTBOX = "Local Queue -> Sync to Cloud (Async Outbox)"
VALID_DELIVERY_MODES = frozenset({DELIVERY_MODE_DIRECT, DELIVERY_MODE_OUTBOX})

DIRECTION_MODE_AUTO = "Auto (Alternating Shift)"
DIRECTION_MODE_MAP_STATE = "Map Device Punch State"
DIRECTION_MODE_FORCE_IN = "Force IN"
DIRECTION_MODE_FORCE_OUT = "Force OUT"
VALID_PUNCH_DIRECTION_MODES = frozenset(
	{
		DIRECTION_MODE_AUTO,
		DIRECTION_MODE_MAP_STATE,
		DIRECTION_MODE_FORCE_IN,
		DIRECTION_MODE_FORCE_OUT,
	}
)

# Verified against ZKTeco K40 / K70 / Standalone SDK (SSR_GetGeneralLogData) & pyzk Attendance.punch semantics:
# 0=Check-In, 1=Check-Out, 2=Break-Out, 3=Break-In, 4=Overtime-In, 5=Overtime-Out
ZK_PUNCH_STATE_TO_LOG_TYPE: dict[int, str] = {
	0: "IN",
	1: "OUT",
	2: "OUT",
	3: "IN",
	4: "IN",
	5: "OUT",
}

# Informational ZKTeco verification method labels (byte 26 / pyzk Attendance.status -> verify_type_code).
# Never used as a restrictive allowlist: all device-supported authentication methods
# (Fingerprint, Card, Face, Password, Palm, and combinations) are accepted verbatim.
ZK_VERIFY_TYPE_LABELS: dict[int, str] = {
	0: "Password",
	1: "Fingerprint",
	2: "Card",
	3: "Password + Fingerprint",
	4: "Card + Fingerprint",
	15: "Face",
	25: "Palm",
}

PUNCH_STATUS_PENDING = "Pending"
PUNCH_STATUS_DIRECT_PUSHING = "Direct Pushing"
PUNCH_STATUS_QUEUED = "Queued for Cloud"
PUNCH_STATUS_SYNCED = "Synced to Cloud"
PUNCH_STATUS_DIRECT_FAILED = "Direct Push Failed"
PUNCH_STATUS_PROCESSED = "Processed"
PUNCH_STATUS_DUPLICATE = "Duplicate Suppressed"
PUNCH_STATUS_UNMAPPED = "Unmapped Employee"
PUNCH_STATUS_INACTIVE = "Inactive Employee"
PUNCH_STATUS_ERROR = "Error"

UNSYNCED_BRANCH_PUNCH_STATUSES = (
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_DIRECT_PUSHING,
	PUNCH_STATUS_DIRECT_FAILED,
	PUNCH_STATUS_QUEUED,
)

OUTBOX_STATUS_PENDING = "Pending"
OUTBOX_STATUS_SENDING = "Sending"
OUTBOX_STATUS_RETRY = "Retry"
OUTBOX_STATUS_SYNCED = "Synced"
OUTBOX_STATUS_FAILED = "Failed"
OUTBOX_STATUS_DEAD_LETTER = "Dead Letter"

INBOX_STATUS_RECEIVED = "Received"
INBOX_STATUS_PROCESSING = "Processing"
INBOX_STATUS_PROCESSED = "Processed"
INBOX_STATUS_RETRY = "Retry"
INBOX_STATUS_FAILED = "Failed"
INBOX_STATUS_DEAD_LETTER = "Dead Letter"

IMMUTABLE_PUNCH_EVIDENCE_FIELDS = (
	"punch_uid",
	"device_serial_number",
	"branch_id",
	"device_user_id",
	"punch_time",
	"punch_state_code",
	"verify_type_code",
	"source_channel",
	"raw_payload",
)

HEADER_BRANCH = "X-Attendance-Branch"
HEADER_API_KEY = "X-Attendance-Key"
HEADER_TIMESTAMP = "X-Attendance-Timestamp"
HEADER_NONCE = "X-Attendance-Nonce"
HEADER_SIGNATURE = "X-Attendance-Signature"

MAX_BATCH_EVENTS = 250
MAX_COMPRESSED_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_DECOMPRESSED_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_HEADER_VALUE_LEN = 140
MAX_REPROCESS_BATCH = 500

STRICT_LOG_TYPE_SHIFT_MODE = "Strictly based on Log Type in Employee Checkin"

_SENSITIVE_PATTERNS = (
	re.compile(r"(?i)(x-attendance-key|x-attendance-signature|authorization)\s*[:=]\s*[^\s,;\"']+"),
	re.compile(r"(?i)(api_secret|api_key|password|secret|token)\s*[:=]\s*[\"']?[^\s,;\"']+[\"']?"),
)


def normalize_punch_time(value: datetime | str) -> datetime:
	"""Parse a punch timestamp and strip microseconds to match HRMS Employee Checkin."""
	dt = get_datetime(value)
	if dt is None:
		raise ValueError(f"Invalid punch timestamp: {value!r}")
	return dt.replace(microsecond=0)


def format_punch_time(value: datetime | str) -> str:
	"""Format normalized punch timestamp as YYYY-MM-DD HH:MM:SS."""
	return normalize_punch_time(value).strftime("%Y-%m-%d %H:%M:%S")


def compute_punch_uid(device_serial_number: str, device_user_id: str, punch_time: datetime | str) -> str:
	"""Compute deterministic, globally unique Punch UID from immutable hardware evidence."""
	sn = (device_serial_number or "").strip()
	uid = str(device_user_id if device_user_id is not None else "").strip()
	ts = format_punch_time(punch_time)
	if not sn or not uid:
		raise ValueError("device_serial_number and device_user_id are required to compute punch_uid.")
	raw = f"{sn}|{uid}|{ts}".encode()
	digest = hashlib.sha256(raw).hexdigest()[:24]
	return f"BIO-{digest}"


def canonical_json_bytes(payload: Any) -> bytes:
	"""Deterministically serialize payload to compact UTF-8 JSON bytes."""
	return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode(
		"utf-8"
	)


def compute_payload_hash(payload: Any) -> str:
	"""Return SHA-256 hex digest over canonical JSON or raw bytes."""
	data = payload if isinstance(payload, bytes) else canonical_json_bytes(payload)
	return hashlib.sha256(data).hexdigest()


def redact_sensitive_text(text: str | None, max_length: int = 1000) -> str:
	"""Scrub credentials/tokens/headers from log or error messages."""
	if not text:
		return ""
	cleaned = str(text)
	for pattern in _SENSITIVE_PATTERNS:
		cleaned = pattern.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)
	if len(cleaned) > max_length:
		return cleaned[: max_length - 3] + "..."
	return cleaned


def append_processing_history(existing_json: str | None, entry: dict[str, Any]) -> str:
	"""Return a new JSON array string with ``entry`` appended to existing entries without altering prior items."""
	history: list[dict[str, Any]] = []
	if existing_json:
		parsed = json.loads(existing_json)
		if not isinstance(parsed, list):
			raise ValueError("Existing processing_history must be a JSON list.")
		history = list(parsed)

	stamped = dict(entry)
	stamped.setdefault("timestamp", now_datetime().strftime("%Y-%m-%d %H:%M:%S"))
	history.append(stamped)
	return json.dumps(history, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
