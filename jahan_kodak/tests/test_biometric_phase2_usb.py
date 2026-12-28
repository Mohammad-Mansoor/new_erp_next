# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Step 2.2B test suite for configurable generic ZKTeco USB attendance-text importer.

Executes strictly on ``development.localhost``. Zero physical device probes or
network calls occur. Cleans up all created DB records and uploaded test files.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from jahan_kodak.biometric import constants, locks, usb_import


class TestBiometricPhase2USBImport(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._run_tag = secrets.token_hex(4).upper()
		self._created_docs: list[tuple[str, str]] = []
		self._created_files: list[str] = []
		self._created_disk_paths: list[str] = []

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
		self.branch_name = self._create_branch(f"_JK_USB_BR_{self._run_tag}")
		self.branch_id = f"USB_BR_{self._run_tag}"
		self.other_branch_id = f"USB_BR_OTHER_{self._run_tag}"
		self._set_branch_config(enabled=1)

	def tearDown(self):
		frappe.set_user("Administrator")

		frappe.db.delete("Biometric Punch Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})
		frappe.db.delete("Attendance Sync Run Log", {"branch_id": ("in", [self.branch_id, self.other_branch_id])})

		for file_doc_name in reversed(self._created_files):
			if frappe.db.exists("File", file_doc_name):
				try:
					frappe.delete_doc("File", file_doc_name, ignore_permissions=True, force=True)
				except Exception:
					frappe.db.delete("File", {"name": file_doc_name})

		for disk_path in reversed(self._created_disk_paths):
			try:
				if os.path.lexists(disk_path):
					os.unlink(disk_path)
			except OSError:
				pass

		for dt, name in reversed(self._created_docs):
			if dt == "Biometric Device":
				frappe.db.delete("Biometric Device Shift", {"parent": name})
			elif dt == "User":
				frappe.db.delete("Has Role", {"parent": name, "parenttype": "User"})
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

	def _track(self, doctype: str, name: str) -> str:
		self._created_docs.append((doctype, name))
		return name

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
		return self._track("Branch", doc.name)

	def _set_branch_config(
		self,
		*,
		enabled: int = 1,
		server_role: str = constants.SERVER_ROLE_BRANCH,
		branch_id: str | None = None,
	) -> None:
		cfg = frappe.get_single("Attendance Sync Config")
		cfg.enabled = enabled
		cfg.server_role = server_role
		cfg.branch = self.branch_name if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.branch_id = (branch_id or self.branch_id) if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.cloud_url = "https://cloud-hq.example.invalid" if server_role == constants.SERVER_ROLE_BRANCH else None
		cfg.api_key = f"usb_test_key_{self._run_tag}" if server_role == constants.SERVER_ROLE_BRANCH else None
		if server_role == constants.SERVER_ROLE_BRANCH:
			cfg.api_secret = f"usb_test_secret_{self._run_tag}"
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

	def _create_device(self, suffix: str = "01", **overrides) -> frappe.model.document.Document:
		data = {
			"doctype": "Biometric Device",
			"device_name": f"K70-USB-{self._run_tag}-{suffix}",
			"device_model": "Other ZKTeco",
			"serial_number": f"K70USBSN-{self._run_tag}-{suffix}",
			"branch": self.branch_name,
			"branch_id": self.branch_id,
			"enabled": 1,
			"ip_address": "192.168.10.205",
			"port": 4370,
			"comm_key": 0,
			"socket_timeout_seconds": 30,
			"poll_interval_minutes": 2,
			"punch_direction_mode": constants.DIRECTION_MODE_AUTO,
		}
		data.update(overrides)
		doc = frappe.get_doc(data).insert(ignore_permissions=True)
		self._track("Biometric Device", doc.name)
		return doc

	def _create_user_with_roles(self, suffix: str, roles: list[str]) -> str:
		email = f"usb_test_{self._run_tag.lower()}_{suffix}@example.invalid"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"USBUser{suffix}",
				"enabled": 1,
				"user_type": "System User",
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		self._track("User", user.name)
		return user.name

	def _create_employee(
		self,
		*,
		pin: str,
		status: str = "Active",
		default_shift: str | None = None,
		suffix: str = "A",
	) -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": f"USBEmp{suffix}_{self._run_tag}",
				"employee_number": f"USBEMP-{self._run_tag}-{suffix}",
				"gender": "Male",
				"date_of_birth": "1994-05-10",
				"date_of_joining": "2024-01-01",
				"company": self.company,
				"branch": self.branch_name,
				"status": status,
				"attendance_device_id": pin,
				"default_shift": default_shift,
			}
		).insert(ignore_permissions=True)
		self._track("Employee", doc.name)
		return doc

	def _create_shift_type(self, suffix: str = "ALT") -> frappe.model.document.Document:
		doc = frappe.get_doc(
			{
				"doctype": "Shift Type",
				"name": f"_JK_USB_SHIFT_{self._run_tag}_{suffix}",
				"start_time": "08:00:00",
				"end_time": "17:00:00",
				"begin_check_in_before_shift_start_time": 120,
				"allow_check_out_after_shift_end_time": 120,
				"enable_auto_attendance": 1,
				"determine_check_in_and_check_out": "Alternating entries as IN and OUT during the same shift",
				"working_hours_calculation_based_on": "First Check-in and Last Check-out",
				"process_attendance_after": "2026-12-01",
			}
		).insert(ignore_permissions=True)
		self._track("Shift Type", doc.name)
		return doc

	def _create_uploaded_file(
		self,
		filename: str,
		content: bytes | str,
		*,
		is_private: int = 1,
		attached_to_doctype: str | None = None,
		attached_to_name: str | None = None,
	) -> frappe.model.document.Document:
		raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
		unique_name = f"usb_{self._run_tag.lower()}_{secrets.token_hex(3)}_{filename}"
		doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": unique_name,
				"is_private": is_private,
				"attached_to_doctype": attached_to_doctype,
				"attached_to_name": attached_to_name,
				"content": raw_bytes,
			}
		).insert(ignore_permissions=True)
		self._created_files.append(doc.name)
		try:
			full_path = doc.get_full_path()
			if full_path:
				self._created_disk_paths.append(full_path)
		except Exception:
			pass
		return doc

	# ------------------------------------------------------------------
	# 1. Valid Tab-Separated Attendance File & Raw-Line Evidence Preservation
	# ------------------------------------------------------------------
	def test_valid_tab_separated_attendance_file_and_raw_line_preservation(self):
		dev = self._create_device("TAB")
		orig_lan_wm = datetime(2026, 12, 22, 12, 0, 0)
		frappe.db.set_value("Biometric Device", dev.name, "last_pulled_punch_time", orig_lan_wm)

		raw_line_1 = "   101\t2026-12-22 08:05:12\t1\t0\t1\t0"
		raw_line_2 = "102\t2026-12-22 17:10:45\t4\t1\t0\t0"
		file_doc = self._create_uploaded_file(
			"1_attlog.dat",
			f"{raw_line_1}\n\n{raw_line_2}\n",
			is_private=1,
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)

		res = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=file_doc.file_url,
			reference_now=datetime(2026, 12, 22, 18, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.outcome_code, "USB_IMPORT_SUCCESS")
		self.assertEqual(res.total_lines, 2)
		self.assertEqual(res.records_new, 2)
		self.assertEqual(res.records_duplicate, 0)
		self.assertEqual(res.records_failed, 0)
		self.assertTrue(bool(res.run_log))

		uid_1 = constants.compute_punch_uid(dev.serial_number, "101", datetime(2026, 12, 22, 8, 5, 12))
		uid_2 = constants.compute_punch_uid(dev.serial_number, "102", datetime(2026, 12, 22, 17, 10, 45))
		log_1 = frappe.get_doc("Biometric Punch Log", uid_1)
		log_2 = frappe.get_doc("Biometric Punch Log", uid_2)

		self.assertEqual(log_1.source_channel, "USB Import")
		self.assertEqual(log_1.status, constants.PUNCH_STATUS_PENDING)
		self.assertEqual(log_1.verify_type_code, 1)
		self.assertEqual(log_1.punch_state_code, 0)
		self.assertEqual(log_2.verify_type_code, 4)
		self.assertEqual(log_2.punch_state_code, 1)

		# Exact original raw line preserved immutably in raw_payload
		payload_1 = json.loads(log_1.raw_payload)
		self.assertEqual(payload_1["raw_line"], raw_line_1)
		self.assertEqual(payload_1["line_number"], 1)
		self.assertEqual(payload_1["file_sha256"], res.file_sha256)
		self.assertEqual(payload_1["device_wall_time"], "2026-12-22T08:05:12+04:30")

		history_1 = json.loads(log_1.processing_history)
		self.assertEqual(len(history_1), 1)
		self.assertEqual(history_1[0]["event"], "STAGED_FROM_USB_IMPORT")

		# LAN pull watermark must NOT be mutated by manual USB import
		db_wm = frappe.db.get_value("Biometric Device", dev.name, "last_pulled_punch_time")
		self.assertEqual(constants.format_punch_time(db_wm), "2026-12-22 12:00:00")
		self.assertEqual(frappe.db.get_value("Attendance Sync Run Log", res.run_log, "run_type"), "USB Import")

	# ------------------------------------------------------------------
	# 2. Valid Whitespace-Delimited Attendance File
	# ------------------------------------------------------------------
	def test_valid_whitespace_delimited_attendance_file(self):
		dev = self._create_device("SPACE")
		line_1 = "201    2026-12-22   08:10:00   1   0   0"
		line_2 = "202 2026-12-22T08:15:30 4 1"
		file_doc = self._create_uploaded_file(
			"export.txt",
			f"{line_1}\n{line_2}\n",
			is_private=1,
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)

		res = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_name=file_doc.name,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.records_new, 2)

		uid_1 = constants.compute_punch_uid(dev.serial_number, "201", datetime(2026, 12, 22, 8, 10, 0))
		uid_2 = constants.compute_punch_uid(dev.serial_number, "202", datetime(2026, 12, 22, 8, 15, 30))
		doc_1 = frappe.get_doc("Biometric Punch Log", uid_1)
		doc_2 = frappe.get_doc("Biometric Punch Log", uid_2)
		self.assertEqual(json.loads(doc_1.raw_payload)["raw_line"], line_1)
		self.assertEqual(json.loads(doc_2.raw_payload)["raw_line"], line_2)
		self.assertEqual(doc_2.verify_type_code, 4)
		self.assertEqual(doc_2.punch_state_code, 1)

	# ------------------------------------------------------------------
	# 3. Configurable Column Mapping & Profiles
	# ------------------------------------------------------------------
	def test_configurable_column_mapping_and_profiles(self):
		dev = self._create_device("MAP")

		# Built-in alternate profile: punch_state at col 2, verify_type at col 3
		file_alt = self._create_uploaded_file(
			"alt_order.dat",
			"301\t2026-12-22 09:00:00\t1\t15\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		res_alt = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=file_alt.file_url,
			profile_name="zk_state_before_verify",
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_alt.status, "Success")
		uid_alt = constants.compute_punch_uid(dev.serial_number, "301", datetime(2026, 12, 22, 9, 0, 0))
		doc_alt = frappe.get_doc("Biometric Punch Log", uid_alt)
		self.assertEqual(doc_alt.punch_state_code, 1)
		self.assertEqual(doc_alt.verify_type_code, 15)

		# Custom JSON mapping: timestamp at col 0, user_id at col 1, punch_state at col 2, verify_type disabled
		file_custom = self._create_uploaded_file(
			"custom_cols.txt",
			"2026-12-22 09:30:00\t302\t4\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		custom_map = json.dumps(
			{
				"name": "ts_first_custom",
				"delimiter_mode": "tab",
				"timestamp_index": 0,
				"user_id_index": 1,
				"punch_state_index": 2,
				"verify_type_index": None,
			}
		)
		res_custom = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=file_custom.file_url,
			column_mapping=custom_map,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_custom.status, "Success")
		uid_custom = constants.compute_punch_uid(dev.serial_number, "302", datetime(2026, 12, 22, 9, 30, 0))
		doc_custom = frappe.get_doc("Biometric Punch Log", uid_custom)
		self.assertEqual(doc_custom.punch_state_code, 4)
		self.assertEqual(doc_custom.verify_type_code, 0)

		# Invalid column mappings must fail cleanly
		with self.assertRaises(frappe.ValidationError):
			usb_import.resolve_column_profile(column_mapping={"user_id_index": 1, "timestamp_index": 1})
		with self.assertRaises(frappe.ValidationError):
			usb_import.resolve_column_profile(column_mapping={"unknown_key": 1})
		with self.assertRaises(frappe.ValidationError):
			usb_import.resolve_column_profile(profile_name="does_not_exist")

	# ------------------------------------------------------------------
	# 4. Malformed / Incomplete Records & Savepoint Isolation
	# ------------------------------------------------------------------
	def test_malformed_and_incomplete_records_isolated_by_savepoints(self):
		dev = self._create_device("MAL")
		mixed_content = "\n".join(
			[
				"401\t2026-12-22 08:00:00\t1\t0",  # Valid
				"ONLY_ONE_COLUMN",  # Incomplete
				"402\t2026-13-45 99:99:99\t1\t0",  # Invalid calendar date
				"403\t12/22/2026 08:00:00\t1\t0",  # Ambiguous non-ISO format
				"404\t2000-01-01 00:00:00\t1\t0",  # Pre-2020 dead battery
				"405\t2099-01-01 08:00:00\t1\t0",  # Far future (> +24h)
				"406\t2026-12-22 08:05:00\tNOT_AN_INT\t0",  # Non-integer verify code
				"407\t2026-12-22 08:06:00\t1\t0\x07",  # Control character
				"\t2026-12-22 08:07:00\t1\t0",  # Empty PIN
				"408\t2026-12-22 08:10:00\t1\t1",  # Valid
			]
		)
		file_mixed = self._create_uploaded_file(
			"mixed.dat",
			mixed_content,
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		res_mixed = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=file_mixed.file_url,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_mixed.status, "Partial")
		self.assertEqual(res_mixed.outcome_code, "USB_IMPORT_PARTIAL")
		self.assertEqual(res_mixed.records_new, 2)
		self.assertEqual(res_mixed.records_failed, 8)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 2)

		# 100% unrecognized CSV content renamed to .txt must NOT silently succeed
		file_csv = self._create_uploaded_file(
			"disguised_csv.txt",
			"101,2026-12-22 08:00:00,1,0\n102,2026-12-22 09:00:00,1,1\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		res_csv = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=file_csv.file_url,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res_csv.status, "Failed")
		self.assertEqual(res_csv.outcome_code, "UNSUPPORTED_OR_MALFORMED_FILE")
		self.assertEqual(res_csv.records_new, 0)

		# Savepoint isolation: unexpected DB error on 1 row must not discard valid sibling rows
		file_sp = self._create_uploaded_file(
			"sp_test.dat",
			"409\t2026-12-22 08:20:00\t1\t0\n410\t2026-12-22 08:25:00\t1\t0\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		orig_stage = usb_import._stage_usb_punch

		def flaky_stage(**kwargs):
			if kwargs["row"].device_user_id == "409":
				raise RuntimeError("Simulated single-row DB failure")
			return orig_stage(**kwargs)

		with patch.object(usb_import, "_stage_usb_punch", side_effect=flaky_stage):
			res_sp = usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=file_sp.file_url,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
				site_timezone="Asia/Kabul",
			)
		self.assertEqual(res_sp.status, "Partial")
		self.assertEqual(res_sp.records_new, 1)
		self.assertEqual(res_sp.records_failed, 1)
		uid_410 = constants.compute_punch_uid(dev.serial_number, "410", datetime(2026, 12, 22, 8, 25, 0))
		self.assertTrue(frappe.db.exists("Biometric Punch Log", uid_410))

	# ------------------------------------------------------------------
	# 5. Unsupported Binary & SSR Excel Formats Rejected
	# ------------------------------------------------------------------
	def test_unsupported_binary_and_excel_formats_rejected(self):
		dev = self._create_device("BIN")

		# Extension rejection (Excel / SSR & non-text extensions)
		for bad_ext_file in ("ssr_report.xls", "ssr_report.xlsx", "logs.csv", "archive.zip", "report.pdf", "noext"):
			with self.assertRaises(frappe.ValidationError, msg=f"Should reject extension {bad_ext_file}"):
				usb_import.validate_usb_extension(bad_ext_file)

		# Disguised binary & structured payloads renamed to .dat / .txt
		bad_payloads = [
			("fake_xls.dat", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00excel_ssr_binary"),
			("fake_xlsx.dat", b"PK\x03\x04\x14\x00\x00\x00xlsx_zip_payload"),
			("null_bytes.dat", b"101\t2026-12-22 08:00:00\x00\t1\t0"),
			("invalid_utf8.txt", b"\xff\xfe\x80\x81invalid_binary_bytes"),
			("xml_payload.txt", b"<?xml version='1.0'?><attlog/>"),
			("json_payload.txt", b'{"punches": []}'),
		]
		for fname, content in bad_payloads:
			fdoc = self._create_uploaded_file(
				fname,
				content,
				attached_to_doctype="Biometric Device",
				attached_to_name=dev.name,
			)
			with self.assertRaises(frappe.ValidationError, msg=f"Should reject payload {fname}"):
				usb_import.import_usb_attendance_from_file(
					dev.name,
					file_url=fdoc.file_url,
					reference_now=datetime(2026, 12, 22, 10, 0, 0),
				)

	# ------------------------------------------------------------------
	# 6. Path Traversal, Symlink Escape & Unauthorized Frappe File Access
	# ------------------------------------------------------------------
	def test_path_traversal_symlink_escape_and_unauthorized_file_access(self):
		dev = self._create_device("PATH")

		# Direct path traversal / remote URL rejections
		for bad_url in (
			"/private/files/../../etc/passwd",
			"/files/../site_config.json",
			"/etc/passwd",
			"https://attacker.example/attlog.dat",
			"file:///etc/passwd",
			"/private/files/ok.dat\x00.txt",
			"/private/files\\..\\site_config.json",
		):
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError), msg=f"Should reject {bad_url!r}"):
				usb_import.resolve_safe_site_file_path(bad_url)

		# Symlink escape placed inside private/files pointing outside site files root
		private_files_dir = frappe.get_site_path("private", "files")
		os.makedirs(private_files_dir, exist_ok=True)
		symlink_name = f"usb_escape_{self._run_tag.lower()}.dat"
		symlink_path = os.path.join(private_files_dir, symlink_name)
		target_outside = "/etc/hostname"
		os.symlink(target_outside, symlink_path)
		self._created_disk_paths.append(symlink_path)

		with self.assertRaises(frappe.PermissionError):
			usb_import.resolve_safe_site_file_path(f"/private/files/{symlink_name}", is_private=1)

		# Unauthorized File read: private File owned by Administrator and attached to Attendance Sync Config
		# (which HR Manager cannot read) must be blocked for HR Manager!
		hr_user = self._create_user_with_roles("hrfile", ["HR Manager"])
		restricted_file = self._create_uploaded_file(
			"admin_only.dat",
			"501\t2026-12-22 08:00:00\t1\t0\n",
			is_private=1,
			attached_to_doctype="Attendance Sync Config",
			attached_to_name="Attendance Sync Config",
		)
		frappe.set_user(hr_user)
		with self.assertRaises(frappe.PermissionError):
			usb_import.import_usb_attendance_file(dev.name, file_url=restricted_file.file_url)

	# ------------------------------------------------------------------
	# 7. File Size & Maximum Row Count Limits
	# ------------------------------------------------------------------
	def test_file_size_and_max_row_count_limits(self):
		dev = self._create_device("LIMIT")

		# Real 0-byte file on disk rejected
		private_files_dir = frappe.get_site_path("private", "files")
		os.makedirs(private_files_dir, exist_ok=True)
		zero_fname = f"usb_{self._run_tag.lower()}_zero.dat"
		zero_path = os.path.join(private_files_dir, zero_fname)
		with open(zero_path, "wb"):
			pass
		self._created_disk_paths.append(zero_path)
		empty_file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": zero_fname,
				"file_url": f"/private/files/{zero_fname}",
				"is_private": 1,
				"attached_to_doctype": "Biometric Device",
				"attached_to_name": dev.name,
			}
		).insert(ignore_permissions=True)
		self._created_files.append(empty_file.name)
		with self.assertRaises(frappe.ValidationError):
			usb_import.import_usb_attendance_from_file(dev.name, file_url=empty_file.file_url)

		# Whitespace-only file rejected
		ws_file = self._create_uploaded_file(
			"blank.dat",
			"   \n\t\n  ",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		with self.assertRaises(frappe.ValidationError):
			usb_import.import_usb_attendance_from_file(dev.name, file_url=ws_file.file_url)

		# Oversized file rejected before staging
		content_6_rows = "\n".join(
			f"{600 + i}\t2026-12-22 08:0{i}:00\t1\t0"
			for i in range(6)
		)
		sized_file = self._create_uploaded_file(
			"sized.dat",
			content_6_rows,
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		with self.assertRaises(frappe.ValidationError):
			usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=sized_file.file_url,
				max_bytes=40,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
			)

		# Exceeding maximum row count rejected cleanly before staging
		self.assertEqual(usb_import.MAX_USB_IMPORT_ROWS, 100_000)
		with self.assertRaises(frappe.ValidationError):
			usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=sized_file.file_url,
				max_rows=5,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
			)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 0)

		# Standard 6-column space-padded ZKTeco 1_attlog.dat (PIN \t Timestamp \t MachineID \t State \t Verify \t WorkCode)
		raw_6col = (
			"       00101\t2026-12-22 08:30:00\t1\t0\t1\t0\n"
			"       00101\t2026-12-22 17:15:00\t1\t1\t4\t99\n"
		)
		rows_6col, total_6, mal_6, _w6 = usb_import.parse_usb_attendance_text(
			raw_6col,
			device_serial_number=dev.serial_number,
			profile=usb_import.resolve_column_profile(profile_name="zk_standard_6col_attlog"),
			site_timezone="Asia/Kabul",
			reference_now=datetime(2026, 12, 22, 18, 0, 0),
		)
		self.assertEqual((total_6, mal_6, len(rows_6col)), (2, 0, 2))
		self.assertEqual(rows_6col[0].device_user_id, "00101")
		self.assertEqual((rows_6col[0].punch_state_code, rows_6col[0].verify_type_code), (0, 1))
		self.assertEqual((rows_6col[1].punch_state_code, rows_6col[1].verify_type_code), (1, 4))

		rows_6col_alt, _t2, _m2, _w2 = usb_import.parse_usb_attendance_text(
			raw_6col,
			device_serial_number=dev.serial_number,
			profile=usb_import.resolve_column_profile(profile_name="zk_6col_verify_before_state"),
			site_timezone="Asia/Kabul",
			reference_now=datetime(2026, 12, 22, 18, 0, 0),
		)
		self.assertEqual((rows_6col_alt[1].verify_type_code, rows_6col_alt[1].punch_state_code), (1, 4))

	# ------------------------------------------------------------------
	# 8. Duplicate Imports, Batched Dedup & Cross-Channel Idempotency
	# ------------------------------------------------------------------
	def test_duplicate_imports_idempotency_and_cross_channel_dedup(self):
		dev = self._create_device("DUP")

		# Pre-stage 1 record via LAN Pull channel to prove cross-channel deduplication
		existing_ts = datetime(2026, 12, 22, 8, 0, 0)
		existing_uid = constants.compute_punch_uid(dev.serial_number, "700", existing_ts)
		frappe.get_doc(
			{
				"doctype": "Biometric Punch Log",
				"punch_uid": existing_uid,
				"device": dev.name,
				"device_serial_number": dev.serial_number,
				"branch": dev.branch,
				"branch_id": dev.branch_id,
				"device_user_id": "700",
				"punch_time": existing_ts,
				"punch_state_code": 0,
				"verify_type_code": 1,
				"source_channel": "LAN Pull",
				"status": constants.PUNCH_STATUS_PENDING,
				"raw_payload": '{"source":"LAN Pull"}',
				"processing_history": "[]",
			}
		).insert(ignore_permissions=True)

		# 10 rows: 1 already in DB (PIN 700), 1 in-file duplicate (PIN 701 repeated), 8 new -> 8 new total
		lines = [
			"700\t2026-12-22 08:00:00\t1\t0",  # Existing LAN Pull record
			"701\t2026-12-22 08:01:00\t1\t0",
			"701\t2026-12-22 08:01:00\t1\t0",  # In-file duplicate
		] + [f"{702 + i}\t2026-12-22 08:0{i + 2}:00\t1\t0" for i in range(7)]

		fdoc = self._create_uploaded_file(
			"dedup.dat",
			"\n".join(lines),
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)

		with patch.object(usb_import, "DEDUP_CHUNK_SIZE", 3):
			res1 = usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=fdoc.file_url,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
				site_timezone="Asia/Kabul",
			)
			self.assertEqual(res1.status, "Success")
			self.assertEqual(res1.records_new, 8)
			self.assertEqual(res1.records_duplicate, 2)
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 9)

			# Exact re-import is 100% idempotent
			res2 = usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=fdoc.file_url,
				reference_now=datetime(2026, 12, 22, 10, 5, 0),
				site_timezone="Asia/Kabul",
			)
			self.assertEqual(res2.status, "Success")
			self.assertEqual(res2.records_new, 0)
			self.assertEqual(res2.records_duplicate, 10)
			self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 9)

	# ------------------------------------------------------------------
	# 9. Concurrent Import Safety (Redis Lock & DB 1062 Savepoint Race)
	# ------------------------------------------------------------------
	def test_concurrent_import_redis_lock_and_db_duplicate_race(self):
		dev = self._create_device("CONC")
		fdoc = self._create_uploaded_file(
			"conc.dat",
			"801\t2026-12-22 08:30:00\t1\t0\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)

		with locks.site_redis_lock(f"usb_import::{dev.name}", timeout=30, blocking=False) as held:
			self.assertTrue(held)
			res_contended = usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=fdoc.file_url,
				reference_now=datetime(2026, 12, 22, 10, 0, 0),
				site_timezone="Asia/Kabul",
			)
		self.assertEqual(res_contended.status, "Skipped")
		self.assertEqual(res_contended.outcome_code, "LOCK_CONTENDED")
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 0)

		# First import succeeds
		res1 = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=fdoc.file_url,
			reference_now=datetime(2026, 12, 22, 10, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res1.records_new, 1)

		# Force batched dedup to miss so _stage_usb_punch hits real MariaDB 1062 race path
		with patch.object(usb_import, "_find_existing_punch_uids", return_value=set()):
			res_race = usb_import.import_usb_attendance_from_file(
				dev.name,
				file_url=fdoc.file_url,
				reference_now=datetime(2026, 12, 22, 10, 1, 0),
				site_timezone="Asia/Kabul",
			)
		self.assertEqual(res_race.status, "Success")
		self.assertEqual(res_race.records_new, 0)
		self.assertEqual(res_race.records_duplicate, 1)
		self.assertEqual(frappe.db.count("Biometric Punch Log", {"device": dev.name}), 1)

	# ------------------------------------------------------------------
	# 10. Local Branch Isolation & Role / Branch Alignment Guards
	# ------------------------------------------------------------------
	def test_local_branch_isolation_never_creates_employee_checkin(self):
		shift = self._create_shift_type("USBLB")
		emp = self._create_employee(pin=f"85{self._run_tag[:4]}", status="Active", default_shift=shift.name)
		dev = self._create_device("LBISO")

		before_checkins = frappe.db.count("Employee Checkin", {"employee": emp.name})
		before_attendance = frappe.db.count("Attendance", {"employee": emp.name})

		fdoc = self._create_uploaded_file(
			"lb_iso.dat",
			f"{emp.attendance_device_id}\t2026-12-22 08:00:00\t1\t0\n{emp.attendance_device_id}\t2026-12-22 17:00:00\t1\t1\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		res = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=fdoc.file_url,
			reference_now=datetime(2026, 12, 22, 18, 0, 0),
			site_timezone="Asia/Kabul",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.records_new, 2)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": emp.name}), before_checkins)
		self.assertEqual(frappe.db.count("Attendance", {"employee": emp.name}), before_attendance)

		# Cross-branch device rejected
		other_dev = self._create_device("OTHERBR", branch_id=self.other_branch_id)
		with self.assertRaises(frappe.PermissionError):
			usb_import.import_usb_attendance_from_file(other_dev.name, file_url=fdoc.file_url)

		# Cloud (HQ) server role rejected
		self._set_branch_config(enabled=1, server_role=constants.SERVER_ROLE_CLOUD)
		with self.assertRaises(frappe.PermissionError):
			usb_import.import_usb_attendance_from_file(dev.name, file_url=fdoc.file_url)

	# ------------------------------------------------------------------
	# 11. Role-Based Authorization on Whitelisted Endpoint
	# ------------------------------------------------------------------
	def test_role_based_authorization_on_whitelisted_endpoint(self):
		dev = self._create_device("RBAC")
		fdoc = self._create_uploaded_file(
			"rbac.dat",
			"901\t2026-12-22 08:00:00\t1\t0\n",
			is_private=1,
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)

		branch_user = self._create_user_with_roles("br", ["Branch Manager"])
		basic_user = self._create_user_with_roles("basic", ["Employee"])
		hr_user = self._create_user_with_roles("hr", ["HR Manager"])
		sys_user = self._create_user_with_roles("sys", ["System Manager"])

		# Guest, Branch Manager, and basic Employee MUST be rejected
		for bad_user in ("Guest", branch_user, basic_user):
			frappe.set_user(bad_user)
			with self.assertRaises(frappe.PermissionError, msg=f"{bad_user} must be rejected"):
				usb_import.import_usb_attendance_file(dev.name, file_url=fdoc.file_url)

		# HR Manager succeeds on file attached to Biometric Device (readable at permlevel 0)
		frappe.set_user(hr_user)
		res_hr = usb_import.import_usb_attendance_file(dev.name, file_url=fdoc.file_url)
		self.assertEqual(res_hr["status"], "Success")
		self.assertEqual(res_hr["records_new"], 1)

		# System Manager succeeds cleanly (idempotent re-import)
		frappe.set_user(sys_user)
		res_sys = usb_import.import_usb_attendance_file(dev.name, file_url=fdoc.file_url)
		self.assertEqual(res_sys["status"], "Success")
		self.assertEqual(res_sys["records_new"], 0)
		self.assertEqual(res_sys["records_duplicate"], 1)

	# ------------------------------------------------------------------
	# 12. Timezone-Safe Asia/Kabul Conversion on USB Import
	# ------------------------------------------------------------------
	def test_timezone_asia_kabul_conversion_on_usb_import(self):
		dev = self._create_device("TZ")
		fdoc = self._create_uploaded_file(
			"tz_test.dat",
			"950\t2026-12-22 08:30:00\t1\t0\n",
			attached_to_doctype="Biometric Device",
			attached_to_name=dev.name,
		)
		res = usb_import.import_usb_attendance_from_file(
			dev.name,
			file_url=fdoc.file_url,
			reference_now=datetime(2026, 12, 22, 6, 0, 0),  # 06:00 UTC == 10:30 Kabul
			site_timezone="UTC",
		)
		self.assertEqual(res.status, "Success")
		self.assertEqual(res.records_new, 1)

		# 08:30:00 Asia/Kabul (UTC+04:30) == 04:00:00 UTC
		expected_uid = constants.compute_punch_uid(dev.serial_number, "950", datetime(2026, 12, 22, 4, 0, 0))
		doc = frappe.get_doc("Biometric Punch Log", expected_uid)
		self.assertEqual(constants.format_punch_time(doc.punch_time), "2026-12-22 04:00:00")
		payload = json.loads(doc.raw_payload)
		self.assertEqual(payload["device_wall_time"], "2026-12-22T08:30:00+04:30")
		self.assertEqual(payload["site_timezone"], "UTC")
