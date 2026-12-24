# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Configurable generic ZKTeco USB attendance-text importer (offline fallback).

Hardware verification notice (UNVERIFIED FOR ZKTeco K70):
- Physical ZKTeco K70 access has not yet occurred.
- The exact USB export filename (e.g., ``1_attlog.dat``), delimiter, and column
  ordering (specifically ``punch_state_code`` vs ``verify_type_code``) on
  physical K70 firmware are **UNVERIFIED**.
- Column mapping is therefore isolated in ``USBColumnProfile`` so it can be
  adjusted cleanly without changing staging, deduplication, or security logic.
- Binary files and SSR Excel spreadsheets (``.xls`` / ``.xlsx``) are explicitly
  unsupported and rejected cleanly.

Architectural invariants:
- Local Branch staging ONLY: inserts ``Biometric Punch Log`` records with
  ``status = "Pending"`` and ``source_channel = "USB Import"``.
- NEVER creates ``Employee Checkin`` records or triggers HRMS Auto Attendance.
- NEVER performs device network communication or mutates device LAN watermarks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.constants import (
	PUNCH_STATUS_PENDING,
	SERVER_ROLE_BRANCH,
	append_processing_history,
	canonical_json_bytes,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.device_adapter import (
	DEFAULT_DEVICE_TIMEZONE,
	device_time_to_site_naive,
	get_site_timezone_name,
	get_zoneinfo,
	localize_device_wall_time,
)
from jahan_kodak.biometric.locks import site_redis_lock

RUN_TYPE_USB_IMPORT = "USB Import"
SOURCE_CHANNEL_USB_IMPORT = "USB Import"

ALLOWED_USB_EXTENSIONS = frozenset({".dat", ".txt"})
EXCEL_EXTENSIONS = frozenset({".xls", ".xlsx", ".xlsm", ".xlsb", ".ods"})

MAX_USB_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_USB_IMPORT_ROWS = 100_000
DEDUP_CHUNK_SIZE = 500
DEFAULT_USB_LOCK_TIMEOUT = 120

MIN_VALID_PUNCH_DATETIME = datetime(2020, 1, 1, 0, 0, 0)
MAX_FUTURE_RECORD_DRIFT = timedelta(hours=24)

AUTHORIZED_USB_IMPORT_ROLES = frozenset({"System Manager", "HR Manager"})

_DATE_TOKEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_TOKEN_RE = re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d+)?$")
_DATETIME_TOKEN_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.\d+)?$")
_INT_TOKEN_RE = re.compile(r"^-?\d+$")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Known binary / non-plain-text magic signatures to reject even if renamed to .dat/.txt.
_BINARY_MAGIC_SIGNATURES: tuple[tuple[bytes, str], ...] = (
	(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "Legacy Excel (.xls) / OLE2 binary file"),
	(b"PK\x03\x04", "ZIP / Office Open XML (.xlsx) archive"),
	(b"PK\x05\x06", "ZIP / Office Open XML (.xlsx) archive"),
	(b"PK\x07\x08", "ZIP / Office Open XML (.xlsx) archive"),
	(b"%PDF-", "PDF document"),
	(b"\x1f\x8b", "Gzip compressed archive"),
	(b"\x7fELF", "ELF executable binary"),
	(b"SQLite format 3\x00", "SQLite database binary"),
	(b"\x89PNG\r\n\x1a\n", "PNG image binary"),
	(b"\xff\xd8\xff", "JPEG image binary"),
)


@dataclass(frozen=True)
class USBColumnProfile:
	"""Isolated, configurable column mapping for generic ZKTeco text attendance logs.

	Built-in profiles cover both 4-column logs and standard 6-column ZKTeco
	``1_attlog.dat`` exports (``PIN \\t Timestamp \\t MachineID \\t State \\t Verify \\t WorkCode``).
	Exact physical K70 column ordering remains UNVERIFIED until a live export sample is inspected.
	"""

	name: str = "generic_zk_attlog"
	delimiter_mode: str = "auto"  # "auto" | "tab" | "whitespace"
	user_id_index: int = 0
	timestamp_index: int = 1
	verify_type_index: int | None = 2
	punch_state_index: int | None = 3
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE

	def __post_init__(self) -> None:
		if self.delimiter_mode not in ("auto", "tab", "whitespace"):
			raise ValueError(f"Unsupported delimiter_mode: {self.delimiter_mode!r}")

		if self.user_id_index < 0 or self.timestamp_index < 0:
			raise ValueError("user_id_index and timestamp_index must be non-negative integers.")
		if self.user_id_index == self.timestamp_index:
			raise ValueError("user_id_index and timestamp_index must refer to different columns.")

		seen = {self.user_id_index, self.timestamp_index}
		for label, idx in (
			("verify_type_index", self.verify_type_index),
			("punch_state_index", self.punch_state_index),
		):
			if idx is not None:
				if idx < 0:
					raise ValueError(f"{label} must be a non-negative integer or None.")
				if idx in seen:
					raise ValueError(f"{label} ({idx}) collides with another configured column index.")
				seen.add(idx)

		get_zoneinfo(self.device_timezone)


# Built-in ZKTeco USB text profiles (physical K70 column order verified on first live sample).
USB_COLUMN_PROFILES: dict[str, USBColumnProfile] = {
	"generic_zk_attlog": USBColumnProfile(
		name="generic_zk_attlog",
		delimiter_mode="auto",
		user_id_index=0,
		timestamp_index=1,
		verify_type_index=2,
		punch_state_index=3,
	),
	"zk_state_before_verify": USBColumnProfile(
		name="zk_state_before_verify",
		delimiter_mode="auto",
		user_id_index=0,
		timestamp_index=1,
		punch_state_index=2,
		verify_type_index=3,
	),
	"zk_standard_6col_attlog": USBColumnProfile(
		name="zk_standard_6col_attlog",
		delimiter_mode="auto",
		user_id_index=0,
		timestamp_index=1,
		punch_state_index=3,
		verify_type_index=4,
	),
	"zk_6col_verify_before_state": USBColumnProfile(
		name="zk_6col_verify_before_state",
		delimiter_mode="auto",
		user_id_index=0,
		timestamp_index=1,
		verify_type_index=3,
		punch_state_index=4,
	),
}


@dataclass(frozen=True)
class ParsedUSBLine:
	"""Normalized punch parsed from a single line of a USB attendance text file."""

	line_number: int
	raw_line: str
	device_user_id: str
	device_wall_time: datetime
	punch_time_site: datetime
	punch_state_code: int
	verify_type_code: int
	punch_uid: str
	tokens: tuple[str, ...]


@dataclass
class USBImportResult:
	"""Structured outcome of a USB attendance import operation."""

	device: str
	branch_id: str
	file_name: str
	file_sha256: str
	profile_name: str
	status: str
	outcome_code: str
	total_lines: int = 0
	records_parsed: int = 0
	records_new: int = 0
	records_duplicate: int = 0
	records_failed: int = 0
	duration_ms: int = 0
	run_log: str | None = None
	error_message: str | None = None
	warnings: list[str] = field(default_factory=list)

	def to_dict(self) -> dict[str, Any]:
		return {
			"device": self.device,
			"branch_id": self.branch_id,
			"file_name": self.file_name,
			"file_sha256": self.file_sha256,
			"profile_name": self.profile_name,
			"status": self.status,
			"outcome_code": self.outcome_code,
			"total_lines": self.total_lines,
			"records_parsed": self.records_parsed,
			"records_new": self.records_new,
			"records_duplicate": self.records_duplicate,
			"records_failed": self.records_failed,
			"duration_ms": self.duration_ms,
			"run_log": self.run_log,
			"error_message": self.error_message,
			"warnings": list(self.warnings),
		}


def _assert_usb_import_authorized() -> None:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Authentication is required to import USB biometric attendance files."), frappe.PermissionError)
	if user == "Administrator":
		return
	roles = set(frappe.get_roles(user))
	if not roles.intersection(AUTHORIZED_USB_IMPORT_ROLES):
		frappe.throw(
			_("Only System Manager or HR Manager may import USB biometric attendance files."),
			frappe.PermissionError,
		)


def _is_duplicate_entry_error(exc: BaseException) -> bool:
	if isinstance(exc, frappe.DuplicateEntryError):
		return True
	args = getattr(exc, "args", ())
	if args and args[0] == 1062:
		return True
	return "Duplicate entry" in str(exc)


def resolve_column_profile(
	*,
	profile_name: str | None = None,
	column_mapping: dict[str, Any] | str | None = None,
) -> USBColumnProfile:
	"""Resolve a validated ``USBColumnProfile`` from a named profile and/or explicit mapping dict."""
	base_name = (profile_name or "").strip() or "generic_zk_attlog"
	if base_name not in USB_COLUMN_PROFILES:
		frappe.throw(_("Unknown USB column profile '{0}'.").format(base_name))
	base = USB_COLUMN_PROFILES[base_name]

	if column_mapping is None or column_mapping == "":
		return base

	if isinstance(column_mapping, str):
		try:
			parsed_map = json.loads(column_mapping)
		except Exception:
			frappe.throw(_("Invalid JSON in column_mapping."))
	elif isinstance(column_mapping, dict):
		parsed_map = column_mapping
	else:
		frappe.throw(_("column_mapping must be a JSON object or dictionary."))

	if not isinstance(parsed_map, dict):
		frappe.throw(_("column_mapping must be a JSON object or dictionary."))

	allowed_keys = {
		"name",
		"delimiter_mode",
		"user_id_index",
		"timestamp_index",
		"verify_type_index",
		"punch_state_index",
		"device_timezone",
	}
	unknown_keys = set(parsed_map.keys()) - allowed_keys
	if unknown_keys:
		frappe.throw(_("Unsupported column_mapping keys: {0}").format(", ".join(sorted(unknown_keys))))

	def _opt_int(key: str, default: int | None) -> int | None:
		if key not in parsed_map:
			return default
		val = parsed_map[key]
		if val is None or val == "":
			return None
		if isinstance(val, bool) or not isinstance(val, int):
			try:
				return int(val)
			except (TypeError, ValueError):
				frappe.throw(_("Column index '{0}' must be an integer.").format(key))
		return val

	def _req_int(key: str, default: int) -> int:
		val = _opt_int(key, default)
		if val is None:
			frappe.throw(_("Column index '{0}' cannot be empty.").format(key))
		return val

	try:
		return USBColumnProfile(
			name=str(parsed_map.get("name") or f"{base.name}_custom").strip(),
			delimiter_mode=str(parsed_map.get("delimiter_mode") or base.delimiter_mode).strip(),
			user_id_index=_req_int("user_id_index", base.user_id_index),
			timestamp_index=_req_int("timestamp_index", base.timestamp_index),
			verify_type_index=_opt_int("verify_type_index", base.verify_type_index),
			punch_state_index=_opt_int("punch_state_index", base.punch_state_index),
			device_timezone=str(parsed_map.get("device_timezone") or base.device_timezone).strip(),
		)
	except ValueError as exc:
		frappe.throw(_("Invalid USB column mapping: {0}").format(str(exc)))


def validate_usb_extension(file_name: str) -> str:
	"""Validate that ``file_name`` uses an explicitly permitted plain-text log extension."""
	clean_name = os.path.basename((file_name or "").strip())
	if not clean_name:
		frappe.throw(_("A valid attendance file name is required."))

	_stem, ext = os.path.splitext(clean_name)
	ext_lower = ext.lower()

	if ext_lower in EXCEL_EXTENSIONS:
		frappe.throw(
			_(
				"Unsupported file format '{0}'. SSR Excel / spreadsheet exports are not supported; "
				"export the raw attendance text log (.dat or .txt) instead."
			).format(ext_lower)
		)

	if ext_lower not in ALLOWED_USB_EXTENSIONS:
		frappe.throw(
			_("Unsupported file extension '{0}'. Only plain-text attendance logs ({1}) are allowed.").format(
				ext_lower or "<none>",
				", ".join(sorted(ALLOWED_USB_EXTENSIONS)),
			)
		)
	return ext_lower


def resolve_safe_site_file_path(file_url: str, *, is_private: bool | int = 0) -> str:
	"""Resolve a Frappe local ``file_url`` strictly inside the site's public/private files root.

	Prevents directory traversal (``..``), null-byte injection, symlink escapes,
	and arbitrary filesystem reads.
	"""
	raw_url = (file_url or "").strip()
	if not raw_url:
		frappe.throw(_("File URL is required."))
	if "\x00" in raw_url or "\\" in raw_url:
		frappe.throw(_("Invalid characters in File URL."), frappe.PermissionError)
	if raw_url.startswith(("http://", "https://", "ftp://", "file://")):
		frappe.throw(_("Remote or external File URLs are not permitted for USB attendance import."))

	if raw_url.startswith("/private/files/"):
		rel_path = raw_url[len("/private/files/") :]
		allowed_root = os.path.realpath(frappe.get_site_path("private", "files"))
	elif raw_url.startswith("/files/"):
		rel_path = raw_url[len("/files/") :]
		allowed_root = os.path.realpath(frappe.get_site_path("public", "files"))
	else:
		frappe.throw(
			_("File URL must point to a local site file under /files/ or /private/files/."),
			frappe.PermissionError,
		)

	if not rel_path or rel_path.startswith("/") or ".." in rel_path.split("/"):
		frappe.throw(_("Path traversal detected in File URL."), frappe.PermissionError)

	candidate_path = os.path.join(allowed_root, rel_path)
	real_path = os.path.realpath(candidate_path)

	try:
		common = os.path.commonpath([allowed_root, real_path])
	except ValueError:
		frappe.throw(_("Resolved file path escapes allowed site files directory."), frappe.PermissionError)

	if common != allowed_root or real_path == allowed_root:
		frappe.throw(_("Resolved file path escapes allowed site files directory."), frappe.PermissionError)

	if not os.path.isfile(real_path):
		frappe.throw(_("Attendance file does not exist on disk."))

	return real_path


def _load_authorized_file_doc(
	*,
	file_url: str | None = None,
	file_name: str | None = None,
) -> Any:
	"""Load a Frappe ``File`` doc and strictly verify the calling user's read permissions."""
	doc_name: str | None = None
	if file_name and str(file_name).strip():
		clean_ref = str(file_name).strip()
		if frappe.db.exists("File", clean_ref):
			doc_name = clean_ref
		else:
			doc_name = frappe.db.get_value("File", {"file_name": clean_ref}, "name")
	elif file_url and str(file_url).strip():
		clean_url = str(file_url).strip()
		# Pre-check raw URL for traversal/external URLs even before DB lookup.
		if "\x00" in clean_url or "\\" in clean_url or ".." in clean_url.split("/"):
			frappe.throw(_("Path traversal detected in File URL."), frappe.PermissionError)
		if clean_url.startswith(("http://", "https://", "ftp://", "file://")):
			frappe.throw(_("Remote or external File URLs are not permitted for USB attendance import."))
		if not clean_url.startswith(("/files/", "/private/files/")):
			frappe.throw(
				_("File URL must point to a local site file under /files/ or /private/files/."),
				frappe.PermissionError,
			)
		doc_name = frappe.db.get_value("File", {"file_url": clean_url}, "name")
	else:
		frappe.throw(_("Either file_url or file_name (Frappe File document) is required."))

	if not doc_name:
		frappe.throw(_("File document was not found or is not registered in Frappe File manager."))

	file_doc = frappe.get_doc("File", doc_name)

	if cint(getattr(file_doc, "is_folder", 0)):
		frappe.throw(_("Folders cannot be imported as attendance files."))
	if getattr(file_doc, "is_remote_file", False):
		frappe.throw(_("Remote files are not permitted for USB attendance import."))

	# Enforce Frappe's File read & private-file downloadability checks for the current user.
	if frappe.session.user != "Administrator":
		can_read = bool(frappe.has_permission("File", ptype="read", doc=file_doc))
		can_download = bool(file_doc.is_downloadable())
		if not (can_read and can_download):
			frappe.throw(
				_("You do not have permission to read File '{0}'.").format(file_doc.name),
				frappe.PermissionError,
			)

	return file_doc


def _validate_and_decode_text_bytes(raw_bytes: bytes, *, max_bytes: int = MAX_USB_FILE_BYTES) -> str:
	"""Validate size, reject binary/Excel payloads, and strictly decode UTF-8 text."""
	if not raw_bytes:
		frappe.throw(_("Uploaded attendance file is empty."))

	if len(raw_bytes) > max_bytes:
		frappe.throw(
			_("Attendance file size ({0} bytes) exceeds maximum allowed limit ({1} bytes).").format(
				len(raw_bytes), max_bytes
			)
		)

	for signature, description in _BINARY_MAGIC_SIGNATURES:
		if raw_bytes.startswith(signature):
			frappe.throw(
				_("Unsupported binary format detected ({0}). Only plain-text ZKTeco attendance logs (.dat/.txt) are supported.").format(
					description
				)
			)

	if b"\x00" in raw_bytes:
		frappe.throw(
			_("Unsupported binary content detected (contains null bytes). Only plain-text attendance logs are supported.")
		)

	try:
		text = raw_bytes.decode("utf-8-sig")
	except UnicodeDecodeError:
		frappe.throw(
			_("Attendance file is not valid UTF-8 plain text; binary or incompatible encoding is rejected.")
		)

	stripped_head = text.lstrip()[:64].lower()
	if stripped_head.startswith(("<?xml", "<html", "<!doctype", "{", "[")):
		frappe.throw(_("Unsupported structured format (XML/HTML/JSON). Expected tab or whitespace attendance log."))

	return text


def _tokenize_attendance_line(raw_line: str, delimiter_mode: str) -> list[str]:
	"""Split a single line into logical columns with strict delimiter handling.

	- In ``tab`` mode (or ``auto`` when ``\\t`` is present): splits on ``\\t`` so
	  ``YYYY-MM-DD HH:MM:SS`` stays a single timestamp column.
	- In ``whitespace`` mode (or ``auto`` without ``\\t``): splits on whitespace
	  and merges adjacent ``YYYY-MM-DD`` + ``HH:MM:SS`` tokens into a single
	  logical timestamp column so column indices remain uniform across formats.
	"""
	if delimiter_mode == "tab" or (delimiter_mode == "auto" and "\t" in raw_line):
		if "\t" not in raw_line:
			raise ValueError("Expected tab-delimited fields.")
		return [cell.strip() for cell in raw_line.split("\t")]

	parts = raw_line.split()
	if not parts:
		return []

	merged: list[str] = []
	idx = 0
	while idx < len(parts):
		if (
			idx + 1 < len(parts)
			and _DATE_TOKEN_RE.match(parts[idx])
			and _TIME_TOKEN_RE.match(parts[idx + 1])
		):
			merged.append(f"{parts[idx]} {parts[idx + 1]}")
			idx += 2
		else:
			merged.append(parts[idx])
			idx += 1
	return merged


def _parse_strict_timestamp(raw_token: str) -> datetime:
	match = _DATETIME_TOKEN_RE.match((raw_token or "").strip())
	if not match:
		raise ValueError(f"Unsupported or ambiguous timestamp format: {raw_token!r}")
	date_part, time_part = match.group(1), match.group(2)
	return datetime.strptime(f"{date_part} {time_part}", "%Y-%m-%d %H:%M:%S")


def _parse_optional_code(tokens: list[str], index: int | None, label: str) -> int:
	if index is None or index >= len(tokens):
		return 0
	raw = tokens[index].strip()
	if raw == "":
		return 0
	if not _INT_TOKEN_RE.match(raw):
		raise ValueError(f"Non-integer {label} value '{raw}' at column {index}")
	return int(raw)


def parse_usb_attendance_text(
	text: str,
	*,
	device_serial_number: str,
	profile: USBColumnProfile | None = None,
	site_timezone: str | None = None,
	reference_now: datetime | None = None,
	max_rows: int = MAX_USB_IMPORT_ROWS,
) -> tuple[list[ParsedUSBLine], int, int, list[str]]:
	"""Parse plain-text ZKTeco attendance lines using an isolated ``USBColumnProfile``.

	Returns ``(parsed_rows, total_non_empty_lines, malformed_count, warnings)``.
	"""
	active_profile = profile or USB_COLUMN_PROFILES["generic_zk_attlog"]
	resolved_site_tz = site_timezone or get_site_timezone_name()
	site_now = normalize_punch_time(reference_now or now_datetime())
	max_valid_dt = site_now + MAX_FUTURE_RECORD_DRIFT
	clean_sn = (device_serial_number or "").strip()
	if not clean_sn:
		frappe.throw(_("Biometric Device Serial Number is required for USB import."))

	raw_lines = text.splitlines()
	non_empty_entries = [
		(idx + 1, line)
		for idx, line in enumerate(raw_lines)
		if line.strip()
	]
	total_non_empty = len(non_empty_entries)
	if total_non_empty == 0:
		frappe.throw(_("Attendance file contains no data lines."))

	if total_non_empty > max_rows:
		frappe.throw(
			_("Attendance file contains {0} rows, exceeding maximum allowed limit of {1} rows per import.").format(
				total_non_empty, max_rows
			)
		)

	parsed_rows: list[ParsedUSBLine] = []
	malformed_count = 0
	warnings: list[str] = []

	for line_number, raw_line in non_empty_entries:
		if _CTRL_CHAR_RE.search(raw_line):
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(f"Line {line_number}: contains invalid control characters; skipped.")
			continue

		try:
			tokens = _tokenize_attendance_line(raw_line, active_profile.delimiter_mode)
		except ValueError as exc:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(f"Line {line_number}: {exc}")
			continue

		required_max_idx = max(active_profile.user_id_index, active_profile.timestamp_index)
		if len(tokens) <= required_max_idx:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(
					f"Line {line_number}: expected at least {required_max_idx + 1} columns, got {len(tokens)}."
				)
			continue

		clean_pin = tokens[active_profile.user_id_index].strip()
		if not clean_pin or len(clean_pin) > 64 or "," in clean_pin:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(f"Line {line_number}: invalid or empty device_user_id.")
			continue

		raw_ts = tokens[active_profile.timestamp_index].strip()
		try:
			naive_wall = _parse_strict_timestamp(raw_ts)
			device_wall_aware = localize_device_wall_time(
				naive_wall, device_timezone=active_profile.device_timezone
			)
			punch_time_site = device_time_to_site_naive(
				device_wall_aware,
				device_timezone=active_profile.device_timezone,
				site_timezone=resolved_site_tz,
			)
		except ValueError as exc:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(f"Line {line_number} (PIN {clean_pin}): {exc}")
			continue

		if punch_time_site < MIN_VALID_PUNCH_DATETIME:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(
					f"Line {line_number} (PIN {clean_pin}): timestamp {format_punch_time(punch_time_site)} "
					f"predates {MIN_VALID_PUNCH_DATETIME.year}; skipped."
				)
			continue

		if punch_time_site > max_valid_dt:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(
					f"Line {line_number} (PIN {clean_pin}): future timestamp {format_punch_time(punch_time_site)} "
					"exceeds +24h tolerance; skipped."
				)
			continue

		try:
			punch_state_code = _parse_optional_code(tokens, active_profile.punch_state_index, "punch_state_code")
			verify_type_code = _parse_optional_code(tokens, active_profile.verify_type_index, "verify_type_code")
		except ValueError as exc:
			malformed_count += 1
			if len(warnings) < 20:
				warnings.append(f"Line {line_number} (PIN {clean_pin}): {exc}")
			continue

		punch_uid = compute_punch_uid(clean_sn, clean_pin, punch_time_site)
		parsed_rows.append(
			ParsedUSBLine(
				line_number=line_number,
				raw_line=raw_line,
				device_user_id=clean_pin,
				device_wall_time=device_wall_aware,
				punch_time_site=punch_time_site,
				punch_state_code=punch_state_code,
				verify_type_code=verify_type_code,
				punch_uid=punch_uid,
				tokens=tuple(tokens),
			)
		)

	return parsed_rows, total_non_empty, malformed_count, warnings


def _find_existing_punch_uids(candidate_uids: list[str]) -> set[str]:
	existing: set[str] = set()
	if not candidate_uids:
		return existing

	for start in range(0, len(candidate_uids), DEDUP_CHUNK_SIZE):
		chunk = candidate_uids[start : start + DEDUP_CHUNK_SIZE]
		placeholders = ", ".join(["%s"] * len(chunk))
		rows = frappe.db.sql(
			f"SELECT `name` FROM `tabBiometric Punch Log` WHERE `name` IN ({placeholders})",
			tuple(chunk),
		)
		existing.update(row[0] for row in rows)
	return existing


def _stage_usb_punch(
	*,
	device: Any,
	row: ParsedUSBLine,
	file_name: str,
	file_sha256: str,
	profile: USBColumnProfile,
	site_timezone: str,
) -> str:
	"""Insert one Pending ``Biometric Punch Log`` guarded by a per-record MariaDB savepoint."""
	sp_name = f"usb_stage_{secrets.token_hex(6)}"
	frappe.db.sql(f"SAVEPOINT `{sp_name}`")
	try:
		raw_payload_dict = {
			"source": SOURCE_CHANNEL_USB_IMPORT,
			"file_name": file_name,
			"file_sha256": file_sha256,
			"line_number": row.line_number,
			"raw_line": row.raw_line,
			"profile": profile.name,
			"device_serial_number": (device.serial_number or "").strip(),
			"device_user_id": row.device_user_id,
			"device_wall_time": row.device_wall_time.isoformat(),
			"device_timezone": profile.device_timezone,
			"site_punch_time": format_punch_time(row.punch_time_site),
			"site_timezone": site_timezone,
			"punch_state_code": row.punch_state_code,
			"verify_type_code": row.verify_type_code,
			"column_mapping": {
				"delimiter_mode": profile.delimiter_mode,
				"user_id_index": profile.user_id_index,
				"timestamp_index": profile.timestamp_index,
				"verify_type_index": profile.verify_type_index,
				"punch_state_index": profile.punch_state_index,
			},
		}
		raw_payload_json = canonical_json_bytes(raw_payload_dict).decode("utf-8")

		history_json = append_processing_history(
			None,
			{
				"event": "STAGED_FROM_USB_IMPORT",
				"actor": frappe.session.user or "Administrator",
				"device": device.name,
				"file_name": file_name,
				"file_sha256": file_sha256,
				"line_number": row.line_number,
				"status": PUNCH_STATUS_PENDING,
				"outcome_code": "STAGED_PENDING",
			},
		)

		doc = frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": row.punch_uid,
				"device": device.name,
				"device_serial_number": (device.serial_number or "").strip(),
				"branch": device.branch,
				"branch_id": (device.branch_id or "").strip(),
				"device_user_id": row.device_user_id,
				"punch_time": row.punch_time_site,
				"punch_state_code": row.punch_state_code,
				"verify_type_code": row.verify_type_code,
				"source_channel": SOURCE_CHANNEL_USB_IMPORT,
				"status": PUNCH_STATUS_PENDING,
				"last_outcome_code": "STAGED_PENDING",
				"raw_payload": raw_payload_json,
				"processing_history": history_json,
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		return "NEW"
	except Exception as exc:
		frappe.db.sql(f"ROLLBACK TO SAVEPOINT `{sp_name}`")
		frappe.db.sql(f"RELEASE SAVEPOINT `{sp_name}`")
		if _is_duplicate_entry_error(exc):
			return "DUPLICATE"
		raise


def _record_usb_run_log(
	*,
	server_role: str,
	branch_id: str,
	device_name: str,
	status: str,
	started_at: datetime,
	duration_ms: int,
	records_fetched: int = 0,
	records_new: int = 0,
	records_failed: int = 0,
	message: str = "",
) -> str:
	doc = frappe.get_doc(
		{
			"doctype": "Attendance Sync Run Log",
			"run_type": RUN_TYPE_USB_IMPORT,
			"server_role": server_role,
			"branch_id": branch_id,
			"device": device_name,
			"status": status,
			"started_at": started_at,
			"duration_ms": max(0, cint(duration_ms)),
			"records_fetched": max(0, cint(records_fetched)),
			"records_new": max(0, cint(records_new)),
			"records_synced": 0,
			"records_failed": max(0, cint(records_failed)),
			"message": redact_sensitive_text(message, max_length=2000),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def import_usb_attendance_from_file(
	device_name: str,
	*,
	file_url: str | None = None,
	file_name: str | None = None,
	profile_name: str | None = None,
	column_mapping: dict[str, Any] | str | None = None,
	reference_now: datetime | None = None,
	site_timezone: str | None = None,
	max_bytes: int = MAX_USB_FILE_BYTES,
	max_rows: int = MAX_USB_IMPORT_ROWS,
	lock_timeout: int = DEFAULT_USB_LOCK_TIMEOUT,
	blocking_lock: bool = False,
) -> USBImportResult:
	"""Validate, parse, deduplicate, and locally stage a Frappe ``File`` USB attendance log.

	Enforces:
	- Server-side ``Local Branch`` role boundary (never creates ``Employee Checkin``).
	- Device-to-branch alignment and Frappe ``Biometric Device`` + ``File`` read permissions.
	- Extension allowlist, path containment, size cap, binary/Excel rejection, and row cap.
	- Per-device site-scoped Redis lock for concurrent import safety.
	- Per-record savepoints + batched duplicate detection + immutable raw-line preservation.
	"""
	started_mono = time.monotonic()
	site_now = normalize_punch_time(reference_now or now_datetime())
	resolved_site_tz = site_timezone or get_site_timezone_name()

	# Enforce Local Branch staging invariant
	config = frappe.get_single("Attendance Sync Config")
	if getattr(config, "server_role", "") != SERVER_ROLE_BRANCH:
		frappe.throw(
			_("USB attendance staging is permitted only when Server Role is '{0}' (current: '{1}').").format(
				SERVER_ROLE_BRANCH,
				getattr(config, "server_role", ""),
			),
			frappe.PermissionError,
		)

	clean_device_name = (device_name or "").strip()
	if not clean_device_name:
		frappe.throw(_("Biometric Device name is required."))
	device = frappe.get_doc("Biometric Device", clean_device_name)

	if frappe.session.user != "Administrator" and not frappe.has_permission("Biometric Device", ptype="read", doc=device):
		frappe.throw(
			_("You do not have permission to access Biometric Device '{0}'.").format(device.name),
			frappe.PermissionError,
		)

	config_branch_id = (getattr(config, "branch_id", "") or "").strip()
	device_branch_id = (getattr(device, "branch_id", "") or "").strip()
	if config_branch_id and device_branch_id != config_branch_id:
		frappe.throw(
			_("Biometric Device '{0}' belongs to Branch ID '{1}', which does not match this server's Branch ID '{2}'.").format(
				device.name,
				device_branch_id,
				config_branch_id,
			),
			frappe.PermissionError,
		)

	profile = resolve_column_profile(profile_name=profile_name, column_mapping=column_mapping)
	file_doc = _load_authorized_file_doc(file_url=file_url, file_name=file_name)

	actual_file_name = (getattr(file_doc, "file_name", "") or os.path.basename(file_doc.file_url or "")).strip()
	validate_usb_extension(actual_file_name)
	real_path = resolve_safe_site_file_path(file_doc.file_url, is_private=getattr(file_doc, "is_private", 0))

	# Enforce size limit before reading full file into memory
	disk_size = os.path.getsize(real_path)
	if disk_size == 0:
		frappe.throw(_("Uploaded attendance file is empty."))
	if disk_size > max_bytes:
		frappe.throw(
			_("Attendance file size ({0} bytes) exceeds maximum allowed limit ({1} bytes).").format(
				disk_size, max_bytes
			)
		)

	with open(real_path, "rb") as handle:
		raw_bytes = handle.read(max_bytes + 1)

	text = _validate_and_decode_text_bytes(raw_bytes, max_bytes=max_bytes)
	file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

	parsed_rows, total_lines, malformed_count, warnings = parse_usb_attendance_text(
		text,
		device_serial_number=device.serial_number,
		profile=profile,
		site_timezone=resolved_site_tz,
		reference_now=site_now,
		max_rows=max_rows,
	)

	if not parsed_rows:
		duration_ms = int((time.monotonic() - started_mono) * 1000)
		err_msg = (
			f"UNSUPPORTED_OR_MALFORMED_FILE: 0 of {total_lines} lines parsed cleanly under profile "
			f"'{profile.name}'. " + (" | ".join(warnings[:3]))
		)
		run_log = _record_usb_run_log(
			server_role=config.server_role,
			branch_id=device_branch_id,
			device_name=device.name,
			status="Failed",
			started_at=site_now,
			duration_ms=duration_ms,
			records_fetched=total_lines,
			records_new=0,
			records_failed=malformed_count,
			message=err_msg,
		)
		return USBImportResult(
			device=device.name,
			branch_id=device_branch_id,
			file_name=actual_file_name,
			file_sha256=file_sha256,
			profile_name=profile.name,
			status="Failed",
			outcome_code="UNSUPPORTED_OR_MALFORMED_FILE",
			total_lines=total_lines,
			records_parsed=0,
			records_new=0,
			records_duplicate=0,
			records_failed=malformed_count,
			duration_ms=duration_ms,
			run_log=run_log,
			error_message=redact_sensitive_text(err_msg),
			warnings=warnings,
		)

	with site_redis_lock(
		f"usb_import::{device.name}",
		timeout=max(10, cint(lock_timeout)),
		blocking=blocking_lock,
	) as acquired:
		if not acquired:
			return USBImportResult(
				device=device.name,
				branch_id=device_branch_id,
				file_name=actual_file_name,
				file_sha256=file_sha256,
				profile_name=profile.name,
				status="Skipped",
				outcome_code="LOCK_CONTENDED",
				total_lines=total_lines,
				records_parsed=len(parsed_rows),
				duration_ms=int((time.monotonic() - started_mono) * 1000),
				warnings=warnings,
			)

		# Deduplicate within the same uploaded file first, preserving first occurrence
		unique_rows: list[ParsedUSBLine] = []
		seen_in_file: set[str] = set()
		in_file_duplicates = 0
		for row in parsed_rows:
			if row.punch_uid in seen_in_file:
				in_file_duplicates += 1
				continue
			seen_in_file.add(row.punch_uid)
			unique_rows.append(row)

		existing_uids = _find_existing_punch_uids([r.punch_uid for r in unique_rows])
		records_new = 0
		records_duplicate = in_file_duplicates
		insert_failures = 0

		for row in unique_rows:
			if row.punch_uid in existing_uids:
				records_duplicate += 1
				continue

			try:
				stage_outcome = _stage_usb_punch(
					device=device,
					row=row,
					file_name=actual_file_name,
					file_sha256=file_sha256,
					profile=profile,
					site_timezone=resolved_site_tz,
				)
				if stage_outcome == "NEW":
					records_new += 1
				else:
					records_duplicate += 1
				existing_uids.add(row.punch_uid)
			except Exception as exc:
				insert_failures += 1
				if len(warnings) < 20:
					warnings.append(
						f"Line {row.line_number} ({row.punch_uid}): failed staging — "
						f"{redact_sensitive_text(str(exc), max_length=200)}"
					)

		records_failed = malformed_count + insert_failures
		run_status = "Success" if records_failed == 0 else "Partial"
		outcome_code = "USB_IMPORT_SUCCESS" if run_status == "Success" else "USB_IMPORT_PARTIAL"

		if records_new > 0:
			current_total = cint(frappe.db.get_value("Biometric Device", device.name, "total_punches_ingested") or 0)
			frappe.db.set_value(
				"Biometric Device",
				device.name,
				"total_punches_ingested",
				current_total + records_new,
				update_modified=True,
			)

		summary_parts = [
			f"file={actual_file_name}",
			f"sha256={file_sha256[:12]}",
			f"profile={profile.name}",
			f"lines={total_lines}",
			f"new={records_new}",
			f"dup={records_duplicate}",
			f"failed={records_failed}",
		]
		if warnings:
			summary_parts.append("warnings=" + " | ".join(warnings[:5]))
		summary_msg = redact_sensitive_text("; ".join(summary_parts), max_length=2000)

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_log = _record_usb_run_log(
			server_role=config.server_role,
			branch_id=device_branch_id,
			device_name=device.name,
			status=run_status,
			started_at=site_now,
			duration_ms=duration_ms,
			records_fetched=total_lines,
			records_new=records_new,
			records_failed=records_failed,
			message=summary_msg,
		)

		return USBImportResult(
			device=device.name,
			branch_id=device_branch_id,
			file_name=actual_file_name,
			file_sha256=file_sha256,
			profile_name=profile.name,
			status=run_status,
			outcome_code=outcome_code,
			total_lines=total_lines,
			records_parsed=len(parsed_rows),
			records_new=records_new,
			records_duplicate=records_duplicate,
			records_failed=records_failed,
			duration_ms=duration_ms,
			run_log=run_log,
			warnings=warnings,
		)


@frappe.whitelist()
def import_usb_attendance_file(
	device_name: str,
	file_url: str | None = None,
	file_name: str | None = None,
	profile_name: str | None = None,
	column_mapping: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""System Manager / HR Manager endpoint to import an uploaded USB attendance text log."""
	_assert_usb_import_authorized()
	return import_usb_attendance_from_file(
		device_name,
		file_url=file_url,
		file_name=file_name,
		profile_name=profile_name,
		column_mapping=column_mapping,
	).to_dict()
