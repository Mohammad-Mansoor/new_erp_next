# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 2.3A protocol parser & simulated ZKTeco TCP wire-protocol test suite.

IMPORTANT DISTINCTION:
- This suite verifies **software implementation correctness, protocol safety,
  and performance** against ``pyzk==0.9``'s documented TCP framing and binary
  record layouts using an in-process simulated TCP server.
- Physical **ZKTeco K70** firmware compatibility remains **UNVERIFIED** until
  a real K70 unit is validated against the separate hardware checklist.

Security note:
- Production ``validate_rfc1918_ipv4()`` is NEVER weakened or bypassed.
- The test-only loopback redirect occurs strictly inside ``_LoopbackTestZK``
  AFTER production RFC1918 validation has already succeeded.
"""

from __future__ import annotations

import gc
import secrets
import socket
import struct
import threading
import time
import tracemalloc
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from zk import ZK as RealZK
from zk import const as zk_const
from zk.base import make_commkey

from jahan_kodak.biometric import constants, device_adapter, zk_protocol, zk_pull


# ---------------------------------------------------------------------------
# Synthetic binary fixture builders (verified against installed pyzk==0.9)
# ---------------------------------------------------------------------------
def _pack_users_28b(users: list[tuple[int, str, str]]) -> bytes:
	"""Pack (uid, user_id_int_str, name) tuples into pyzk==0.9 28-byte user buffer."""
	st = struct.Struct("<HB5s8sIxBhI")
	chunks = [struct.pack("<I", len(users) * 28)]
	for uid, user_id, name in users:
		chunks.append(
			st.pack(
				uid,
				0,
				b"\x00" * 5,
				name.encode("utf-8")[:8].ljust(8, b"\x00"),
				0,
				1,
				0,
				int(user_id),
			)
		)
	return b"".join(chunks)


def _pack_users_72b(users: list[tuple[int, str, str]]) -> bytes:
	"""Pack (uid, user_id_str, name) tuples into pyzk==0.9 72-byte user buffer."""
	st = struct.Struct("<HB8s24sIx7sx24s")
	chunks = [struct.pack("<I", len(users) * 72)]
	for uid, user_id, name in users:
		chunks.append(
			st.pack(
				uid,
				0,
				b"\x00" * 8,
				name.encode("utf-8")[:24].ljust(24, b"\x00"),
				0,
				b"1".ljust(7, b"\x00"),
				user_id.encode("utf-8")[:24].ljust(24, b"\x00"),
			)
		)
	return b"".join(chunks)


def _pack_att_8b(records: list[tuple[int, int, datetime | int, int]]) -> bytes:
	"""Pack (uid, status, dt_or_raw_u32, punch) into pyzk==0.9 8-byte legacy buffer."""
	st = struct.Struct("<HB4sB")
	u32 = struct.Struct("<I")
	chunks = [u32.pack(len(records) * 8)]
	for uid, status, dt_val, punch in records:
		ts_int = zk_protocol.encode_zk_time(dt_val) if isinstance(dt_val, datetime) else int(dt_val)
		chunks.append(st.pack(uid, status, u32.pack(ts_int), punch))
	return b"".join(chunks)


def _pack_att_16b(records: list[tuple[int, datetime | int, int, int, int]]) -> bytes:
	"""Pack (user_id_int, dt_or_raw_u32, status, punch, workcode) into 16-byte compact buffer."""
	st = struct.Struct("<I4sBB2sI")
	u32 = struct.Struct("<I")
	chunks = [u32.pack(len(records) * 16)]
	for user_id_int, dt_val, status, punch, workcode in records:
		ts_int = zk_protocol.encode_zk_time(dt_val) if isinstance(dt_val, datetime) else int(dt_val)
		chunks.append(st.pack(user_id_int, u32.pack(ts_int), status, punch, b"\x00\x00", workcode))
	return b"".join(chunks)


def _pack_att_40b(records: list[tuple[int, str, int, datetime | int, int]]) -> bytes:
	"""Pack (uid, user_id_str, status, dt_or_raw_u32, punch) into 40-byte TFT buffer."""
	st = struct.Struct("<H24sB4sB8s")
	u32 = struct.Struct("<I")
	pad8 = b"\x00" * 8
	chunks = [u32.pack(len(records) * 40)]
	for uid, user_id, status, dt_val, punch in records:
		ts_int = zk_protocol.encode_zk_time(dt_val) if isinstance(dt_val, datetime) else int(dt_val)
		chunks.append(
			st.pack(
				uid,
				user_id.encode("utf-8")[:24].ljust(24, b"\x00"),
				status,
				u32.pack(ts_int),
				punch,
				pad8,
			)
		)
	return b"".join(chunks)


def _build_bulk_40b(count: int, *, end_time: datetime) -> bytes:
	st = struct.Struct("<H24sB4sB8s")
	u32 = struct.Struct("<I")
	pad8 = b"\x00" * 8
	start_time = end_time - timedelta(minutes=count - 1)
	chunks = [u32.pack(count * 40)]
	for i in range(count):
		uid = (i % 65535) + 1
		user_bytes = str(1001 + (i % 200)).encode("ascii").ljust(24, b"\x00")[:24]
		ts_bytes = u32.pack(zk_protocol.encode_zk_time(start_time + timedelta(minutes=i)))
		chunks.append(st.pack(uid, user_bytes, 1, ts_bytes, i % 2, pad8))
	return b"".join(chunks)


def _zk_checksum(header_without_cksum: bytes, payload: bytes) -> int:
	buf = header_without_cksum + payload
	checksum = 0
	length = len(buf)
	idx = 0
	while length > 1:
		checksum += buf[idx] | (buf[idx + 1] << 8)
		if checksum > zk_const.USHRT_MAX:
			checksum -= zk_const.USHRT_MAX
		idx += 2
		length -= 2
	if length:
		checksum += buf[-1]
	while checksum > zk_const.USHRT_MAX:
		checksum -= zk_const.USHRT_MAX
	checksum = ~checksum
	while checksum < 0:
		checksum += zk_const.USHRT_MAX
	return checksum & 0xFFFF


def _build_tcp_zk_packet(command: int, session_id: int, reply_id: int, payload: bytes = b"") -> bytes:
	hdr_zero = struct.pack("<4H", command, 0, session_id, reply_id)
	cksum = _zk_checksum(hdr_zero, payload)
	body = struct.pack("<4H", command, cksum, session_id, reply_id) + payload
	top = struct.pack("<HHI", zk_const.MACHINE_PREPARE_DATA_1, zk_const.MACHINE_PREPARE_DATA_2, len(body))
	return top + body


def _recv_exact(conn: socket.socket, n: int) -> bytes:
	buf = bytearray()
	while len(buf) < n:
		chunk = conn.recv(n - len(buf))
		if not chunk:
			return b""
		buf.extend(chunk)
	return bytes(buf)


class SimulatedZKWireServer:
	"""Test-only in-process TCP server speaking ZKTeco wire framing for real PyZK socket tests.

	Does NOT claim physical ZKTeco K70 compatibility; simulates documented
	``pyzk==0.9`` TCP commands, chunking, auth handshakes, and fault modes.
	"""

	def __init__(
		self,
		*,
		serial_number: str = "K70-WIRE-001",
		firmware_version: str = "Ver 6.60 SIM-WIRE",
		platform: str = "ZMM_SIM_TFT",
		device_name: str = "K70-SIM",
		mac_address: str = "00:17:61:AA:BB:CC",
		comm_key: int = 0,
		connect_error_code: int | None = None,
		records_count: int = 0,
		records_cap: int = 80000,
		users_count: int = 0,
		users_cap: int = 2000,
		att_buffer: bytes = b"\x00\x00\x00\x00",
		user_buffer: bytes = b"\x00\x00\x00\x00",
		device_time: datetime | None = None,
		inline_small_buffer: bool = True,
		use_prepare_data_chunks: bool = True,
		malformed_connect_header: bool = False,
		stall_on_command: int | None = None,
		stall_seconds: float = 0.0,
		drop_chunk_call_number: int | None = None,
		transient_bad_chunk_once: bool = False,
	):
		self.serial_number = serial_number
		self.firmware_version = firmware_version
		self.platform = platform
		self.device_name = device_name
		self.mac_address = mac_address
		self.comm_key = comm_key
		self.connect_error_code = connect_error_code
		self.records_count = records_count
		self.records_cap = records_cap
		self.users_count = users_count
		self.users_cap = users_cap
		self.att_buffer = att_buffer
		self.user_buffer = user_buffer
		self.device_time = device_time or datetime(2026, 12, 22, 10, 0, 0)
		self.inline_small_buffer = inline_small_buffer
		self.use_prepare_data_chunks = use_prepare_data_chunks
		self.malformed_connect_header = malformed_connect_header
		self.stall_on_command = stall_on_command
		self.stall_seconds = stall_seconds
		self.drop_chunk_call_number = drop_chunk_call_number
		self.transient_bad_chunk_once = transient_bad_chunk_once

		self.received_commands: list[int] = []
		self.chunk_reads: int = 0
		self.free_data_calls: int = 0
		self._transient_triggered = False

		self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		self._sock.bind(("127.0.0.1", 0))
		self.port = self._sock.getsockname()[1]
		self._sock.listen(8)
		self._sock.settimeout(0.2)
		self._stop_event = threading.Event()
		self._thread = threading.Thread(target=self._serve, daemon=True)

	def start(self) -> SimulatedZKWireServer:
		self._thread.start()
		return self

	def stop(self) -> None:
		self._stop_event.set()
		try:
			self._sock.close()
		except OSError:
			pass
		self._thread.join(timeout=3.0)

	def __enter__(self) -> SimulatedZKWireServer:
		return self.start()

	def __exit__(self, exc_type, exc_val, exc_tb) -> None:
		self.stop()

	def _serve(self) -> None:
		while not self._stop_event.is_set():
			try:
				client, _addr = self._sock.accept()
			except socket.timeout:
				continue
			except OSError:
				break
			self._handle_client(client)

	def _handle_client(self, client: socket.socket) -> None:
		client.settimeout(2.0)
		session_id = 4321
		active_buffer = b""
		authed = self.comm_key == 0

		try:
			while not self._stop_event.is_set():
				top = _recv_exact(client, 8)
				if not top:
					break
				magic1, magic2, length = struct.unpack("<HHI", top)
				if magic1 != zk_const.MACHINE_PREPARE_DATA_1 or magic2 != zk_const.MACHINE_PREPARE_DATA_2:
					break
				body = _recv_exact(client, length)
				if not body or len(body) < 8:
					break

				cmd, _cksum, _sess, reply_id = struct.unpack("<4H", body[:8])
				payload = body[8:]
				self.received_commands.append(cmd)

				if self.stall_on_command == cmd and self.stall_seconds > 0:
					time.sleep(self.stall_seconds)

				if cmd == zk_const.CMD_CONNECT:
					if self.malformed_connect_header:
						client.sendall(b"\xde\xad\xbe\xef\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00")
						break
					if self.connect_error_code is not None:
						client.sendall(_build_tcp_zk_packet(self.connect_error_code, session_id, reply_id))
						continue
					if self.comm_key != 0:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_UNAUTH, session_id, reply_id))
					else:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id))
					continue

				if cmd == zk_const.CMD_AUTH:
					expected = make_commkey(self.comm_key, session_id)
					if payload == expected:
						authed = True
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id))
					else:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_UNAUTH, session_id, reply_id))
					continue

				if not authed:
					client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_UNAUTH, session_id, reply_id))
					continue

				if cmd == zk_const.CMD_EXIT:
					client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id))
					break

				if cmd == zk_const.CMD_GET_VERSION:
					client.sendall(
						_build_tcp_zk_packet(
							zk_const.CMD_ACK_OK,
							session_id,
							reply_id,
							self.firmware_version.encode("utf-8") + b"\x00",
						)
					)
					continue

				if cmd == zk_const.CMD_OPTIONS_RRQ:
					key = payload.split(b"\x00")[0].decode("ascii", errors="ignore")
					mapping = {
						"~SerialNumber": f"~SerialNumber={self.serial_number}",
						"~Platform": f"~Platform={self.platform}",
						"~DeviceName": f"~DeviceName={self.device_name}",
						"MAC": f"MAC={self.mac_address}",
					}
					val = mapping.get(key, "")
					client.sendall(
						_build_tcp_zk_packet(
							zk_const.CMD_ACK_OK,
							session_id,
							reply_id,
							val.encode("utf-8") + b"\x00",
						)
					)
					continue

				if cmd == zk_const.CMD_GET_FREE_SIZES:
					fields = [0] * 20
					fields[4] = self.users_count
					fields[6] = self.users_count
					fields[8] = self.records_count
					fields[14] = self.users_cap
					fields[15] = self.users_cap
					fields[16] = self.records_cap
					fields[17] = max(0, self.users_cap - self.users_count)
					fields[18] = max(0, self.users_cap - self.users_count)
					fields[19] = max(0, self.records_cap - self.records_count)
					client.sendall(
						_build_tcp_zk_packet(
							zk_const.CMD_ACK_OK,
							session_id,
							reply_id,
							struct.pack("20i", *fields),
						)
					)
					continue

				if cmd == zk_const.CMD_GET_TIME:
					ts_bytes = struct.pack("<I", zk_protocol.encode_zk_time(self.device_time))
					client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id, ts_bytes))
					continue

				if cmd == 1503:  # read_with_buffer init
					_flag, sub_cmd, _fct, _ext = struct.unpack("<bhii", payload[:11])
					if sub_cmd == zk_const.CMD_ATTLOG_RRQ:
						active_buffer = self.att_buffer
					elif sub_cmd == zk_const.CMD_USERTEMP_RRQ:
						active_buffer = self.user_buffer
					else:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_ERROR, session_id, reply_id))
						continue

					if self.inline_small_buffer and len(active_buffer) <= 1024:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_DATA, session_id, reply_id, active_buffer))
					else:
						meta = b"\x01" + struct.pack("<I", len(active_buffer)) + b"\x00\x00\x00"
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id, meta))
					continue

				if cmd == 1504:  # __read_chunk
					self.chunk_reads += 1
					start, chunk_size = struct.unpack("<ii", payload[:8])

					if self.drop_chunk_call_number == self.chunk_reads:
						# Abrupt TCP RST mid-transfer
						client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
						break

					if self.transient_bad_chunk_once and not self._transient_triggered:
						self._transient_triggered = True
						# Reply with CMD_ACK_ERROR so pyzk's 3-retry chunk loop retries cleanly
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_ERROR, session_id, reply_id))
						continue

					chunk = active_buffer[start : start + chunk_size]
					if self.use_prepare_data_chunks:
						prep = _build_tcp_zk_packet(
							zk_const.CMD_PREPARE_DATA,
							session_id,
							reply_id,
							struct.pack("<II", len(chunk), 0),
						)
						data_pkt = _build_tcp_zk_packet(zk_const.CMD_DATA, session_id, reply_id, chunk)
						ack_pkt = _build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id)
						client.sendall(prep + data_pkt + ack_pkt)
					else:
						client.sendall(_build_tcp_zk_packet(zk_const.CMD_DATA, session_id, reply_id, chunk))
					continue

				if cmd == zk_const.CMD_FREE_DATA:
					self.free_data_calls += 1
					active_buffer = b""
					client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_OK, session_id, reply_id))
					continue

				client.sendall(_build_tcp_zk_packet(zk_const.CMD_ACK_ERROR, session_id, reply_id))
		except OSError:
			pass
		finally:
			try:
				client.close()
			except OSError:
				pass


def _make_loopback_zk_importer(sim_server: SimulatedZKWireServer):
	"""Return a test-only _import_zk replacement redirecting real PyZK sockets to sim_server.

	Production ``validate_rfc1918_ipv4()`` executes BEFORE ``_import_zk()`` is called,
	so RFC1918 validation remains 100% active and unmodified.
	"""
	from zk.exception import ZKError, ZKErrorConnection, ZKErrorResponse, ZKNetworkError

	class _LoopbackTestZK(RealZK):
		def __init__(self, ip, port=4370, *args, **kwargs):
			super().__init__("127.0.0.1", port=sim_server.port, *args, **kwargs)

	zk_errors = {
		"ZKError": ZKError,
		"ZKErrorConnection": ZKErrorConnection,
		"ZKErrorResponse": ZKErrorResponse,
		"ZKNetworkError": ZKNetworkError,
	}
	return lambda: (_LoopbackTestZK, zk_errors)


class TestBiometricPhase2Protocol(FrappeTestCase):
	"""Step 2.3A protocol parser, adapter integration & simulated wire-protocol tests."""

	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._ref_now = datetime(2026, 12, 22, 10, 0, 0)

		cfg = frappe.get_single("Attendance Sync Config")
		self._orig_sync_cfg = {
			"enabled": cfg.enabled,
			"server_role": cfg.server_role,
			"branch": cfg.branch,
			"branch_id": cfg.branch_id,
			"cloud_url": cfg.cloud_url,
			"api_key": cfg.api_key,
			"delivery_mode": cfg.delivery_mode,
			"fallback_to_outbox_on_direct_failure": cfg.fallback_to_outbox_on_direct_failure,
			"enable_gzip_compression": cfg.enable_gzip_compression,
			"batch_size": cfg.batch_size,
			"http_timeout_seconds": cfg.http_timeout_seconds,
			"max_retry_attempts": cfg.max_retry_attempts,
			"watermark_interval_minutes": cfg.watermark_interval_minutes,
			"default_debounce_minutes": cfg.default_debounce_minutes,
			"max_clock_skew_seconds": cfg.max_clock_skew_seconds,
			"pull_safety_overlap_minutes": cfg.pull_safety_overlap_minutes,
			"flash_capacity_warn_threshold": cfg.flash_capacity_warn_threshold,
			"stale_device_alert_minutes": cfg.stale_device_alert_minutes,
			"auto_advance_shift_last_sync": cfg.auto_advance_shift_last_sync,
			"hmac_replay_window_seconds": cfg.hmac_replay_window_seconds,
			"log_retention_days": cfg.log_retention_days,
		}
		self._orig_api_secret = cfg.get_password("api_secret", raise_exception=False)

		self.company = self._get_test_company()
		self.branch_name = self._create_branch(f"_JK_PROTO_BR_{self._run_tag}")
		self.branch_id = f"PROTO_BR_{self._run_tag}"
		self._set_branch_config()

	def tearDown(self):
		frappe.set_user("Administrator")

		frappe.db.delete("Biometric Punch Log", {"branch_id": self.branch_id})
		frappe.db.delete("Attendance Sync Run Log", {"branch_id": self.branch_id})

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			frappe.db.delete(dt, {"name": name})

		cfg = frappe.get_single("Attendance Sync Config")
		for field, val in self._orig_sync_cfg.items():
			cfg.set(field, val)
		if self._orig_api_secret is not None:
			cfg.api_secret = self._orig_api_secret
		cfg.flags.ignore_validate = True
		cfg.save(ignore_permissions=True)

		frappe.set_user(self._orig_user)
		super().tearDown()

	def _get_test_company(self) -> str:
		company = frappe.db.get_value("Company", {"name": "Jahan Kodak"}, "name")
		if company:
			return company
		any_company = frappe.db.get_value("Company", {}, "name")
		if any_company:
			return any_company
		raise RuntimeError("No Company exists on development.localhost.")

	def _create_branch(self, branch_name: str) -> str:
		doc = frappe.get_doc(
			{
				"doctype": "Branch",
				"branch": branch_name,
				"custom_company": self.company,
			}
		).insert(ignore_permissions=True)
		self._created_docs.append(("Branch", doc.name))
		return doc.name

	def _set_branch_config(self) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = 1
		cfg.server_role = constants.SERVER_ROLE_BRANCH
		cfg.branch = self.branch_name
		cfg.branch_id = self.branch_id
		cfg.cloud_url = "https://cloud-hq.example.invalid"
		cfg.api_key = f"proto_key_{self._run_tag}"
		cfg.api_secret = f"proto_secret_{self._run_tag}"
		cfg.delivery_mode = constants.DELIVERY_MODE_OUTBOX
		cfg.batch_size = 100
		cfg.http_timeout_seconds = 30
		cfg.max_retry_attempts = 10
		cfg.watermark_interval_minutes = 5
		cfg.default_debounce_minutes = 5
		cfg.max_clock_skew_seconds = 60
		cfg.pull_safety_overlap_minutes = 10
		cfg.flash_capacity_warn_threshold = 64000
		cfg.stale_device_alert_minutes = 120
		cfg.hmac_replay_window_seconds = 300
		cfg.log_retention_days = 90
		cfg.save(ignore_permissions=True)

	def _create_device(self, suffix: str, **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-PROTO-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"K70PROTOSN-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.10.220",
			"port": 4370,
			"comm_key": 0,
			"socket_timeout_seconds": 5,
			"poll_interval_minutes": 2,
			"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._created_docs.append(("Biometric Device", doc.name))
		return doc

	# ------------------------------------------------------------------
	# 1. Exact Output Equivalence with PyZK 0.9 Across 8-, 16-, and 40-Byte Layouts
	# ------------------------------------------------------------------
	def test_parser_8_16_40_byte_equivalence_with_unmodified_pyzk(self):
		users_28_spec = [(1, "1001", "Ali"), (2, "1002", "Sara")]
		users_72_spec = [(1, "1001", "Ali Ahmadi"), (2, "1002", "Sara Karimi")]
		user_buf_28 = _pack_users_28b(users_28_spec)
		user_buf_72 = _pack_users_72b(users_72_spec)

		# Verify 28-byte and 72-byte user buffer parsing equivalence against unmodified PyZK
		for user_buf, expected_u, expected_rs in ((user_buf_28, 2, 28), (user_buf_72, 2, 72)):
			zk = RealZK("192.168.10.220", ommit_ping=True)
			zk.read_sizes = lambda n=expected_u: setattr(zk, "users", n) or True
			zk.read_with_buffer = lambda cmd, fct=0, ext=0, b=user_buf: (b, len(b))
			pyzk_users = zk.get_users()
			parsed_index = zk_protocol.parse_users_buffer(user_buf, expected_users=expected_u)
			self.assertEqual(parsed_index.record_size, expected_rs)
			self.assertEqual(len(parsed_index.users), len(pyzk_users))
			for pu, zu in zip(parsed_index.users, pyzk_users, strict=True):
				self.assertEqual(pu.uid, zu.uid)
				self.assertEqual(pu.user_id, zu.user_id)
				self.assertEqual(pu.name, zu.name)

		# 8-byte legacy attendance equivalence (includes unmatched uid=99)
		att_8_buf = _pack_att_8b(
			[
				(1, 1, datetime(2026, 12, 22, 8, 0, 0), 0),
				(2, 4, datetime(2026, 12, 22, 17, 0, 0), 1),
				(99, 1, datetime(2026, 12, 22, 17, 5, 0), 1),
			]
		)
		user_index_28 = zk_protocol.parse_users_buffer(user_buf_28, expected_users=2)
		zk8 = RealZK("192.168.10.220", ommit_ping=True)
		zk8.read_sizes = lambda: (setattr(zk8, "records", 3) or setattr(zk8, "users", 2) or True)
		zk8.read_with_buffer = lambda cmd, fct=0, ext=0: (
			(user_buf_28, len(user_buf_28)) if cmd == zk_const.CMD_USERTEMP_RRQ else (att_8_buf, len(att_8_buf))
		)
		pyzk_8 = zk8.get_attendance()
		loader_calls_8 = []
		res_8 = zk_protocol.parse_attendance_buffer(
			att_8_buf,
			expected_records=3,
			user_loader=lambda: (loader_calls_8.append(1) or user_index_28),
		)
		self.assertEqual(res_8.record_size, 8)
		self.assertTrue(res_8.used_user_table)
		self.assertEqual(len(loader_calls_8), 1)
		self.assertFalse(res_8.records[2].user_resolved)
		for p, z in zip(res_8.records, pyzk_8, strict=True):
			self.assertEqual((p.uid, p.user_id, p.timestamp, p.status, p.punch), (z.uid, z.user_id, z.timestamp, z.status, z.punch))

		# 16-byte compact attendance equivalence (includes unmatched user_id=9999)
		att_16_buf = _pack_att_16b(
			[
				(1001, datetime(2026, 12, 22, 8, 10, 0), 1, 0, 7),
				(1002, datetime(2026, 12, 22, 17, 15, 0), 4, 1, 0),
				(9999, datetime(2026, 12, 22, 17, 20, 0), 1, 1, 3),
			]
		)
		user_index_72 = zk_protocol.parse_users_buffer(user_buf_72, expected_users=2)
		zk16 = RealZK("192.168.10.220", ommit_ping=True)
		zk16.read_sizes = lambda: (setattr(zk16, "records", 3) or setattr(zk16, "users", 2) or True)
		zk16.read_with_buffer = lambda cmd, fct=0, ext=0: (
			(user_buf_72, len(user_buf_72)) if cmd == zk_const.CMD_USERTEMP_RRQ else (att_16_buf, len(att_16_buf))
		)
		pyzk_16 = zk16.get_attendance()
		res_16 = zk_protocol.parse_attendance_buffer(
			att_16_buf,
			expected_records=3,
			user_index=user_index_72,
		)
		self.assertEqual(res_16.record_size, 16)
		self.assertTrue(res_16.used_user_table)
		self.assertEqual(res_16.records[0].workcode, 7)
		self.assertFalse(res_16.records[2].user_resolved)
		for p, z in zip(res_16.records, pyzk_16, strict=True):
			self.assertEqual((p.uid, p.user_id, p.timestamp, p.status, p.punch), (z.uid, z.user_id, z.timestamp, z.status, z.punch))

		# 40-byte standard TFT attendance equivalence (MUST NOT invoke user_loader!)
		att_40_buf = _pack_att_40b(
			[
				(1, "1001", 1, datetime(2026, 12, 22, 8, 30, 0), 0),
				(2, "EMP-77", 4, datetime(2026, 12, 22, 17, 30, 0), 1),
			]
		)
		zk40 = RealZK("192.168.10.220", ommit_ping=True)
		zk40.read_sizes = lambda: setattr(zk40, "records", 2) or True
		zk40.get_users = lambda: []
		zk40.read_with_buffer = lambda cmd, fct=0, ext=0: (att_40_buf, len(att_40_buf))
		pyzk_40 = zk40.get_attendance()
		loader_calls_40 = []
		res_40 = zk_protocol.parse_attendance_buffer(
			att_40_buf,
			expected_records=2,
			user_loader=lambda: loader_calls_40.append(1) or user_index_72,
		)
		self.assertEqual(res_40.record_size, 40)
		self.assertFalse(res_40.used_user_table)
		self.assertEqual(loader_calls_40, [])
		for p, z in zip(res_40.records, pyzk_40, strict=True):
			self.assertEqual((p.uid, p.user_id, p.timestamp, p.status, p.punch), (z.uid, z.user_id, z.timestamp, z.status, z.punch))

	# ------------------------------------------------------------------
	# 2. Unknown, Truncated, and Ambiguous Layouts Strictly Rejected
	# ------------------------------------------------------------------
	def test_parser_unknown_truncated_and_ambiguous_layouts_rejected(self):
		# Unknown record sizes (32, 48, 64 bytes/record) MUST NOT fall back to 40 bytes
		for unknown_rs in (32, 48, 64):
			buf = struct.pack("<I", 10 * unknown_rs) + (b"\x01" * (10 * unknown_rs))
			with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
				zk_protocol.parse_attendance_buffer(buf, expected_records=10)
			self.assertEqual(ctx.exception.outcome_code, "UNSUPPORTED_RECORD_LAYOUT")

		# Truncated header (<4 bytes) when expected_records > 0
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(b"\x01\x02", expected_records=1)
		self.assertEqual(ctx.exception.outcome_code, "TRUNCATED_ATTENDANCE_BUFFER")

		# Declared total_size exceeds actual received payload
		short_buf = struct.pack("<I", 400) + (b"\x00" * 120)
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(short_buf, expected_records=10)
		self.assertEqual(ctx.exception.outcome_code, "TRUNCATED_ATTENDANCE_BUFFER")

		# total_size == 0 when device reported positive records
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(struct.pack("<I", 0), expected_records=5)
		self.assertEqual(ctx.exception.outcome_code, "TRUNCATED_ATTENDANCE_BUFFER")

		# Ambiguous: 80-byte buffer with NO expected_records metadata (divisible by 8, 16, AND 40!)
		ambig_80 = _pack_att_40b(
			[
				(1, "101", 1, datetime(2026, 12, 22, 8, 0, 0), 0),
				(2, "102", 1, datetime(2026, 12, 22, 9, 0, 0), 1),
			]
		)
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(ambig_80, expected_records=None, layout_mode="auto")
		self.assertEqual(ctx.exception.outcome_code, "AMBIGUOUS_RECORD_LAYOUT")

		# Explicit pinned layout_mode succeeds unambiguously when configured
		res_pinned = zk_protocol.parse_attendance_buffer(ambig_80, expected_records=None, layout_mode="40")
		self.assertEqual(res_pinned.record_size, 40)
		self.assertEqual(len(res_pinned.records), 2)

		# Misaligned explicit layout fails cleanly
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(struct.pack("<I", 32) + b"\x00" * 32, expected_records=1, layout_mode="40")
		self.assertEqual(ctx.exception.outcome_code, "UNSUPPORTED_RECORD_LAYOUT")

		# Ambiguous mid-poll delta: expected=3, total_size=80 -> 16B gives 5 (+2) AND 8B gives 10 (+7)
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_attendance_buffer(ambig_80, expected_records=3, layout_mode="auto")
		self.assertEqual(ctx.exception.outcome_code, "AMBIGUOUS_RECORD_LAYOUT")

		# User buffer error handling: unknown 36B, truncated, and ambiguous without expected_users
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_users_buffer(struct.pack("<I", 72) + b"\x00" * 72, expected_users=2)
		self.assertEqual(ctx.exception.outcome_code, "UNSUPPORTED_USER_LAYOUT")
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_users_buffer(struct.pack("<I", 144) + b"\x00" * 40, expected_users=2)
		self.assertEqual(ctx.exception.outcome_code, "TRUNCATED_USER_BUFFER")
		with self.assertRaises(zk_protocol.ZKProtocolParseError) as ctx:
			zk_protocol.parse_users_buffer(struct.pack("<I", 72) + b"\x00" * 72, expected_users=None)
		self.assertEqual(ctx.exception.outcome_code, "AMBIGUOUS_USER_LAYOUT")

	# ------------------------------------------------------------------
	# 3. Invalid Timestamps, Empty History & Mid-Poll Record Count Change
	# ------------------------------------------------------------------
	def test_parser_invalid_timestamps_empty_and_midpoll_count_change(self):
		# Encode an impossible calendar date: 2026-02-30 12:00:00 (Feb has <= 28 days)
		# Formula: ((26*12*31) + (1*31) + (30-1)) * 86400 + 12*3600
		corrupt_feb30 = ((26 * 12 * 31) + (1 * 31) + 29) * 86400 + 12 * 3600

		buf_mixed = _pack_att_40b(
			[
				(1, "101", 1, datetime(2026, 12, 22, 8, 0, 0), 0),
				(2, "102", 1, corrupt_feb30, 0),
				(3, "103", 1, datetime(2026, 12, 22, 9, 0, 0), 1),
			]
		)
		res = zk_protocol.parse_attendance_buffer(buf_mixed, expected_records=3)
		self.assertEqual(len(res.records), 3)
		self.assertEqual(res.invalid_timestamp_count, 1)
		self.assertEqual(res.records[0].timestamp, datetime(2026, 12, 22, 8, 0, 0))
		self.assertIsNone(res.records[1].timestamp)
		self.assertTrue(bool(res.records[1].raw_timestamp_hex))
		self.assertIn("2026-02-30", res.records[1].timestamp_decode_error or "")
		self.assertEqual(res.records[2].timestamp, datetime(2026, 12, 22, 9, 0, 0))

		# Empty buffer with expected_records=0
		empty_res = zk_protocol.parse_attendance_buffer(struct.pack("<I", 0), expected_records=0)
		self.assertEqual(empty_res.records, [])
		self.assertEqual(empty_res.record_size, 0)

		# Mid-poll count change (+2 records arrived between read_sizes=100 and read_with_buffer=102)
		buf_102_40b = _build_bulk_40b(102, end_time=self._ref_now)
		res_mid_40 = zk_protocol.parse_attendance_buffer(buf_102_40b, expected_records=100)
		self.assertEqual(res_mid_40.record_size, 40)
		self.assertEqual(len(res_mid_40.records), 102)

		# Mid-poll count change on 16-byte compact layout (read_sizes=100, actual=101 -> 1616 bytes)
		recs_101_16b = [(1001 + i, self._ref_now - timedelta(minutes=100 - i), 1, i % 2, 0) for i in range(101)]
		buf_101_16b = _pack_att_16b(recs_101_16b)
		res_mid_16 = zk_protocol.parse_attendance_buffer(buf_101_16b, expected_records=100)
		self.assertEqual(res_mid_16.record_size, 16)
		self.assertEqual(len(res_mid_16.records), 101)

	# ------------------------------------------------------------------
	# 4. Zero Fallback to conn.get_attendance() in Production Adapter
	# ------------------------------------------------------------------
	def test_pyzk_adapter_never_falls_back_to_get_attendance(self):
		called_get_attendance = []

		class LegacyOnlyConn:
			records = 5

			def read_sizes(self):
				return True

			def get_attendance(self):
				called_get_attendance.append(True)
				return []

		cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220")
		adapter = device_adapter.PyZKDeviceAdapter(cfg)
		adapter._conn = LegacyOnlyConn()
		adapter._zk_errors = {}

		with self.assertRaises(device_adapter.DeviceProtocolError) as ctx:
			adapter.get_attendance_records()

		self.assertEqual(ctx.exception.outcome_code, "MISSING_RAW_BUFFER_CAPABILITY")
		self.assertEqual(called_get_attendance, [])

	# ------------------------------------------------------------------
	# 5. Simulated Real TCP Wire Protocol: Handshake, Auth, Identity & Cleanup
	# ------------------------------------------------------------------
	def test_simulated_wire_tcp_handshake_auth_identity_and_disconnect(self):
		# A. Comm Key authentication success (non-zero comm_key=123456)
		with SimulatedZKWireServer(
			serial_number="K70-WIRE-AUTH1",
			comm_key=123456,
			records_count=0,
			users_count=4,
			device_time=datetime(2026, 12, 22, 10, 15, 0),
		) as srv:
			cfg = device_adapter.DeviceConnectionConfig(
				ip_address="192.168.10.220",
				port=srv.port,
				comm_key=123456,
				timeout_seconds=5,
			)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)):
				with adapter:
					ident = adapter.get_identity()
					cap = adapter.get_capacity()
					dev_time = adapter.get_device_time()
					records = adapter.get_attendance_records()

			self.assertEqual(ident.serial_number, "K70-WIRE-AUTH1")
			self.assertEqual(ident.firmware_version, "Ver 6.60 SIM-WIRE")
			self.assertEqual(ident.platform, "ZMM_SIM_TFT")
			self.assertEqual(ident.mac_address, "00:17:61:AA:BB:CC")
			self.assertEqual(cap.users, 4)
			self.assertEqual(cap.records, 0)
			self.assertEqual(cap.records_cap, 80000)
			self.assertEqual(dev_time.isoformat(), "2026-12-22T10:15:00+04:30")
			self.assertEqual(records, [])
			self.assertIn(zk_const.CMD_AUTH, srv.received_commands)
			self.assertIn(zk_const.CMD_EXIT, srv.received_commands)
			# Empty history must skip CMD_ATTLOG_RRQ (1503) completely
			self.assertNotIn(1503, srv.received_commands)
			# Zero mutating commands sent
			for forbidden_cmd in (
				zk_const.CMD_DISABLEDEVICE,
				zk_const.CMD_CLEAR_ATTLOG,
				zk_const.CMD_CLEAR_DATA,
				zk_const.CMD_SET_TIME,
				zk_const.CMD_RESTART,
				zk_const.CMD_POWEROFF,
			):
				self.assertNotIn(forbidden_cmd, srv.received_commands)

		# B. Wrong Comm Key rejected with DeviceAuthError
		with SimulatedZKWireServer(comm_key=654321) as srv_bad_auth:
			cfg = device_adapter.DeviceConnectionConfig(
				ip_address="192.168.10.220",
				port=srv_bad_auth.port,
				comm_key=111111,
				timeout_seconds=5,
			)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_bad_auth)
			):
				with self.assertRaises(device_adapter.DeviceAuthError):
					adapter.connect()

		# C. Non-standard newer-firmware connect error code (e.g. 6001)
		with SimulatedZKWireServer(connect_error_code=6001) as srv_6001:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv_6001.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_6001)
			):
				with self.assertRaises(device_adapter.DeviceProtocolError):
					adapter.connect()

	# ------------------------------------------------------------------
	# 6. Simulated Real TCP Wire: Small Inline & Chunked 8B / 16B / 40B Transfers
	# ------------------------------------------------------------------
	def test_simulated_wire_inline_and_chunked_attendance_across_all_layouts(self):
		# A. Small inline CMD_DATA (5 records of 40B)
		inline_buf = _pack_att_40b(
			[(i + 1, str(200 + i), 1, datetime(2026, 12, 22, 8, i, 0), i % 2) for i in range(5)]
		)
		with SimulatedZKWireServer(
			serial_number="K70-INLINE",
			records_count=5,
			att_buffer=inline_buf,
			inline_small_buffer=True,
		) as srv:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)):
				with adapter:
					punches = adapter.get_attendance_records()
			self.assertEqual(len(punches), 5)
			self.assertEqual(punches[0].device_user_id, "200")
			self.assertEqual(punches[4].device_user_id, "204")
			self.assertEqual(srv.chunk_reads, 0)  # Served inline via CMD_DATA

		# B. Chunked 8-byte legacy attendance + 28-byte user table over TCP wire
		u28 = _pack_users_28b([(1, "5001", "Hassan"), (2, "5002", "Nadia")])
		att8 = _pack_att_8b(
			[
				(1, 1, datetime(2026, 12, 22, 8, 0, 0), 0),
				(2, 4, datetime(2026, 12, 22, 17, 0, 0), 1),
				(77, 1, datetime(2026, 12, 22, 17, 5, 0), 1),
			]
		)
		with SimulatedZKWireServer(
			serial_number="K70-CHUNK-8B",
			records_count=3,
			users_count=2,
			att_buffer=att8,
			user_buffer=u28,
			inline_small_buffer=False,
			use_prepare_data_chunks=True,
		) as srv8:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv8.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv8)):
				with adapter:
					punches = adapter.get_attendance_records()
			self.assertEqual([p.device_user_id for p in punches], ["5001", "5002", "77"])
			self.assertEqual(punches[0].raw_metadata["record_size"], 8)
			self.assertFalse(punches[2].raw_metadata["user_resolved"])
			self.assertGreaterEqual(srv8.free_data_calls, 2)  # Freed both att & user buffers

		# C. Chunked 16-byte compact attendance + 72-byte user table over TCP wire
		u72 = _pack_users_72b([(10, "6001", "Karim")])
		att16 = _pack_att_16b(
			[
				(6001, datetime(2026, 12, 22, 8, 30, 0), 1, 0, 42),
				(6999, datetime(2026, 12, 22, 9, 30, 0), 1, 1, 0),
			]
		)
		with SimulatedZKWireServer(
			serial_number="K70-CHUNK-16B",
			records_count=2,
			users_count=1,
			att_buffer=att16,
			user_buffer=u72,
			inline_small_buffer=False,
			use_prepare_data_chunks=True,
		) as srv16:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv16.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv16)
			):
				with adapter:
					punches = adapter.get_attendance_records()
			self.assertEqual(len(punches), 2)
			self.assertEqual(punches[0].device_user_id, "6001")
			self.assertEqual(punches[0].device_record_uid, 10)
			self.assertEqual(punches[0].raw_metadata["workcode"], 42)
			self.assertFalse(punches[1].raw_metadata["user_resolved"])

	# ------------------------------------------------------------------
	# 7. Malformed Packets, Timeout, Chunk Retry, Abrupt Drop & Pull Recovery
	# ------------------------------------------------------------------
	def test_simulated_wire_faults_interruption_and_e2e_recovery(self):
		# A. Malformed TCP top header
		with SimulatedZKWireServer(malformed_connect_header=True) as srv_bad:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv_bad.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_bad)
			):
				with self.assertRaises(device_adapter.DeviceNetworkError):
					adapter.connect()

		# B. Socket timeout during connect/read
		with SimulatedZKWireServer(stall_on_command=zk_const.CMD_GET_TIME, stall_seconds=6.0) as srv_slow:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv_slow.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_slow)
			):
				with adapter:
					# Shorten real socket timeout to 0.3s in test to avoid waiting 5s
					adapter._conn._ZK__sock.settimeout(0.3)
					with self.assertRaises(device_adapter.DeviceTimeoutError):
						adapter.get_device_time()

		# C. Transient error on first chunk attempt -> PyZK retries chunk and succeeds!
		buf_3k = _build_bulk_40b(3_000, end_time=self._ref_now)  # 120 KB -> 2 TCP chunks (65,472 + remainder)
		with SimulatedZKWireServer(
			serial_number="K70-RETRY",
			records_count=3_000,
			att_buffer=buf_3k,
			inline_small_buffer=False,
			transient_bad_chunk_once=True,
		) as srv_retry:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.220", port=srv_retry.port, timeout_seconds=5)
			adapter = device_adapter.PyZKDeviceAdapter(cfg)
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_retry)
			):
				with adapter:
					punches = adapter.get_attendance_records()
			self.assertEqual(len(punches), 3_000)
			self.assertEqual(srv_retry.chunk_reads, 3)  # 1 failed + 2 succeeded

		# D. Abrupt TCP RST mid-chunk (chunk 2 of 3) during zk_pull -> Offline + watermark preserved -> Recovery!
		dev = self._create_device("WIRE_RECOV")
		initial_wm = self._ref_now - timedelta(minutes=25)
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", initial_wm)
		buf_4k = _build_bulk_40b(4_000, end_time=self._ref_now)  # 160 KB -> 3 TCP chunks

		with SimulatedZKWireServer(
			serial_number=dev.serial_number,
			records_count=4_000,
			att_buffer=buf_4k,
			inline_small_buffer=False,
			drop_chunk_call_number=2,
			device_time=self._ref_now,
		) as srv_drop:
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_drop)
			):
				res_fail = zk_pull.pull_device_punches(
					dev.name,
					reference_now=self._ref_now,
					site_timezone="Asia/Kabul",
				)
			self.assertEqual(res_fail.status, "Failed")
			self.assertEqual(res_fail.watermark_after, constants.format_punch_time(initial_wm))
			self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Offline")
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 0)

			# Now clear fault and re-pull -> full recovery!
			srv_drop.drop_chunk_call_number = None
			srv_drop.chunk_reads = 0
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_drop)
			):
				res_ok = zk_pull.pull_device_punches(
					dev.name,
					reference_now=self._ref_now,
					site_timezone="Asia/Kabul",
				)
			self.assertEqual(res_ok.status, "Success")
			self.assertEqual(res_ok.records_fetched, 4_000)
			# cutoff = initial_wm (-25m) - 10m overlap = -35m -> 36 recent records staged
			self.assertEqual(res_ok.records_new, 36)
			self.assertEqual(res_ok.watermark_after, constants.format_punch_time(self._ref_now))
			self.assertEqual(frappe.db.get_value("Biometric Device", dev.name, "connection_status"), "Online")

	# ------------------------------------------------------------------
	# 8. Large 10k & 80k Multi-Chunk Wire Transfer + Relative Performance Comparison
	# ------------------------------------------------------------------
	def test_simulated_wire_10k_and_80k_multi_chunk_and_performance_comparison(self):
		buf_10k = _build_bulk_40b(10_000, end_time=self._ref_now)  # 400 KB (~7 TCP chunks)
		buf_80k = _build_bulk_40b(80_000, end_time=self._ref_now)  # 3.2 MB (~50 TCP chunks)

		# Measure real PyZK TCP chunked transport + our zero-copy parser at 10k and 80k
		with SimulatedZKWireServer(
			serial_number="K70-WIRE-10K",
			records_count=10_000,
			att_buffer=buf_10k,
			inline_small_buffer=False,
		) as srv_10k:
			cfg_10k = device_adapter.DeviceConnectionConfig(
				ip_address="192.168.10.220", port=srv_10k.port, timeout_seconds=10
			)
			gc.collect()
			t0 = time.perf_counter()
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_10k)
			):
				with device_adapter.PyZKDeviceAdapter(cfg_10k) as adapter_10k:
					recs_10k = adapter_10k.get_attendance_records()
			t_wire_10k = time.perf_counter() - t0
			chunks_10k = srv_10k.chunk_reads
			free_10k = srv_10k.free_data_calls

		self.assertEqual(len(recs_10k), 10_000)
		self.assertGreater(chunks_10k, 1)
		self.assertEqual(free_10k, 1)

		with SimulatedZKWireServer(
			serial_number="K70-WIRE-80K",
			records_count=80_000,
			att_buffer=buf_80k,
			inline_small_buffer=False,
		) as srv_80k:
			cfg_80k = device_adapter.DeviceConnectionConfig(
				ip_address="192.168.10.220", port=srv_80k.port, timeout_seconds=15
			)
			gc.collect()
			t0 = time.perf_counter()
			with patch.object(
				device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv_80k)
			):
				with device_adapter.PyZKDeviceAdapter(cfg_80k) as adapter_80k:
					recs_80k = adapter_80k.get_attendance_records()
			t_wire_80k = time.perf_counter() - t0
			chunks_80k = srv_80k.chunk_reads
			free_80k = srv_80k.free_data_calls

		self.assertEqual(len(recs_80k), 80_000)
		self.assertGreaterEqual(chunks_80k, 45)
		self.assertEqual(free_80k, 1)

		# Compare pure parse performance: zero-copy parse_attendance_buffer vs unmodified PyZK 0.9 at 80k
		gc.collect()
		tracemalloc.start()
		t0 = time.perf_counter()
		zc_res = zk_protocol.parse_attendance_buffer(buf_80k, expected_records=80_000)
		t_zc_80k = time.perf_counter() - t0
		_c, zc_peak = tracemalloc.get_traced_memory()
		tracemalloc.stop()
		self.assertEqual(len(zc_res.records), 80_000)

		gc.collect()
		zk_legacy = RealZK("192.168.10.220", ommit_ping=True)
		zk_legacy.read_sizes = lambda: setattr(zk_legacy, "records", 80_000) or True
		zk_legacy.get_users = lambda: []
		zk_legacy.read_with_buffer = lambda cmd, fct=0, ext=0: (buf_80k, len(buf_80k))
		t0 = time.perf_counter()
		legacy_rows = zk_legacy.get_attendance()
		t_legacy_80k = time.perf_counter() - t0
		self.assertEqual(len(legacy_rows), 80_000)

		# Spot-check first & last record equivalence on 80k dataset
		self.assertEqual(zc_res.records[0].user_id, legacy_rows[0].user_id)
		self.assertEqual(zc_res.records[0].timestamp, legacy_rows[0].timestamp)
		self.assertEqual(zc_res.records[-1].user_id, legacy_rows[-1].user_id)
		self.assertEqual(zc_res.records[-1].timestamp, legacy_rows[-1].timestamp)

		wire_scale = t_wire_80k / max(t_wire_10k, 1e-9)
		speedup = t_legacy_80k / max(t_wire_80k, 1e-9)
		print(
			f"\n[PROTO-BENCH][wire+zero-copy 10k] chunks={chunks_10k} time={t_wire_10k:.4f}s "
			f"rate={10_000 / t_wire_10k:,.0f} rec/s"
		)
		print(
			f"[PROTO-BENCH][wire+zero-copy 80k] chunks={chunks_80k} time={t_wire_80k:.4f}s "
			f"rate={80_000 / t_wire_80k:,.0f} rec/s scale_80k_vs_10k={wire_scale:.2f}x"
		)
		print(
			f"[PROTO-BENCH][parse-only zero-copy 80k (with tracemalloc)] time={t_zc_80k:.4f}s "
			f"peak_mem={zc_peak / (1024 * 1024):.2f} MiB"
		)
		print(
			f"[PROTO-BENCH][unmodified pyzk==0.9 get_attendance 80k] time={t_legacy_80k:.4f}s "
			f"wire_end_to_end_speedup={speedup:.1f}x"
		)

		# Relative invariant (non-flaky across machines): full wire+zero-copy 80k beats in-memory pyzk 80k
		self.assertLess(t_wire_80k, t_legacy_80k)

	# ------------------------------------------------------------------
	# 9. Production Hardening: Clean TCP EOF Abort, 40-Byte Workcode & Zero-Copy User Audit
	# ------------------------------------------------------------------
	def test_hardened_zk_clean_eof_40b_workcode_and_zero_copy_users(self):
		# 1. 40-byte attendance workcode extraction (bytes 32-35 little-endian uint32)
		ts_u32 = zk_protocol.encode_zk_time(datetime(2026, 12, 22, 9, 15, 0))
		rec_wc = struct.pack("<H24sB4sBI4s", 1, b"00105".ljust(24, b"\x00"), 1, struct.pack("<I", ts_u32), 0, 777123, b"\x00" * 4)
		rec_no_wc = struct.pack("<H24sB4sBI4s", 2, b"106".ljust(24, b"\x00"), 1, struct.pack("<I", ts_u32 + 60), 1, 0, b"\x00" * 4)
		raw_buf = struct.pack("<I", len(rec_wc) + len(rec_no_wc)) + rec_wc + rec_no_wc

		parsed = zk_protocol.parse_attendance_buffer(raw_buf, expected_records=2)
		self.assertEqual(parsed.record_size, 40)
		self.assertEqual(parsed.records[0].user_id, "00105")
		self.assertEqual(parsed.records[0].workcode, 777123)
		self.assertIsNone(parsed.records[1].workcode)

		# 2. _HardenedZK clean TCP EOF during _ZK__recieve_raw_data MUST fail fast (< 1s, never infinite loop)
		HardenedZK, zk_errors = device_adapter.PyZKDeviceAdapter._import_zk()
		srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		srv_sock.bind(("127.0.0.1", 0))
		srv_sock.listen(1)
		port = srv_sock.getsockname()[1]

		def _eof_peer():
			try:
				conn, _addr = srv_sock.accept()
				conn.sendall(b"PARTIAL")
				conn.shutdown(socket.SHUT_RDWR)
				conn.close()
			except OSError:
				pass
			finally:
				srv_sock.close()

		t_peer = threading.Thread(target=_eof_peer, daemon=True)
		t_peer.start()
		client_sock = socket.create_connection(("127.0.0.1", port), timeout=3)
		try:
			zk_inst = HardenedZK("127.0.0.1", port=port, timeout=5, ommit_ping=True)
			zk_inst._ZK__sock = client_sock
			t0 = time.monotonic()
			with self.assertRaises(zk_errors["ZKNetworkError"]) as ctx:
				zk_inst._ZK__recieve_raw_data(1024)
			elapsed = time.monotonic() - t0
			self.assertLess(elapsed, 2.0)
			self.assertIn("EOF", str(ctx.exception))
		finally:
			client_sock.close()
			t_peer.join(timeout=2)

		# 3. Real simulated wire zero-copy get_enrolled_users() and 40-byte workcode preservation
		users_buf = _pack_users_72b([(1, "00105", "K70 LeadZero"), (2, "106", "K70 Normal")])
		with SimulatedZKWireServer(
			serial_number="K70-WIRE-WC",
			records_count=2,
			att_buffer=raw_buf,
			users_count=2,
			user_buffer=users_buf,
		) as srv:
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.221", port=srv.port, timeout_seconds=10)
			with patch.object(device_adapter.PyZKDeviceAdapter, "_import_zk", side_effect=_make_loopback_zk_importer(srv)):
				with device_adapter.PyZKDeviceAdapter(cfg) as adapter:
					punches = adapter.get_attendance_records()
					users = adapter.get_enrolled_users()

		self.assertEqual(len(punches), 2)
		self.assertEqual(punches[0].device_user_id, "00105")
		self.assertEqual(punches[0].raw_metadata.get("workcode"), 777123)
		self.assertNotIn("workcode", punches[1].raw_metadata)
		self.assertEqual([(u.uid, u.user_id, u.name) for u in users], [(1, "00105", "K70 LeadZero"), (2, "106", "K70 Normal")])
