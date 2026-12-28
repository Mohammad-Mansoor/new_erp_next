# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 2.2C synthetic performance & memory benchmark suite (measurement & analysis only).

Constraints observed:
- Uses 100% synthetic in-memory data; zero physical devices, zero network calls,
  zero restored/business data.
- Separates correctness tests from performance measurements.
- Does NOT create 80,000 persistent Frappe documents in MariaDB.
- Does NOT use arbitrary strict wall-clock assertions that flake across hardware.
- Does NOT modify ``pyzk`` or any existing production module.
- Cleans up all temporary test fixtures on ``development.localhost``.
"""

from __future__ import annotations

import gc
import secrets
import struct
import time
import tracemalloc
from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import constants, device_adapter, usb_import, zk_pull


def _zk_encode_time(ts: datetime) -> int:
	"""Reproduce ZKTeco EncodeTime integer packing (matches zk/base.py::__encode_time)."""
	return (
		((ts.year % 100) * 12 * 31 + ((ts.month - 1) * 31) + ts.day - 1) * 86400
		+ (ts.hour * 60 + ts.minute) * 60
		+ ts.second
	)


def _zk_decode_time_int(encoded: int) -> datetime:
	"""Decode ZKTeco 32-bit packed timestamp integer into naive datetime."""
	second = encoded % 60
	encoded //= 60
	minute = encoded % 60
	encoded //= 60
	hour = encoded % 24
	encoded //= 24
	day = encoded % 31 + 1
	encoded //= 31
	month = encoded % 12 + 1
	year = encoded // 12 + 2000
	return datetime(year, month, day, hour, minute, second)


def _build_synthetic_40byte_buffer(count: int, *, end_time: datetime) -> bytes:
	"""Build a synthetic 40-byte-per-record ZKTeco attendance binary buffer in memory.

	Note (UNVERIFIED for ZKTeco K70):
	The 40-byte ``<H24sB4sB8s`` format corresponds to ``pyzk==0.9``'s default TFT
	attendance parser branch; actual K70 wire format remains UNVERIFIED until Step 2.3.
	"""
	record_struct = struct.Struct("<H24sB4sB8s")
	u32_struct = struct.Struct("<I")
	chunks = [u32_struct.pack(count * 40)]
	start_time = end_time - timedelta(minutes=count - 1)
	pad8 = b"\x00" * 8

	for i in range(count):
		uid = (i % 65535) + 1
		user_id_bytes = str(1001 + (i % 200)).encode("ascii").ljust(24, b"\x00")[:24]
		status = 1  # Fingerprint (synthetic)
		ts_bytes = u32_struct.pack(_zk_encode_time(start_time + timedelta(minutes=i)))
		punch = i % 2
		chunks.append(record_struct.pack(uid, user_id_bytes, status, ts_bytes, punch, pad8))

	return b"".join(chunks)


def _reference_zero_copy_parse_40byte(buffer: bytes) -> list[tuple[str, datetime, int, int, int]]:
	"""Test-only reference O(N) parser using memoryview + struct.unpack_from (zero slicing).

	Used strictly inside Step 2.2C benchmarks to quantify the exact overhead of
	``pyzk==0.9``'s O(N^2) ``attendance_data = attendance_data[40:]`` loop.
	"""
	from zk.attendance import Attendance

	view = memoryview(buffer)
	if len(view) < 4:
		return []
	payload = view[4:]
	record_struct = struct.Struct("<H24sB4sB8s")
	u32_struct = struct.Struct("<I")
	n_records = len(payload) // 40
	out = []
	unpack_from = record_struct.unpack_from
	u32_unpack = u32_struct.unpack

	for offset in range(0, n_records * 40, 40):
		uid, raw_user_id, status, raw_ts, punch, _space = unpack_from(payload, offset)
		nul_idx = raw_user_id.find(b"\x00")
		user_id = (raw_user_id[:nul_idx] if nul_idx != -1 else raw_user_id).decode("ascii", errors="ignore")
		ts = _zk_decode_time_int(u32_unpack(raw_ts)[0])
		out.append(Attendance(user_id, ts, status, punch, uid))
	return out


def _build_synthetic_raw_punches(count: int, *, end_time: datetime) -> list[device_adapter.RawPunchRecord]:
	"""Generate ``count`` synthetic RawPunchRecord objects spaced 1 minute apart."""
	start_time = end_time - timedelta(minutes=count - 1)
	return [
		device_adapter.RawPunchRecord(
			device_user_id=str(1001 + (i % 200)),
			punch_time=start_time + timedelta(minutes=i),
			punch_state_code=i % 2,
			verify_type_code=1,
			device_record_uid=(i % 65535) + 1,
		)
		for i in range(count)
	]


def _build_synthetic_usb_text(count: int, *, end_time: datetime) -> str:
	"""Generate ``count`` synthetic generic ZKTeco tab-separated attendance lines."""
	start_time = end_time - timedelta(minutes=count - 1)
	lines = []
	for i in range(count):
		ts_str = (start_time + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
		lines.append(f"{1001 + (i % 200)}\t{ts_str}\t1\t{i % 2}\t0\t0")
	return "\n".join(lines) + "\n"


def _measure_wall_and_peak_memory(fn, *, measure_memory: bool = True) -> dict[str, float]:
	"""Measure pure uninstrumented wall time first, then peak Python heap via tracemalloc."""
	gc.collect()
	t0 = time.perf_counter()
	result = fn()
	elapsed_s = time.perf_counter() - t0

	peak_mib = 0.0
	if measure_memory:
		del result
		gc.collect()
		tracemalloc.start()
		try:
			mem_res = fn()
			_curr, peak_bytes = tracemalloc.get_traced_memory()
			peak_mib = peak_bytes / (1024 * 1024)
			del mem_res
		finally:
			tracemalloc.stop()
		gc.collect()
	else:
		del result
		gc.collect()

	return {"elapsed_s": elapsed_s, "peak_mib": peak_mib}


def _run_unmodified_pyzk_get_attendance(buffer: bytes, record_count: int):
	"""Execute unmodified installed pyzk.ZK.get_attendance() against an in-memory buffer."""
	from zk import ZK

	zk = ZK("192.168.10.201", port=4370, timeout=10, password=0, force_udp=False, ommit_ping=True)
	zk.read_sizes = lambda: setattr(zk, "records", record_count) or True
	zk.get_users = lambda: []
	zk.read_with_buffer = lambda command, fct=0, ext=0: (buffer, len(buffer))
	return zk.get_attendance()


class TestBiometricPhase2Performance(FrappeTestCase):
	"""Synthetic correctness + performance benchmarks for Step 2.2C (development.localhost only)."""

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
		self.branch_name = self._create_branch(f"_JK_PERF_BR_{self._run_tag}")
		self.branch_id = f"PERF_BR_{self._run_tag}"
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
		cfg.api_key = f"perf_key_{self._run_tag}"
		cfg.api_secret = f"perf_secret_{self._run_tag}"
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

	def _create_device(self, suffix: str) -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Biometric Device",
				"device_name": f"K70-PERF-{self._run_tag}-{suffix}",
				"device_model": "Other ZKTeco",
				"serial_number": f"K70PERFSN-{self._run_tag}-{suffix}",
				"branch": self.branch_name,
				"branch_id": self.branch_id,
				"enabled": 1,
				"ip_address": "192.168.10.210",
				"port": 4370,
				"comm_key": 0,
				"socket_timeout_seconds": 30,
				"poll_interval_minutes": 2,
				"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
			}
		).insert(ignore_permissions=True)
		self._created_docs.append(("Biometric Device", doc.name))
		return doc

	# ------------------------------------------------------------------
	# 1. Correctness Suite (Strictly Separated from Performance Measurements)
	# ------------------------------------------------------------------
	def test_correctness_synthetic_parser_equivalence_and_staging(self):
		"""Verify bit-for-bit equivalence between pyzk==0.9 and reference O(N) parser + staging accuracy."""
		buf = _build_synthetic_40byte_buffer(250, end_time=self._ref_now)
		pyzk_rows = _run_unmodified_pyzk_get_attendance(buf, 250)
		ref_rows = _reference_zero_copy_parse_40byte(buf)

		self.assertEqual(len(pyzk_rows), 250)
		self.assertEqual(len(ref_rows), 250)
		for a, b in zip(pyzk_rows, ref_rows, strict=True):
			self.assertEqual(a.uid, b.uid)
			self.assertEqual(a.user_id, b.user_id)
			self.assertEqual(a.timestamp, b.timestamp)
			self.assertEqual(a.status, b.status)
			self.assertEqual(a.punch, b.punch)

		# Verify incremental cutoff & deterministic UID behavior on small controlled staging run
		dev = self._create_device("CORR")
		records = _build_synthetic_raw_punches(50, end_time=self._ref_now)
		# Set watermark 10 minutes before end_time with 10-min overlap -> cutoff = end_time - 20 min -> 21 records
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", self._ref_now - timedelta(minutes=10))
		conn_cfg = device_adapter.build_connection_config(dev)
		fake = device_adapter.FakeBiometricDeviceAdapter(
			conn_cfg,
			identity=device_adapter.DeviceIdentity(serial_number=dev.serial_number, firmware_version="SIM-PERF"),
			device_time=self._ref_now,
			records=records,
		)
		res = zk_pull.pull_device_punches(
			dev.name,
			adapter=fake,
			reference_now=self._ref_now,
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.records_fetched, 50)
		self.assertEqual(res.records_new, 21)
		self.assertEqual(res.records_skipped_before_cutoff, 29)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 21)

	# ------------------------------------------------------------------
	# 2. Benchmark: Unmodified pyzk==0.9 get_attendance() vs O(N) Reference (10k vs 80k)
	# ------------------------------------------------------------------
	def test_benchmark_pyzk_get_attendance_10k_vs_80k(self):
		"""Measure unmodified pyzk==0.9 O(N^2) byte-slicing vs O(N) memoryview at 10k and 80k."""
		buf_10k = _build_synthetic_40byte_buffer(10_000, end_time=self._ref_now)
		buf_80k = _build_synthetic_40byte_buffer(80_000, end_time=self._ref_now)

		pyzk_10k = _measure_wall_and_peak_memory(lambda: _run_unmodified_pyzk_get_attendance(buf_10k, 10_000))
		pyzk_80k = _measure_wall_and_peak_memory(lambda: _run_unmodified_pyzk_get_attendance(buf_80k, 80_000))

		ref_10k = _measure_wall_and_peak_memory(lambda: _reference_zero_copy_parse_40byte(buf_10k))
		ref_80k = _measure_wall_and_peak_memory(lambda: _reference_zero_copy_parse_40byte(buf_80k))

		pyzk_scale = pyzk_80k["elapsed_s"] / max(pyzk_10k["elapsed_s"], 1e-9)
		ref_scale = ref_80k["elapsed_s"] / max(ref_10k["elapsed_s"], 1e-9)
		speedup_80k = pyzk_80k["elapsed_s"] / max(ref_80k["elapsed_s"], 1e-9)

		print(
			f"\n[BENCHMARK][pyzk==0.9 get_attendance 10k] "
			f"time={pyzk_10k['elapsed_s']:.4f}s rate={10_000 / pyzk_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={pyzk_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][pyzk==0.9 get_attendance 80k] "
			f"time={pyzk_80k['elapsed_s']:.4f}s rate={80_000 / pyzk_80k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={pyzk_80k['peak_mib']:.2f} MiB scale_80k_vs_10k={pyzk_scale:.2f}x"
		)
		print(
			f"[BENCHMARK][reference O(N) memoryview 10k] "
			f"time={ref_10k['elapsed_s']:.4f}s rate={10_000 / ref_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={ref_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][reference O(N) memoryview 80k] "
			f"time={ref_80k['elapsed_s']:.4f}s rate={80_000 / ref_80k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={ref_80k['peak_mib']:.2f} MiB scale_80k_vs_10k={ref_scale:.2f}x "
			f"speedup_vs_pyzk_80k={speedup_80k:.1f}x"
		)

		# Sanity check only (no brittle hardware-dependent timing thresholds)
		self.assertEqual(len(_reference_zero_copy_parse_40byte(buf_80k)), 80_000)

	# ------------------------------------------------------------------
	# 3. Benchmark: Adapter Wrapping & zk_pull Preparation Pipeline (10k vs 80k, In-Memory)
	# ------------------------------------------------------------------
	def test_benchmark_adapter_and_prepare_pipeline_10k_vs_80k(self):
		"""Measure PyZKDeviceAdapter conversion & zk_pull._prepare_candidate_punches at 10k and 80k."""
		buf_10k = _build_synthetic_40byte_buffer(10_000, end_time=self._ref_now)
		buf_80k = _build_synthetic_40byte_buffer(80_000, end_time=self._ref_now)

		def _wrap_via_pyzk_adapter(raw_buffer: bytes, record_count: int):
			cfg = device_adapter.DeviceConnectionConfig(ip_address="192.168.10.210")
			adapter = device_adapter.PyZKDeviceAdapter(cfg)

			class _StubConn:
				records = record_count

				def read_sizes(self):
					self.records = record_count
					return True

				def read_with_buffer(self, command, fct=0, ext=0):
					return raw_buffer, len(raw_buffer)

			adapter._conn = _StubConn()
			adapter._zk_errors = {}
			return adapter.get_attendance_records()

		wrap_10k = _measure_wall_and_peak_memory(lambda: _wrap_via_pyzk_adapter(buf_10k, 10_000))
		wrap_80k = _measure_wall_and_peak_memory(lambda: _wrap_via_pyzk_adapter(buf_80k, 80_000))
		wrap_scale = wrap_80k["elapsed_s"] / max(wrap_10k["elapsed_s"], 1e-9)

		print(
			f"\n[BENCHMARK][PyZKDeviceAdapter wrap 10k] "
			f"time={wrap_10k['elapsed_s']:.4f}s rate={10_000 / wrap_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={wrap_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][PyZKDeviceAdapter wrap 80k] "
			f"time={wrap_80k['elapsed_s']:.4f}s rate={80_000 / wrap_80k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={wrap_80k['peak_mib']:.2f} MiB scale_80k_vs_10k={wrap_scale:.2f}x"
		)

		raw_10k = _build_synthetic_raw_punches(10_000, end_time=self._ref_now)
		raw_80k = _build_synthetic_raw_punches(80_000, end_time=self._ref_now)
		sn = f"K70-BENCH-{self._run_tag}"
		steady_cutoff = self._ref_now - timedelta(minutes=49)  # Leaves newest 50 records in active window

		# Regime A: Steady-state incremental poll (50 recent punches, 9,950 / 79,950 historical)
		inc_10k = _measure_wall_and_peak_memory(
			lambda: zk_pull._prepare_candidate_punches(
				raw_records=raw_10k,
				expected_sn=sn,
				adapter_name="fake_k70",
				device_timezone="Asia/Kabul",
				site_timezone="Asia/Kabul",
				site_now=self._ref_now,
				cutoff_dt=steady_cutoff,
			)
		)
		inc_80k = _measure_wall_and_peak_memory(
			lambda: zk_pull._prepare_candidate_punches(
				raw_records=raw_80k,
				expected_sn=sn,
				adapter_name="fake_k70",
				device_timezone="Asia/Kabul",
				site_timezone="Asia/Kabul",
				site_now=self._ref_now,
				cutoff_dt=steady_cutoff,
			)
		)
		inc_scale = inc_80k["elapsed_s"] / max(inc_10k["elapsed_s"], 1e-9)

		# Regime B: Full Day-1 backfill preparation (cutoff_dt=None, all 10k / 80k hashed + serialized)
		full_10k = _measure_wall_and_peak_memory(
			lambda: zk_pull._prepare_candidate_punches(
				raw_records=raw_10k,
				expected_sn=sn,
				adapter_name="fake_k70",
				device_timezone="Asia/Kabul",
				site_timezone="Asia/Kabul",
				site_now=self._ref_now,
				cutoff_dt=None,
			)
		)
		full_80k = _measure_wall_and_peak_memory(
			lambda: zk_pull._prepare_candidate_punches(
				raw_records=raw_80k,
				expected_sn=sn,
				adapter_name="fake_k70",
				device_timezone="Asia/Kabul",
				site_timezone="Asia/Kabul",
				site_now=self._ref_now,
				cutoff_dt=None,
			)
		)
		full_scale = full_80k["elapsed_s"] / max(full_10k["elapsed_s"], 1e-9)

		print(
			f"[BENCHMARK][zk_pull prepare steady-state 10k (50 active)] "
			f"time={inc_10k['elapsed_s']:.4f}s rate={10_000 / inc_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={inc_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][zk_pull prepare steady-state 80k (50 active)] "
			f"time={inc_80k['elapsed_s']:.4f}s rate={80_000 / inc_80k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={inc_80k['peak_mib']:.2f} MiB scale_80k_vs_10k={inc_scale:.2f}x"
		)
		print(
			f"[BENCHMARK][zk_pull prepare full-backfill 10k] "
			f"time={full_10k['elapsed_s']:.4f}s rate={10_000 / full_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={full_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][zk_pull prepare full-backfill 80k] "
			f"time={full_80k['elapsed_s']:.4f}s rate={80_000 / full_80k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={full_80k['peak_mib']:.2f} MiB scale_80k_vs_10k={full_scale:.2f}x"
		)

		# Correctness assertions on returned counts
		prep_inc, skipped_inc, _dups, inv_inc, _w = zk_pull._prepare_candidate_punches(
			raw_records=raw_80k,
			expected_sn=sn,
			adapter_name="fake_k70",
			device_timezone="Asia/Kabul",
			site_timezone="Asia/Kabul",
			site_now=self._ref_now,
			cutoff_dt=steady_cutoff,
		)
		self.assertEqual(len(prep_inc), 50)
		self.assertEqual(skipped_inc, 79_950)
		self.assertEqual(inv_inc, 0)

	# ------------------------------------------------------------------
	# 4. Benchmark: End-to-End Incremental Pull on development.localhost (10k vs 80k History)
	# ------------------------------------------------------------------
	def test_benchmark_end_to_end_incremental_pull_10k_vs_80k_history(self):
		"""Measure full pull_device_punches() with 10k & 80k device history (staging only 50 recent rows)."""
		dev_10k = self._create_device("E2E10K")
		dev_80k = self._create_device("E2E80K")

		# Set watermark so overlap window yields exactly 50 recent rows (no 80k DB bloat!)
		wm = self._ref_now - timedelta(minutes=39)  # wm - 10m overlap = end_time - 49m -> 50 records
		frappe.db.set_value("Biometric Device", dev_10k.name, "last_pulled_punch_time", wm)
		frappe.db.set_value("Biometric Device", dev_80k.name, "last_pulled_punch_time", wm)

		raw_10k = _build_synthetic_raw_punches(10_000, end_time=self._ref_now)
		raw_80k = _build_synthetic_raw_punches(80_000, end_time=self._ref_now)

		fake_10k = device_adapter.FakeBiometricDeviceAdapter(
			device_adapter.build_connection_config(dev_10k),
			identity=device_adapter.DeviceIdentity(serial_number=dev_10k.serial_number, firmware_version="SIM-10K"),
			capacity=device_adapter.DeviceCapacity(users=200, users_cap=2000, records=10_000, records_cap=80_000),
			device_time=self._ref_now,
			records=raw_10k,
		)
		fake_80k = device_adapter.FakeBiometricDeviceAdapter(
			device_adapter.build_connection_config(dev_80k),
			identity=device_adapter.DeviceIdentity(serial_number=dev_80k.serial_number, firmware_version="SIM-80K"),
			capacity=device_adapter.DeviceCapacity(users=200, users_cap=2000, records=80_000, records_cap=80_000),
			device_time=self._ref_now,
			records=raw_80k,
		)

		gc.collect()
		t0 = time.perf_counter()
		res_10k_new = zk_pull.pull_device_punches(
			dev_10k.name, adapter=fake_10k, reference_now=self._ref_now, site_timezone="Asia/Kabul"
		)
		t_10k_new = time.perf_counter() - t0

		t0 = time.perf_counter()
		res_10k_dup = zk_pull.pull_device_punches(
			dev_10k.name, adapter=fake_10k, reference_now=self._ref_now, site_timezone="Asia/Kabul"
		)
		t_10k_dup = time.perf_counter() - t0

		gc.collect()
		t0 = time.perf_counter()
		res_80k_new = zk_pull.pull_device_punches(
			dev_80k.name, adapter=fake_80k, reference_now=self._ref_now, site_timezone="Asia/Kabul"
		)
		t_80k_new = time.perf_counter() - t0

		t0 = time.perf_counter()
		res_80k_dup = zk_pull.pull_device_punches(
			dev_80k.name, adapter=fake_80k, reference_now=self._ref_now, site_timezone="Asia/Kabul"
		)
		t_80k_dup = time.perf_counter() - t0

		print(
			f"\n[BENCHMARK][e2e pull 10k history + 50 new DB rows] "
			f"time={t_10k_new:.4f}s rate={10_000 / t_10k_new:,.0f} scanned/s"
		)
		print(
			f"[BENCHMARK][e2e pull 10k history + 0 new (steady-state dup)] "
			f"time={t_10k_dup:.4f}s rate={10_000 / t_10k_dup:,.0f} scanned/s"
		)
		print(
			f"[BENCHMARK][e2e pull 80k history + 50 new DB rows] "
			f"time={t_80k_new:.4f}s rate={80_000 / t_80k_new:,.0f} scanned/s "
			f"scale_new={t_80k_new / max(t_10k_new, 1e-9):.2f}x"
		)
		print(
			f"[BENCHMARK][e2e pull 80k history + 0 new (steady-state dup)] "
			f"time={t_80k_dup:.4f}s rate={80_000 / t_80k_dup:,.0f} scanned/s "
			f"scale_dup={t_80k_dup / max(t_10k_dup, 1e-9):.2f}x"
		)

		self.assertEqual(res_10k_new.status, "Success")
		self.assertEqual(res_10k_new.records_new, 50)
		self.assertEqual(res_10k_dup.records_new, 0)
		self.assertEqual(res_80k_new.status, "Success")
		self.assertEqual(res_80k_new.records_new, 50)
		self.assertEqual(res_80k_dup.records_new, 0)

	# ------------------------------------------------------------------
	# 5. Benchmark: USB Text Parser In-Memory Scaling (10k vs 50k Cap)
	# ------------------------------------------------------------------
	def test_benchmark_usb_text_parser_10k_vs_50k(self):
		"""Measure in-memory usb_import.parse_usb_attendance_text() at 10k and 50k (MAX_USB_IMPORT_ROWS)."""
		text_10k = _build_synthetic_usb_text(10_000, end_time=self._ref_now)
		text_50k = _build_synthetic_usb_text(50_000, end_time=self._ref_now)
		sn = f"K70-USB-BENCH-{self._run_tag}"

		usb_10k = _measure_wall_and_peak_memory(
			lambda: usb_import.parse_usb_attendance_text(
				text_10k,
				device_serial_number=sn,
				site_timezone="Asia/Kabul",
				reference_now=self._ref_now,
			)
		)
		usb_50k = _measure_wall_and_peak_memory(
			lambda: usb_import.parse_usb_attendance_text(
				text_50k,
				device_serial_number=sn,
				site_timezone="Asia/Kabul",
				reference_now=self._ref_now,
			)
		)
		usb_scale = usb_50k["elapsed_s"] / max(usb_10k["elapsed_s"], 1e-9)

		print(
			f"\n[BENCHMARK][usb_import parse 10k lines] "
			f"time={usb_10k['elapsed_s']:.4f}s rate={10_000 / usb_10k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={usb_10k['peak_mib']:.2f} MiB"
		)
		print(
			f"[BENCHMARK][usb_import parse 50k lines (MAX_USB_IMPORT_ROWS)] "
			f"time={usb_50k['elapsed_s']:.4f}s rate={50_000 / usb_50k['elapsed_s']:,.0f} rec/s "
			f"peak_mem={usb_50k['peak_mib']:.2f} MiB scale_50k_vs_10k={usb_scale:.2f}x"
		)

		parsed, total_lines, malformed, _warnings = usb_import.parse_usb_attendance_text(
			text_10k,
			device_serial_number=sn,
			site_timezone="Asia/Kabul",
			reference_now=self._ref_now,
		)
		self.assertEqual(total_lines, 10_000)
		self.assertEqual(len(parsed), 10_000)
		self.assertEqual(malformed, 0)
