# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Protocol-independent biometric device adapter layer (target device: ZKTeco K70).

Architectural boundaries:
- Strictly READ-ONLY device surface: mutating or destructive device commands
  (``disable_device``, ``clear_attendance``, ``clear_data``, ``set_time``,
  ``set_user``, ``delete_user``, ``restart``, ``poweroff``) are intentionally
  excluded from the adapter contract.
- Hardware compatibility disclaimer (UNVERIFIED):
  ``pyzk==0.9`` compatibility with physical ZKTeco K70 / K70 Pro firmware
  (TCP vs UDP framing, Comm Key auth response codes, binary attendance record
  layout, ``read_sizes()`` offsets, punch-state vs verify-type mapping, and
  large-log retrieval latency/memory) is UNVERIFIED until the deferred
  read-only physical hardware probe (Step 2.3).
"""

from __future__ import annotations

import ipaddress
import re
import socket
import struct
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe
from frappe.utils import cint, get_datetime, get_system_timezone, now_datetime

from jahan_kodak.biometric.constants import redact_sensitive_text
from jahan_kodak.biometric.zk_protocol import (
	CMD_ATTLOG_RRQ,
	CMD_USERTEMP_RRQ,
	FCT_USER,
	VALID_ATTENDANCE_LAYOUT_MODES,
	UserLookupIndex,
	ZKProtocolParseError,
	parse_attendance_buffer,
	parse_users_buffer,
)

DEFAULT_DEVICE_TIMEZONE = "Asia/Kabul"

_COMM_KEY_PATTERN = re.compile(r"(?i)(comm_key|commkey|comm\s+key)\s*[:=]\s*[\"']?[^\s,;\"']+[\"']?")


def redact_device_text(text: str | None, *, max_length: int = 1000) -> str:
	"""Scrub device comm_key and general credential patterns from log/error text."""
	if not text:
		return ""
	cleaned = _COMM_KEY_PATTERN.sub(lambda m: f"{m.group(1)}=[REDACTED]", str(text))
	return redact_sensitive_text(cleaned, max_length=max_length)


# Explicit RFC1918 private IPv4 ranges only. Do NOT rely on ip.is_private, which
# also matches loopback (127.0.0.0/8), link-local/metadata (169.254.0.0/16),
# CGNAT (100.64.0.0/10), and IPv6 ULA/loopback addresses.
RFC1918_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
	ipaddress.IPv4Network("10.0.0.0/8"),
	ipaddress.IPv4Network("172.16.0.0/12"),
	ipaddress.IPv4Network("192.168.0.0/16"),
)

# Forbidden mutating/destructive operations that no adapter may expose or call.
FORBIDDEN_DEVICE_MUTATION_METHODS = frozenset(
	{
		"disable_device",
		"clear_attendance",
		"clear_data",
		"set_time",
		"set_user",
		"delete_user",
		"restart",
		"poweroff",
		"unlock",
		"enroll_user",
	}
)


class DeviceAdapterError(Exception):
	"""Base exception for biometric device adapter failures."""

	outcome_code: str = "DEVICE_ADAPTER_ERROR"

	def __init__(self, message: str, *, outcome_code: str | None = None):
		super().__init__(redact_device_text(message))
		if outcome_code:
			self.outcome_code = outcome_code


class DeviceAddressSecurityError(DeviceAdapterError):
	"""Raised when a device IP address or port violates LAN RFC1918 security rules."""

	outcome_code = "INVALID_LAN_ADDRESS"


class DeviceNetworkError(DeviceAdapterError):
	"""Raised on socket/network connectivity failures to the biometric terminal."""

	outcome_code = "DEVICE_NETWORK_ERROR"


class DeviceTimeoutError(DeviceNetworkError):
	"""Raised when a socket connect or read operation times out."""

	outcome_code = "DEVICE_TIMEOUT"


class DeviceAuthError(DeviceAdapterError):
	"""Raised when device Comm Key / authentication handshake fails."""

	outcome_code = "DEVICE_AUTH_FAILED"


class DeviceProtocolError(DeviceAdapterError):
	"""Raised when device responses cannot be parsed or violate protocol expectations."""

	outcome_code = "DEVICE_PROTOCOL_ERROR"


class DeviceSerialMismatchError(DeviceAdapterError):
	"""Raised when reported device serial number is empty or differs from expected config."""

	outcome_code = "SERIAL_NUMBER_MISMATCH"


@dataclass(frozen=True)
class DeviceConnectionConfig:
	"""Validated LAN connection settings for a single biometric terminal."""

	ip_address: str
	port: int = 4370
	comm_key: int = 0
	timeout_seconds: int = 30
	force_udp: bool = False
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE
	encoding: str = "UTF-8"
	record_layout_mode: str = "auto"

	def __post_init__(self) -> None:
		validated_ip = validate_rfc1918_ipv4(self.ip_address)
		object.__setattr__(self, "ip_address", validated_ip)

		port = cint(self.port)
		if port < 1 or port > 65535:
			raise DeviceAddressSecurityError(f"Device port must be between 1 and 65535 (got {self.port!r}).")
		object.__setattr__(self, "port", port)

		comm_key = cint(self.comm_key)
		if comm_key < 0 or comm_key > 999999:
			raise DeviceAddressSecurityError("Device Comm Key must be between 0 and 999999.")
		object.__setattr__(self, "comm_key", comm_key)

		timeout = cint(self.timeout_seconds)
		if timeout < 5 or timeout > 120:
			raise DeviceAddressSecurityError(
				f"Device socket timeout must be between 5 and 120 seconds (got {self.timeout_seconds!r})."
			)
		object.__setattr__(self, "timeout_seconds", timeout)

		# Validate timezone upfront so invalid IANA names fail deterministically.
		get_zoneinfo(self.device_timezone)

		layout_mode = str(self.record_layout_mode or "auto").strip()
		if layout_mode not in VALID_ATTENDANCE_LAYOUT_MODES:
			raise DeviceProtocolError(
				f"Unsupported record_layout_mode '{layout_mode}'. Expected one of {sorted(VALID_ATTENDANCE_LAYOUT_MODES)}.",
				outcome_code="UNSUPPORTED_RECORD_LAYOUT",
			)
		object.__setattr__(self, "record_layout_mode", layout_mode)


@dataclass(frozen=True)
class DeviceIdentity:
	"""Read-only identification metadata returned by a biometric terminal."""

	serial_number: str
	firmware_version: str = ""
	platform: str = ""
	device_name: str = ""
	mac_address: str = ""


@dataclass(frozen=True)
class DeviceCapacity:
	"""Read-only device memory counters returned by the terminal."""

	users: int = 0
	users_cap: int = 0
	records: int = 0
	records_cap: int = 0
	fingers: int = 0
	fingers_cap: int = 0


@dataclass(frozen=True)
class RawPunchRecord:
	"""Protocol-independent normalized punch record retrieved from a device.

	Note (UNVERIFIED for ZKTeco K70):
	The exact wire semantics of ``punch_state_code`` vs ``verify_type_code`` on
	physical K70 firmware must be confirmed during Step 2.3 live testing. Raw
	codes and metadata are preserved verbatim for full auditability.
	"""

	device_user_id: str
	punch_time: datetime | str | None
	punch_state_code: int = 0
	verify_type_code: int = 0
	device_record_uid: int | str | None = None
	raw_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EnrolledDeviceUser:
	"""Read-only enrolled user entry reported by a biometric terminal."""

	uid: int | str
	user_id: str
	name: str = ""
	privilege: int = 0
	card: int | str = 0
	group_id: str = ""


def validate_rfc1918_ipv4(ip_address: str) -> str:
	"""Validate that ``ip_address`` is strictly an RFC1918 private IPv4 address.

	Explicitly rejects:
	- Non-IP strings / hostnames (prevents DNS rebinding and shell injection)
	- All IPv6 addresses (including ``::1``, ``fe80::/10``, ``fc00::/7``)
	- Loopback (``127.0.0.0/8``), link-local/metadata (``169.254.0.0/16``),
	  CGNAT (``100.64.0.0/10``), multicast, unspecified, broadcast, and public IPs.
	"""
	cleaned = (ip_address or "").strip()
	if not cleaned:
		raise DeviceAddressSecurityError("Device IP address is required.")

	try:
		parsed = ipaddress.ip_address(cleaned)
	except ValueError as exc:
		raise DeviceAddressSecurityError(
			f"Invalid device IP address '{cleaned}'. Must be a literal RFC1918 IPv4 address."
		) from exc

	if not isinstance(parsed, ipaddress.IPv4Address):
		raise DeviceAddressSecurityError(
			f"Device IP '{cleaned}' is not IPv4. Only explicit RFC1918 IPv4 LAN addresses are permitted."
		)

	if not any(parsed in network for network in RFC1918_IPV4_NETWORKS):
		raise DeviceAddressSecurityError(
			f"Device IP '{parsed}' is outside permitted RFC1918 LAN networks "
			"(10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)."
		)

	return str(parsed)


def get_zoneinfo(tz_name: str | None) -> ZoneInfo:
	"""Return a validated ``ZoneInfo`` instance."""
	clean = (tz_name or "").strip() or DEFAULT_DEVICE_TIMEZONE
	try:
		return ZoneInfo(clean)
	except ZoneInfoNotFoundError as exc:
		raise DeviceProtocolError(f"Unknown timezone '{clean}'.") from exc


def get_site_timezone_name() -> str:
	"""Return the active Frappe site timezone, defaulting to ``Asia/Kabul``."""
	try:
		tz = get_system_timezone()
	except Exception:
		tz = None
	return (tz or "").strip() or DEFAULT_DEVICE_TIMEZONE


def localize_device_wall_time(
	value: datetime | str,
	*,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
) -> datetime:
	"""Attach or convert a timestamp into a timezone-aware ``device_timezone`` datetime.

	Naive datetimes from biometric devices represent local wall-clock time on the
	device (assumed ``Asia/Kabul``; exact K70 clock behavior remains UNVERIFIED
	until physical hardware testing). Microseconds are stripped.
	"""
	if isinstance(value, datetime):
		dt = value
	elif isinstance(value, str) and value.strip():
		dt = get_datetime(value.strip())
	else:
		raise ValueError(f"Invalid device timestamp: {value!r}")

	if dt is None:
		raise ValueError(f"Invalid device timestamp: {value!r}")

	tz = get_zoneinfo(device_timezone)
	if dt.tzinfo is None:
		return dt.replace(microsecond=0, tzinfo=tz)
	return dt.astimezone(tz).replace(microsecond=0)


def device_time_to_site_naive(
	value: datetime | str,
	*,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
	site_timezone: str | None = None,
) -> datetime:
	"""Convert a device wall-clock timestamp into a site-local naive ``datetime``.

	Frappe ``Datetime`` columns store naive datetimes in the configured site
	timezone. Converting explicitly through ``ZoneInfo`` prevents silent offset
	errors when server/site timezone differs from ``Asia/Kabul``.
	"""
	aware_device_dt = localize_device_wall_time(value, device_timezone=device_timezone)
	target_tz = get_zoneinfo(site_timezone or get_site_timezone_name())
	return aware_device_dt.astimezone(target_tz).replace(tzinfo=None, microsecond=0)


def localize_site_time(
	value: datetime | str | None = None,
	*,
	site_timezone: str | None = None,
) -> datetime:
	"""Return a timezone-aware ``datetime`` in the Frappe site timezone."""
	target_tz = get_zoneinfo(site_timezone or get_site_timezone_name())
	if value is None:
		dt = now_datetime()
	elif isinstance(value, datetime):
		dt = value
	elif isinstance(value, str) and value.strip():
		dt = get_datetime(value.strip())
	else:
		raise ValueError(f"Invalid site timestamp: {value!r}")

	if dt is None:
		raise ValueError(f"Invalid site timestamp: {value!r}")

	if dt.tzinfo is None:
		return dt.replace(microsecond=0, tzinfo=target_tz)
	return dt.astimezone(target_tz).replace(microsecond=0)


def compute_clock_drift_seconds(
	device_wall_time: datetime | str,
	*,
	reference_now: datetime | str | None = None,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
	site_timezone: str | None = None,
) -> int:
	"""Compute signed clock drift ``(device_utc - server_utc)`` in whole seconds.

	Both timestamps are explicitly converted to UTC before subtraction so naive
	datetimes from different timezones are never compared directly.
	"""
	device_aware = localize_device_wall_time(device_wall_time, device_timezone=device_timezone)
	server_aware = localize_site_time(reference_now, site_timezone=site_timezone)
	delta = device_aware.astimezone(ZoneInfo("UTC")) - server_aware.astimezone(ZoneInfo("UTC"))
	return int(round(delta.total_seconds()))


def build_connection_config(
	device_doc: Any,
	*,
	device_timezone: str = DEFAULT_DEVICE_TIMEZONE,
) -> DeviceConnectionConfig:
	"""Construct and validate a ``DeviceConnectionConfig`` from a ``Biometric Device`` doc."""
	return DeviceConnectionConfig(
		ip_address=getattr(device_doc, "ip_address", "") or "",
		port=cint(getattr(device_doc, "port", 4370) or 4370),
		comm_key=cint(getattr(device_doc, "comm_key", 0) or 0),
		timeout_seconds=cint(getattr(device_doc, "socket_timeout_seconds", 30) or 30),
		force_udp=bool(cint(getattr(device_doc, "force_udp", 0))),
		device_timezone=device_timezone,
	)


class BiometricDeviceAdapter(ABC):
	"""Strictly read-only abstract interface for biometric LAN terminals.

	Concrete implementations MUST NOT perform device-mutating operations
	(no ``disable_device``, ``clear_attendance``, ``clear_data``, or ``set_time``).
	"""

	adapter_name: str = "abstract"

	def __init__(self, config: DeviceConnectionConfig):
		self.config = config

	def __enter__(self) -> BiometricDeviceAdapter:
		self.connect()
		return self

	def __exit__(self, exc_type, exc_val, exc_tb) -> None:
		try:
			self.disconnect()
		except Exception:
			# Never mask an active exception during cleanup.
			if exc_type is None:
				raise

	@abstractmethod
	def connect(self) -> None:
		"""Open a read-only session to the biometric device."""

	@abstractmethod
	def disconnect(self) -> None:
		"""Close the device session safely (idempotent if already closed)."""

	@abstractmethod
	def get_identity(self, *, include_metadata: bool = True) -> DeviceIdentity:
		"""Return device serial number and optional firmware/platform info."""

	@abstractmethod
	def get_capacity(self) -> DeviceCapacity:
		"""Return current memory usage and capacity counters."""

	@abstractmethod
	def get_device_time(self) -> datetime:
		"""Return current device wall-clock time as an aware datetime in ``device_timezone``."""

	@abstractmethod
	def get_attendance_records(self, *, expected_records: int | None = None) -> list[RawPunchRecord]:
		"""Retrieve attendance logs from the device without deleting or mutating them."""

	@abstractmethod
	def get_enrolled_users(self) -> list[EnrolledDeviceUser]:
		"""Retrieve enrolled user metadata from the device without modifying users."""


class PyZKDeviceAdapter(BiometricDeviceAdapter):
	"""Read-only adapter wrapping ``pyzk`` with lazy imports and hardened safety guards.

	IMPORTANT (UNVERIFIED FOR ZKTeco K70):
	- ``pyzk==0.9`` has NOT been physically tested against ZKTeco K70 / K70 Pro.
	- Known ``pyzk==0.9`` risks tracked for Step 2.3 physical probe:
	  1. Comm Key authentication handshake codes on newer TFT/Pro firmware.
	  2. TCP vs UDP socket handling and bulk-read stability.
	  3. Binary attendance ``record_size`` layout assumptions (8/16/40 bytes).
	  4. Full-history ``get_attendance()`` O(N^2) byte slicing performance.
	  5. ``att.punch`` vs ``att.status`` field semantics on K70.
	"""

	adapter_name = "pyzk"

	def __init__(self, config: DeviceConnectionConfig):
		super().__init__(config)
		self._zk: Any = None
		self._conn: Any = None

	@staticmethod
	def _import_zk() -> tuple[Any, dict[str, type[BaseException]]]:
		"""Lazily import ``pyzk`` and apply non-invasive runtime transport safety wrappers.

		Without modifying installed ``site-packages/zk/``, ``_HardenedZK`` fixes two
		verified ``pyzk==0.9`` transport defects:
		1. ``__recieve_raw_data()`` never checks for empty ``recv()`` (clean TCP EOF),
		   which otherwise spins infinitely at 100% CPU until the worker hard-timeout.
		2. ``__create_socket()`` ignores ``socket.connect_ex()`` return codes.
		"""
		try:
			from zk import ZK
			from zk.exception import ZKError, ZKErrorConnection, ZKErrorResponse, ZKNetworkError
		except ImportError as exc:
			raise DeviceAdapterError(
				"Python package 'pyzk' is not installed in this bench virtual environment.",
				outcome_code="PYZK_NOT_INSTALLED",
			) from exc

		class _HardenedZK(ZK):
			"""Read-only hardened subclass of pyzk==0.9 guarding TCP EOF and connect_ex()."""

		def _safe_recieve_raw_data(self_zk: Any, size: int) -> bytes:
			chunks: list[bytes] = []
			remaining = int(size)
			while remaining > 0:
				data_recv = self_zk._ZK__sock.recv(remaining)
				if not data_recv:
					raise ZKNetworkError(
						"Biometric device closed TCP connection unexpectedly (EOF during transfer)."
					)
				chunks.append(data_recv)
				remaining -= len(data_recv)
			return b"".join(chunks)

		def _safe_create_socket(self_zk: Any) -> None:
			if self_zk.tcp:
				sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
				sock.settimeout(self_zk._ZK__timeout)
				err = sock.connect_ex(self_zk._ZK__address)
				if err != 0:
					try:
						sock.close()
					except Exception:
						pass
					raise ZKNetworkError(f"TCP connect failed to biometric device (errno {err}).")
				self_zk._ZK__sock = sock
			else:
				sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
				sock.settimeout(self_zk._ZK__timeout)
				self_zk._ZK__sock = sock

		_HardenedZK._ZK__recieve_raw_data = _safe_recieve_raw_data  # type: ignore[attr-defined]
		_HardenedZK._ZK__create_socket = _safe_create_socket  # type: ignore[attr-defined]

		return _HardenedZK, {
			"ZKError": ZKError,
			"ZKErrorConnection": ZKErrorConnection,
			"ZKErrorResponse": ZKErrorResponse,
			"ZKNetworkError": ZKNetworkError,
		}

	def _translate_exception(
		self,
		exc: BaseException,
		zk_errors: dict[str, type[BaseException]],
		operation: str,
	) -> DeviceAdapterError:
		if isinstance(exc, DeviceAdapterError):
			return exc
		if isinstance(exc, ZKProtocolParseError):
			return DeviceProtocolError(str(exc), outcome_code=exc.outcome_code)

		msg = redact_device_text(str(exc) or exc.__class__.__name__)
		lower_msg = msg.lower()

		if isinstance(exc, (socket.timeout, TimeoutError)):
			return DeviceTimeoutError(f"Timeout during {operation}: {msg}")

		zk_resp_cls = zk_errors.get("ZKErrorResponse")
		zk_net_cls = zk_errors.get("ZKNetworkError")
		zk_conn_cls = zk_errors.get("ZKErrorConnection")

		if zk_resp_cls and isinstance(exc, zk_resp_cls):
			if "unauth" in lower_msg or "auth" in lower_msg or "password" in lower_msg:
				return DeviceAuthError(f"Authentication rejected during {operation}: {msg}")
			return DeviceProtocolError(f"Protocol error during {operation}: {msg}")

		if (zk_net_cls and isinstance(exc, zk_net_cls)) or (zk_conn_cls and isinstance(exc, zk_conn_cls)):
			if "timed out" in lower_msg or "timeout" in lower_msg:
				return DeviceTimeoutError(f"Timeout during {operation}: {msg}")
			return DeviceNetworkError(f"Network error during {operation}: {msg}")

		if isinstance(exc, OSError):
			return DeviceNetworkError(f"Socket error during {operation}: {msg}")

		if isinstance(exc, (ValueError, struct.error, UnicodeDecodeError)):
			return DeviceProtocolError(f"Failed to parse device payload during {operation}: {msg}")

		return DeviceProtocolError(f"Unexpected device error during {operation}: {msg}")

	def _require_connection(self) -> Any:
		if self._conn is None:
			raise DeviceNetworkError("Device adapter is not connected.")
		return self._conn

	def connect(self) -> None:
		# Re-validate RFC1918 IP immediately before any import or socket creation.
		validate_rfc1918_ipv4(self.config.ip_address)
		ZK, zk_errors = self._import_zk()
		self._zk_errors = zk_errors

		try:
			# ommit_ping=True is hardcoded permanently to eliminate pyzk's
			# ZK_helper.test_ping() shell=True command-injection surface.
			self._zk = ZK(
				ip=self.config.ip_address,
				port=self.config.port,
				timeout=self.config.timeout_seconds,
				password=self.config.comm_key,
				force_udp=bool(self.config.force_udp),
				ommit_ping=True,
				encoding=self.config.encoding,
			)
			self._conn = self._zk.connect()
		except Exception as exc:
			self._conn = None
			raise self._translate_exception(exc, zk_errors, "connect") from exc

	def disconnect(self) -> None:
		conn = self._conn
		self._conn = None
		if conn is None:
			return
		try:
			conn.disconnect()
		except Exception:
			# Best-effort socket close; never leak half-open descriptors.
			raw_sock = getattr(conn, "_ZK__sock", None)
			if raw_sock is not None:
				try:
					raw_sock.close()
				except Exception:
					pass

	def _safe_optional_str(self, fn: Any) -> str:
		try:
			val = fn()
			return str(val).strip() if val is not None else ""
		except Exception:
			return ""

	def get_identity(self, *, include_metadata: bool = True) -> DeviceIdentity:
		conn = self._require_connection()
		zk_errors = getattr(self, "_zk_errors", {})
		try:
			serial_number = str(conn.get_serialnumber() or "").strip()
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "get_serialnumber") from exc

		if not include_metadata:
			return DeviceIdentity(serial_number=serial_number)

		return DeviceIdentity(
			serial_number=serial_number,
			firmware_version=self._safe_optional_str(getattr(conn, "get_firmware_version", lambda: "")),
			platform=self._safe_optional_str(getattr(conn, "get_platform", lambda: "")),
			device_name=self._safe_optional_str(getattr(conn, "get_device_name", lambda: "")),
			mac_address=self._safe_optional_str(getattr(conn, "get_mac", lambda: "")),
		)

	def get_capacity(self) -> DeviceCapacity:
		conn = self._require_connection()
		zk_errors = getattr(self, "_zk_errors", {})
		try:
			conn.read_sizes()
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "read_sizes") from exc

		return DeviceCapacity(
			users=max(0, cint(getattr(conn, "users", 0))),
			users_cap=max(0, cint(getattr(conn, "users_cap", 0))),
			records=max(0, cint(getattr(conn, "records", 0))),
			records_cap=max(0, cint(getattr(conn, "rec_cap", 0))),
			fingers=max(0, cint(getattr(conn, "fingers", 0))),
			fingers_cap=max(0, cint(getattr(conn, "fingers_cap", 0))),
		)

	def get_device_time(self) -> datetime:
		conn = self._require_connection()
		zk_errors = getattr(self, "_zk_errors", {})
		try:
			raw_dt = conn.get_time()
			return localize_device_wall_time(raw_dt, device_timezone=self.config.device_timezone)
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "get_time") from exc

	def _require_raw_buffer_capability(self, conn: Any) -> None:
		if not callable(getattr(conn, "read_sizes", None)) or not callable(getattr(conn, "read_with_buffer", None)):
			raise DeviceProtocolError(
				"Connected ZK transport does not expose required raw-buffer capability (read_sizes/read_with_buffer).",
				outcome_code="MISSING_RAW_BUFFER_CAPABILITY",
			)

	def _load_user_lookup_index(self, conn: Any, zk_errors: dict[str, type[BaseException]]) -> UserLookupIndex:
		"""Fetch and zero-copy parse enrolled user buffer for 8-byte/16-byte PIN resolution."""
		self._require_raw_buffer_capability(conn)
		try:
			expected_users = max(0, cint(getattr(conn, "users", 0)))
			if expected_users == 0:
				return UserLookupIndex()
			raw_user_buffer, _size = conn.read_with_buffer(CMD_USERTEMP_RRQ, FCT_USER)
			return parse_users_buffer(
				raw_user_buffer,
				expected_users=expected_users,
				encoding=self.config.encoding,
			)
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "read_users_buffer") from exc

	def get_attendance_records(self, *, expected_records: int | None = None) -> list[RawPunchRecord]:
		"""Retrieve raw attendance buffer via PyZK transport and parse in O(N) zero-copy mode.

		Production code intentionally never falls back to ``conn.get_attendance()``,
		which exhibits O(N^2) byte-slicing overhead at scale. When ``expected_records``
		is supplied from an immediately preceding ``get_capacity()`` call in the same
		session, reuses it directly instead of issuing a redundant ``read_sizes()`` packet.
		"""
		conn = self._require_connection()
		zk_errors = getattr(self, "_zk_errors", {})
		self._require_raw_buffer_capability(conn)

		try:
			if expected_records is None:
				conn.read_sizes()
				resolved_expected = max(0, cint(getattr(conn, "records", 0)))
			else:
				resolved_expected = max(0, cint(expected_records))
			if resolved_expected == 0:
				return []
			raw_buffer, _size = conn.read_with_buffer(CMD_ATTLOG_RRQ)
			parsed = parse_attendance_buffer(
				raw_buffer,
				expected_records=resolved_expected,
				layout_mode=self.config.record_layout_mode,
				user_loader=lambda: self._load_user_lookup_index(conn, zk_errors),
				encoding=self.config.encoding,
			)
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "read_attendance_buffer") from exc

		results: list[RawPunchRecord] = []
		for item in parsed.records:
			# Preserve raw fields verbatim; K70 punch vs status mapping is UNVERIFIED.
			metadata: dict[str, Any] = {
				"record_size": item.record_size,
				"pyzk_uid": item.uid,
				"pyzk_user_id": item.user_id,
				"pyzk_timestamp": str(item.timestamp) if item.timestamp is not None else None,
				"pyzk_punch": item.punch,
				"pyzk_status": item.status,
				"raw_timestamp_hex": item.raw_timestamp_hex,
				"user_resolved": item.user_resolved,
			}
			if item.workcode is not None:
				metadata["workcode"] = item.workcode
			if item.timestamp_decode_error is not None:
				metadata["timestamp_decode_error"] = item.timestamp_decode_error

			results.append(
				RawPunchRecord(
					device_user_id=str(item.user_id).strip(),
					punch_time=item.timestamp,
					punch_state_code=cint(item.punch),
					verify_type_code=cint(item.status),
					device_record_uid=item.uid,
					raw_metadata=metadata,
				)
			)
		return results

	def get_enrolled_users(self) -> list[EnrolledDeviceUser]:
		"""Retrieve enrolled users using O(N) zero-copy fail-closed buffer parsing."""
		conn = self._require_connection()
		zk_errors = getattr(self, "_zk_errors", {})
		self._require_raw_buffer_capability(conn)
		try:
			conn.read_sizes()
			user_index = self._load_user_lookup_index(conn, zk_errors)
		except Exception as exc:
			raise self._translate_exception(exc, zk_errors, "get_users") from exc

		results: list[EnrolledDeviceUser] = []
		for u in user_index.users:
			results.append(
				EnrolledDeviceUser(
					uid=u.uid,
					user_id=str(u.user_id or "").strip(),
					name=str(u.name or "").strip(),
					privilege=cint(u.privilege),
					card=u.card,
					group_id=str(u.group_id or "").strip(),
				)
			)
		return results


class FakeBiometricDeviceAdapter(BiometricDeviceAdapter):
	"""Deterministic in-memory adapter for hardware-independent testing (no network I/O)."""

	adapter_name = "fake_k70"

	def __init__(
		self,
		config: DeviceConnectionConfig,
		*,
		identity: DeviceIdentity | None = None,
		capacity: DeviceCapacity | None = None,
		device_time: datetime | str | None = None,
		records: Iterable[RawPunchRecord] = (),
		users: Iterable[EnrolledDeviceUser] = (),
		fail_on_connect: BaseException | None = None,
		fail_on_identity: BaseException | None = None,
		fail_on_capacity: BaseException | None = None,
		fail_on_time: BaseException | None = None,
		fail_on_attendance: BaseException | None = None,
		fail_on_users: BaseException | None = None,
	):
		super().__init__(config)
		self.identity = identity or DeviceIdentity(
			serial_number="K70-FAKE-001",
			firmware_version="UNVERIFIED-SIM-1.0",
			platform="SIMULATED_K70",
			device_name="ZKTeco K70 (Simulated)",
			mac_address="00:17:61:00:00:01",
		)
		self.records: list[RawPunchRecord] = list(records)
		self.users: list[EnrolledDeviceUser] = list(users)
		self.capacity = capacity or DeviceCapacity(
			users=len(self.users),
			users_cap=2000,
			records=len(self.records),
			records_cap=80000,
			fingers=len(self.users),
			fingers_cap=2000,
		)
		self._device_time = device_time
		self.fail_on_connect = fail_on_connect
		self.fail_on_identity = fail_on_identity
		self.fail_on_capacity = fail_on_capacity
		self.fail_on_time = fail_on_time
		self.fail_on_attendance = fail_on_attendance
		self.fail_on_users = fail_on_users

		self.connected: bool = False
		self.method_calls: list[str] = []

	def _check_connected(self) -> None:
		if not self.connected:
			raise DeviceNetworkError("FakeBiometricDeviceAdapter is not connected.")

	def connect(self) -> None:
		validate_rfc1918_ipv4(self.config.ip_address)
		self.method_calls.append("connect")
		if self.fail_on_connect is not None:
			raise self.fail_on_connect
		self.connected = True

	def disconnect(self) -> None:
		self.method_calls.append("disconnect")
		self.connected = False

	def get_identity(self, *, include_metadata: bool = True) -> DeviceIdentity:
		self._check_connected()
		self.method_calls.append("get_identity")
		if self.fail_on_identity is not None:
			raise self.fail_on_identity
		if not include_metadata:
			return DeviceIdentity(serial_number=self.identity.serial_number)
		return self.identity

	def get_capacity(self) -> DeviceCapacity:
		self._check_connected()
		self.method_calls.append("get_capacity")
		if self.fail_on_capacity is not None:
			raise self.fail_on_capacity
		return self.capacity

	def get_device_time(self) -> datetime:
		self._check_connected()
		self.method_calls.append("get_device_time")
		if self.fail_on_time is not None:
			raise self.fail_on_time
		raw = self._device_time if self._device_time is not None else now_datetime()
		return localize_device_wall_time(raw, device_timezone=self.config.device_timezone)

	def get_attendance_records(self, *, expected_records: int | None = None) -> list[RawPunchRecord]:
		self._check_connected()
		self.method_calls.append("get_attendance_records")
		if self.fail_on_attendance is not None:
			raise self.fail_on_attendance
		return list(self.records)

	def get_enrolled_users(self) -> list[EnrolledDeviceUser]:
		self._check_connected()
		self.method_calls.append("get_enrolled_users")
		if self.fail_on_users is not None:
			raise self.fail_on_users
		return list(self.users)
