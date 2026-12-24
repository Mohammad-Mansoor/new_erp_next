# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Zero-copy ZKTeco binary attendance & user buffer parser (isolated from pyzk).

This module implements pure, read-only parsing over raw ``bytes`` buffers
retrieved by ``pyzk``'s transport layer (``conn.read_with_buffer(...)``) using
``memoryview`` and ``struct.unpack_from`` — eliminating ``pyzk==0.9``'s
confirmed O(N^2) byte-slicing bottleneck without modifying the installed
``pyzk`` package.

Supported binary layouts (verified against installed ``pyzk==0.9`` source code):
- Attendance logs (``CMD_ATTLOG_RRQ = 13``):
  - ``8``-byte legacy: ``<HB4sB`` (requires user lookup by ``uid``)
  - ``16``-byte compact: ``<I4sBB2sI`` (uses user lookup by ``user_id``)
  - ``40``-byte standard TFT: ``<H24sB4sB8s`` (self-contained ``user_id``; skips user fetch)
- Enrolled users (``CMD_USERTEMP_RRQ = 9``, ``FCT_USER = 5``):
  - ``28``-byte legacy: ``<HB5s8sIxBhI``
  - ``72``-byte standard: ``<HB8s24sIx7sx24s``

Hardware verification disclaimer (UNVERIFIED FOR ZKTeco K70):
- Physical ZKTeco K70 firmware has NOT been probed yet.
- Which specific binary layout a physical K70 unit emits, as well as the exact
  wire semantics of ``punch`` vs ``status``, remain **UNVERIFIED**.
- Unknown or ambiguous layouts are rejected explicitly rather than silently
  falling back to 40-byte (or 72-byte) unpacking.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# Protocol command constants verified against installed zk/const.py
CMD_USERTEMP_RRQ = 9
CMD_ATTLOG_RRQ = 13
FCT_USER = 5

SUPPORTED_ATTENDANCE_LAYOUTS: tuple[int, ...] = (8, 16, 40)
VALID_ATTENDANCE_LAYOUT_MODES = frozenset({"auto", "8", "16", "40"})

SUPPORTED_USER_LAYOUTS: tuple[int, ...] = (28, 72)
VALID_USER_LAYOUT_MODES = frozenset({"auto", "28", "72"})

DEFAULT_MAX_MIDPOLL_DELTA = 10

_U32_LE = struct.Struct("<I")
_ATT_8_STRUCT = struct.Struct("<HB4sB")
_ATT_16_STRUCT = struct.Struct("<I4sBB2sI")
_ATT_40_STRUCT = struct.Struct("<H24sB4sBI4s")

_USER_28_STRUCT = struct.Struct("<HB5s8sIxBhI")
_USER_72_STRUCT = struct.Struct("<HB8s24sIx7sx24s")


class ZKProtocolParseError(ValueError):
	"""Structured binary protocol parsing error with deterministic outcome_code."""

	def __init__(self, message: str, *, outcome_code: str = "DEVICE_PROTOCOL_ERROR"):
		super().__init__(message)
		self.outcome_code = outcome_code


@dataclass(frozen=True)
class ParsedDeviceUser:
	"""Normalized user record decoded from a 28-byte or 72-byte ZKTeco user buffer."""

	uid: int
	user_id: str
	name: str
	privilege: int
	card: int
	group_id: str


@dataclass(frozen=True)
class UserLookupIndex:
	"""O(1) dictionary-indexed view of parsed enrolled device users."""

	users: tuple[ParsedDeviceUser, ...] = ()
	by_uid: dict[int, ParsedDeviceUser] = field(default_factory=dict)
	by_user_id: dict[str, ParsedDeviceUser] = field(default_factory=dict)
	record_size: int = 0

	@classmethod
	def from_users(cls, users: list[ParsedDeviceUser] | tuple[ParsedDeviceUser, ...], *, record_size: int = 0) -> UserLookupIndex:
		by_uid: dict[int, ParsedDeviceUser] = {}
		by_user_id: dict[str, ParsedDeviceUser] = {}
		for user in users:
			if user.uid not in by_uid:
				by_uid[user.uid] = user
			if user.user_id and user.user_id not in by_user_id:
				by_user_id[user.user_id] = user
		return cls(
			users=tuple(users),
			by_uid=by_uid,
			by_user_id=by_user_id,
			record_size=record_size,
		)


@dataclass(frozen=True)
class ParsedAttendanceRecord:
	"""Zero-copy decoded attendance record matching PyZK output semantics + diagnostics."""

	uid: int | str
	user_id: str
	timestamp: datetime | None
	status: int
	punch: int
	record_size: int
	workcode: int | None = None
	user_resolved: bool = True
	raw_timestamp_hex: str = ""
	timestamp_decode_error: str | None = None


@dataclass(frozen=True)
class AttendanceParseResult:
	"""Structured result of decoding a raw ZKTeco attendance buffer."""

	record_size: int
	total_size: int
	records: list[ParsedAttendanceRecord]
	invalid_timestamp_count: int = 0
	used_user_table: bool = False


def encode_zk_time(ts: datetime) -> int:
	"""Encode a datetime using ZKTeco's 32-bit packed timestamp formula (zkemsdk.c)."""
	return (
		((ts.year % 100) * 12 * 31 + ((ts.month - 1) * 31) + ts.day - 1) * 86400
		+ (ts.hour * 60 + ts.minute) * 60
		+ ts.second
	)


def decode_zk_time_int(encoded: int) -> tuple[datetime | None, str | None]:
	"""Decode a 32-bit packed ZKTeco timestamp safely without throwing on invalid dates."""
	t = int(encoded)
	second = t % 60
	t //= 60
	minute = t % 60
	t //= 60
	hour = t % 24
	t //= 24
	day = t % 31 + 1
	t //= 31
	month = t % 12 + 1
	t //= 12
	year = t + 2000

	try:
		return datetime(year, month, day, hour, minute, second), None
	except ValueError as exc:
		return None, f"Invalid decoded date ({year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}): {exc}"


def decode_zk_time_bytes(raw_4b: bytes) -> tuple[datetime | None, str, str | None]:
	"""Decode 4 little-endian timestamp bytes; returns ``(dt_or_none, raw_hex, error_or_none)``."""
	if len(raw_4b) != 4:
		return None, raw_4b.hex(), f"Expected 4 timestamp bytes, got {len(raw_4b)}"
	encoded = _U32_LE.unpack(raw_4b)[0]
	dt, err = decode_zk_time_int(encoded)
	return dt, raw_4b.hex(), err


def _decode_cstr(raw: bytes, encoding: str) -> str:
	nul_idx = raw.find(b"\x00")
	trimmed = raw[:nul_idx] if nul_idx != -1 else raw
	return trimmed.decode(encoding, errors="ignore")


def _is_attendance_record_structurally_plausible(payload: memoryview, offset: int, record_size: int) -> bool:
	"""Verify structural plausibility of a single record at ``offset`` for mid-poll disambiguation."""
	if record_size == 8:
		_uid, _status, raw_ts, _punch = _ATT_8_STRUCT.unpack_from(payload, offset)
		dt, _hex, err = decode_zk_time_bytes(raw_ts)
		return err is None and dt is not None and 2000 <= dt.year <= 2099

	if record_size == 16:
		_user_id_int, raw_ts, _status, _punch, _res, _wc = _ATT_16_STRUCT.unpack_from(payload, offset)
		dt, _hex, err = decode_zk_time_bytes(raw_ts)
		return err is None and dt is not None and 2000 <= dt.year <= 2099

	if record_size == 40:
		_uid, raw_user_id, _status, raw_ts, _punch, _workcode, _reserved = _ATT_40_STRUCT.unpack_from(payload, offset)
		dt, _hex, err = decode_zk_time_bytes(raw_ts)
		if err is not None or dt is None or not (2000 <= dt.year <= 2099):
			return False
		nul_idx = raw_user_id.find(b"\x00")
		pin_bytes = raw_user_id[:nul_idx] if nul_idx != -1 else raw_user_id
		if not pin_bytes:
			return False
		return all(0x20 <= b <= 0x7E for b in pin_bytes)

	return False


def _sample_offsets(total_size: int, record_size: int) -> tuple[int, ...]:
	count = total_size // record_size
	if count <= 0:
		return ()
	if count == 1:
		return (0,)
	if count == 2:
		return (0, record_size)
	return (0, (count // 2) * record_size, (count - 1) * record_size)


def detect_attendance_record_size(
	payload: memoryview,
	total_size: int,
	*,
	expected_records: int | None,
	layout_mode: str = "auto",
	max_midpoll_delta: int = DEFAULT_MAX_MIDPOLL_DELTA,
) -> int:
	"""Establish an unambiguous supported attendance record size (8, 16, or 40 bytes).

	Never infers a layout merely from divisibility and never silently falls back
	to 40 bytes. Raises ``ZKProtocolParseError`` with explicit ``outcome_code``
	on unknown, truncated, or ambiguous layouts.
	"""
	if layout_mode not in VALID_ATTENDANCE_LAYOUT_MODES:
		raise ZKProtocolParseError(
			f"Unsupported attendance layout_mode '{layout_mode}'. Expected one of {sorted(VALID_ATTENDANCE_LAYOUT_MODES)}.",
			outcome_code="UNSUPPORTED_RECORD_LAYOUT",
		)

	if total_size == 0:
		if expected_records is not None and expected_records > 0:
			raise ZKProtocolParseError(
				f"Device reported {expected_records} attendance records, but attendance buffer total_size is 0.",
				outcome_code="TRUNCATED_ATTENDANCE_BUFFER",
			)
		return 0

	if len(payload) < total_size:
		raise ZKProtocolParseError(
			f"Truncated attendance buffer: header declares {total_size} bytes, but only {len(payload)} payload bytes received.",
			outcome_code="TRUNCATED_ATTENDANCE_BUFFER",
		)

	# Explicit layout selection
	if layout_mode != "auto":
		pinned = int(layout_mode)
		if total_size % pinned != 0:
			raise ZKProtocolParseError(
				f"Attendance buffer total_size ({total_size} bytes) is not aligned to configured {pinned}-byte record layout.",
				outcome_code="UNSUPPORTED_RECORD_LAYOUT",
			)
		return pinned

	# Automatic detection requires expected_records metadata from read_sizes()
	if expected_records is None or expected_records <= 0:
		raise ZKProtocolParseError(
			f"Cannot auto-detect attendance record layout for {total_size}-byte buffer without positive expected_records metadata; "
			"multiple layouts could divide this buffer length. Provide expected_records or configure an explicit layout_mode.",
			outcome_code="AMBIGUOUS_RECORD_LAYOUT",
		)

	# Exact integer ratio from read_sizes() metadata
	if total_size % expected_records == 0:
		exact_size = total_size // expected_records
		if exact_size in SUPPORTED_ATTENDANCE_LAYOUTS:
			return exact_size
		raise ZKProtocolParseError(
			f"Unsupported attendance record size: {exact_size} bytes/record "
			f"(total_size={total_size}, expected_records={expected_records}; supported={SUPPORTED_ATTENDANCE_LAYOUTS}).",
			outcome_code="UNSUPPORTED_RECORD_LAYOUT",
		)

	# Non-integer ratio: check bounded positive mid-poll growth (e.g. 1..10 punches arrived
	# between read_sizes() and read_with_buffer()), requiring both size-delta AND structural match.
	delta_cap = max(1, int(max_midpoll_delta))
	size_delta_candidates: list[int] = []
	plausible_candidates: list[int] = []

	for rs in SUPPORTED_ATTENDANCE_LAYOUTS:
		if total_size % rs != 0:
			continue
		actual_count = total_size // rs
		delta = actual_count - expected_records
		if 0 < delta <= delta_cap:
			size_delta_candidates.append(rs)
			offsets = _sample_offsets(total_size, rs)
			if offsets and all(_is_attendance_record_structurally_plausible(payload, off, rs) for off in offsets):
				plausible_candidates.append(rs)

	if len(plausible_candidates) == 1:
		return plausible_candidates[0]

	if len(plausible_candidates) > 1 or len(size_delta_candidates) > 1:
		raise ZKProtocolParseError(
			f"Ambiguous attendance record layout for total_size={total_size} with expected_records={expected_records} "
			f"(candidates={plausible_candidates or size_delta_candidates}). Configure explicit layout_mode.",
			outcome_code="AMBIGUOUS_RECORD_LAYOUT",
		)

	raise ZKProtocolParseError(
		f"Unsupported or misaligned attendance buffer: total_size={total_size} is incompatible with "
		f"expected_records={expected_records} for supported layouts {SUPPORTED_ATTENDANCE_LAYOUTS}.",
		outcome_code="UNSUPPORTED_RECORD_LAYOUT",
	)


def parse_users_buffer(
	raw_buffer: bytes | bytearray | memoryview,
	*,
	expected_users: int | None,
	layout_mode: str = "auto",
	encoding: str = "UTF-8",
) -> UserLookupIndex:
	"""Zero-copy parser for 28-byte and 72-byte ZKTeco enrolled user buffers.

	Verified strictly against installed ``pyzk==0.9`` (``zk/base.py:1069-1127``).
	"""
	if layout_mode not in VALID_USER_LAYOUT_MODES:
		raise ZKProtocolParseError(
			f"Unsupported user layout_mode '{layout_mode}'. Expected one of {sorted(VALID_USER_LAYOUT_MODES)}.",
			outcome_code="UNSUPPORTED_USER_LAYOUT",
		)

	view = memoryview(raw_buffer)
	if len(view) < 4:
		if expected_users is not None and expected_users > 0:
			raise ZKProtocolParseError(
				f"Truncated user buffer: received only {len(view)} bytes for {expected_users} expected users.",
				outcome_code="TRUNCATED_USER_BUFFER",
			)
		return UserLookupIndex()

	total_size = _U32_LE.unpack_from(view, 0)[0]
	payload = view[4:]

	if total_size == 0:
		if expected_users is not None and expected_users > 0:
			raise ZKProtocolParseError(
				f"Device reported {expected_users} users, but user buffer total_size is 0.",
				outcome_code="TRUNCATED_USER_BUFFER",
			)
		return UserLookupIndex()

	if len(payload) < total_size:
		raise ZKProtocolParseError(
			f"Truncated user buffer: header declares {total_size} bytes, but only {len(payload)} payload bytes received.",
			outcome_code="TRUNCATED_USER_BUFFER",
		)

	if layout_mode != "auto":
		record_size = int(layout_mode)
		if total_size % record_size != 0:
			raise ZKProtocolParseError(
				f"User buffer total_size ({total_size}) is not aligned to configured {record_size}-byte layout.",
				outcome_code="UNSUPPORTED_USER_LAYOUT",
			)
	else:
		if expected_users is None or expected_users <= 0:
			raise ZKProtocolParseError(
				f"Cannot auto-detect user layout for {total_size}-byte buffer without positive expected_users metadata.",
				outcome_code="AMBIGUOUS_USER_LAYOUT",
			)
		if total_size % expected_users != 0:
			raise ZKProtocolParseError(
				f"User buffer total_size ({total_size}) is not evenly divisible by expected_users ({expected_users}).",
				outcome_code="UNSUPPORTED_USER_LAYOUT",
			)
		record_size = total_size // expected_users
		if record_size not in SUPPORTED_USER_LAYOUTS:
			raise ZKProtocolParseError(
				f"Unsupported user record size: {record_size} bytes/user (supported={SUPPORTED_USER_LAYOUTS}).",
				outcome_code="UNSUPPORTED_USER_LAYOUT",
			)

	bounded = payload[:total_size]
	users: list[ParsedDeviceUser] = []

	if record_size == 28:
		unpack_from = _USER_28_STRUCT.unpack_from
		for offset in range(0, total_size, 28):
			uid, privilege, _password, raw_name, card, group_id_byte, _tz, user_id_int = unpack_from(bounded, offset)
			user_id_str = str(user_id_int)
			name = _decode_cstr(raw_name, encoding).strip() or f"NN-{user_id_str}"
			users.append(
				ParsedDeviceUser(
					uid=uid,
					user_id=user_id_str,
					name=name,
					privilege=privilege,
					card=card,
					group_id=str(group_id_byte),
				)
			)
	else:
		unpack_from = _USER_72_STRUCT.unpack_from
		for offset in range(0, total_size, 72):
			uid, privilege, _password, raw_name, card, raw_group_id, raw_user_id = unpack_from(bounded, offset)
			user_id_str = _decode_cstr(raw_user_id, encoding)
			name = _decode_cstr(raw_name, encoding).strip() or f"NN-{user_id_str}"
			group_id = _decode_cstr(raw_group_id, encoding).strip()
			users.append(
				ParsedDeviceUser(
					uid=uid,
					user_id=user_id_str,
					name=name,
					privilege=privilege,
					card=card,
					group_id=group_id,
				)
			)

	return UserLookupIndex.from_users(users, record_size=record_size)


def parse_attendance_buffer(
	raw_buffer: bytes | bytearray | memoryview,
	*,
	expected_records: int | None,
	layout_mode: str = "auto",
	user_index: UserLookupIndex | None = None,
	user_loader: Callable[[], UserLookupIndex] | None = None,
	encoding: str = "UTF-8",
	max_midpoll_delta: int = DEFAULT_MAX_MIDPOLL_DELTA,
) -> AttendanceParseResult:
	"""Decode a raw ZKTeco ``CMD_ATTLOG_RRQ`` buffer in O(N) time with zero byte slicing.

	- Lazy user loading: ``user_loader()`` is invoked ONLY for 8-byte and 16-byte
	  layouts (and never for 40-byte records).
	- Invalid packed timestamps never abort sibling records; they are recorded
	  with ``timestamp=None``, ``raw_timestamp_hex``, and ``timestamp_decode_error``.
	"""
	view = memoryview(raw_buffer)
	if len(view) < 4:
		if expected_records is not None and expected_records > 0:
			raise ZKProtocolParseError(
				f"Truncated attendance buffer: received only {len(view)} bytes for {expected_records} expected records.",
				outcome_code="TRUNCATED_ATTENDANCE_BUFFER",
			)
		return AttendanceParseResult(record_size=0, total_size=0, records=[])

	total_size = _U32_LE.unpack_from(view, 0)[0]
	payload = view[4:]

	record_size = detect_attendance_record_size(
		payload,
		total_size,
		expected_records=expected_records,
		layout_mode=layout_mode,
		max_midpoll_delta=max_midpoll_delta,
	)
	if record_size == 0 or total_size == 0:
		return AttendanceParseResult(record_size=0, total_size=0, records=[])

	bounded = payload[:total_size]
	records: list[ParsedAttendanceRecord] = []
	invalid_ts_count = 0
	used_user_table = False

	if record_size == 8:
		resolved_index = user_index if user_index is not None else (user_loader() if user_loader else UserLookupIndex())
		used_user_table = True
		by_uid = resolved_index.by_uid
		unpack_from = _ATT_8_STRUCT.unpack_from

		for offset in range(0, total_size, 8):
			uid, status, raw_ts, punch = unpack_from(bounded, offset)
			dt, ts_hex, ts_err = decode_zk_time_bytes(raw_ts)
			if ts_err is not None:
				invalid_ts_count += 1
			matched = by_uid.get(uid)
			if matched is not None:
				user_id = matched.user_id
				user_resolved = True
			else:
				user_id = str(uid)
				user_resolved = False

			records.append(
				ParsedAttendanceRecord(
					uid=uid,
					user_id=user_id,
					timestamp=dt,
					status=status,
					punch=punch,
					record_size=8,
					user_resolved=user_resolved,
					raw_timestamp_hex=ts_hex,
					timestamp_decode_error=ts_err,
				)
			)

	elif record_size == 16:
		resolved_index = user_index if user_index is not None else (user_loader() if user_loader else UserLookupIndex())
		used_user_table = True
		by_user_id = resolved_index.by_user_id
		unpack_from = _ATT_16_STRUCT.unpack_from

		for offset in range(0, total_size, 16):
			user_id_int, raw_ts, status, punch, _reserved, workcode = unpack_from(bounded, offset)
			dt, ts_hex, ts_err = decode_zk_time_bytes(raw_ts)
			if ts_err is not None:
				invalid_ts_count += 1
			user_id_str = str(user_id_int)
			matched = by_user_id.get(user_id_str)
			if matched is not None:
				uid_out: int | str = matched.uid
				user_id_out = matched.user_id
				user_resolved = True
			else:
				uid_out = user_id_str
				user_id_out = user_id_str
				user_resolved = False

			records.append(
				ParsedAttendanceRecord(
					uid=uid_out,
					user_id=user_id_out,
					timestamp=dt,
					status=status,
					punch=punch,
					record_size=16,
					workcode=workcode,
					user_resolved=user_resolved,
					raw_timestamp_hex=ts_hex,
					timestamp_decode_error=ts_err,
				)
			)

	else:  # record_size == 40
		unpack_from = _ATT_40_STRUCT.unpack_from
		for offset in range(0, total_size, 40):
			uid, raw_user_id, status, raw_ts, punch, workcode, _reserved = unpack_from(bounded, offset)
			dt, ts_hex, ts_err = decode_zk_time_bytes(raw_ts)
			if ts_err is not None:
				invalid_ts_count += 1
			user_id = _decode_cstr(raw_user_id, encoding)

			records.append(
				ParsedAttendanceRecord(
					uid=uid,
					user_id=user_id,
					timestamp=dt,
					status=status,
					punch=punch,
					record_size=40,
					workcode=workcode if workcode else None,
					user_resolved=True,
					raw_timestamp_hex=ts_hex,
					timestamp_decode_error=ts_err,
				)
			)

	return AttendanceParseResult(
		record_size=record_size,
		total_size=total_size,
		records=records,
		invalid_timestamp_count=invalid_ts_count,
		used_user_table=used_user_table,
	)
