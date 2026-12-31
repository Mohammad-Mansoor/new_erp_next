# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import tarfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.boot import get_allowed_pages
from frappe.tests.utils import FrappeTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from jahan_kodak.api import backup_vault as api
from jahan_kodak.backup_vault import auth, packager


class TestCompleteBackupVault(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self._orig_user = frappe.session.user
		self._created_files: list[str] = []
		self._created_users: list[str] = []
		self._orig_settings = self._snapshot_settings()
		self._reset_vault_state()

	def tearDown(self):
		frappe.set_user("Administrator")
		auth.revoke_current_vault_session()
		packager._release_backup_lock()
		frappe.cache.delete_value(packager.ACTIVE_JOB_CACHE_KEY)

		for path in self._created_files:
			if os.path.isfile(path):
				try:
					os.remove(path)
				except OSError:
					pass
			meta = f"{path}.meta.json"
			if os.path.isfile(meta):
				try:
					os.remove(meta)
				except OSError:
					pass

		# Restore original vault settings
		settings = auth.get_vault_settings()
		for field, val in self._orig_settings.items():
			setattr(settings, field, val)
		settings.save(ignore_permissions=True)

		# Clear lockout/fail cache for test actors
		for u in ["Administrator", "Guest", *self._created_users]:
			auth.clear_failed_attempts(u, "127.0.0.1")
			auth.clear_failed_attempts(u, "unknown")

		frappe.set_user(self._orig_user)
		super().tearDown()

	def _snapshot_settings(self) -> dict:
		settings = auth.get_vault_settings()
		return {
			"password_hash": settings.password_hash,
			"password_version": settings.password_version,
			"password_updated_on": settings.password_updated_on,
			"password_updated_by": settings.password_updated_by,
			"session_timeout_minutes": settings.session_timeout_minutes,
			"max_failed_attempts": settings.max_failed_attempts,
			"lockout_minutes": settings.lockout_minutes,
			"retention_count": settings.retention_count,
			"min_free_space_mb": settings.min_free_space_mb,
			"default_include_site_config": settings.default_include_site_config,
		}

	def _reset_vault_state(self):
		frappe.set_user("Administrator")
		settings = auth.get_vault_settings()
		settings.password_hash = ""
		settings.password_version = 1
		settings.session_timeout_minutes = 30
		settings.max_failed_attempts = 5
		settings.lockout_minutes = 15
		settings.retention_count = 3
		settings.min_free_space_mb = 128
		settings.default_include_site_config = 1
		settings.save(ignore_permissions=True)
		auth.revoke_current_vault_session()
		auth.clear_failed_attempts("Administrator", "127.0.0.1")
		auth.clear_failed_attempts("Administrator", "unknown")
		packager._release_backup_lock()
		frappe.cache.delete_value(packager.ACTIVE_JOB_CACHE_KEY)

	def _ensure_user(self, email: str, user_type: str = "System User", roles: list[str] | None = None) -> str:
		frappe.set_user("Administrator")
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": "VaultTest",
					"enabled": 1,
					"user_type": user_type,
					"send_welcome_email": 0,
					"roles": [{"role": r} for r in (roles or [])],
				}
			)
			user.insert(ignore_permissions=True)
		else:
			frappe.db.set_value("User", email, "user_type", user_type)
		self._created_users.append(email)
		return email

	def _make_request(self, headers: dict | None = None, cookies: dict | None = None) -> Request:
		builder = EnvironBuilder(path="/api/method/jahan_kodak.api.backup_vault.download_backup", headers=headers or {})
		if cookies:
			cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
			builder.headers["Cookie"] = cookie_header
		return Request(builder.get_environ())

	# ------------------------------------------------------------------
	# 1. Access control & Awesome Search discoverability
	# ------------------------------------------------------------------
	def test_guest_and_website_user_strictly_blocked(self):
		# Guest cannot access any vault endpoint
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.get_vault_state()
		with self.assertRaises(frappe.PermissionError):
			api.unlock_vault("SomeStrongPass#1234")
		with self.assertRaises(frappe.PermissionError):
			api.get_dashboard_data()
		with self.assertRaises(frappe.PermissionError):
			api.start_backup(1)
		with self.assertRaises(frappe.PermissionError):
			api.download_backup("20261231_120000-test-complete-backup.tar")

		# Website User (non-Desk) is also blocked
		web_user = self._ensure_user("jk_vault_website@example.com", user_type="Website User")
		frappe.set_user(web_user)
		with self.assertRaises(frappe.PermissionError):
			api.get_vault_state()
		with self.assertRaises(frappe.PermissionError):
			api.unlock_vault("SomeStrongPass#1234")

	def test_desk_page_in_awesome_search_and_not_in_public_or_workspace(self):
		# Confirm page exists and is allowed for a regular non-System Manager Desk user
		desk_user = self._ensure_user("jk_vault_desk@example.com", user_type="System User", roles=["Sales User"])
		frappe.set_user(desk_user)
		allowed_pages = get_allowed_pages(cache=False)
		self.assertIn("complete-backup-vault", allowed_pages)
		self.assertEqual(allowed_pages["complete-backup-vault"]["title"], "Complete Backup Vault")

		# Confirm no public www/ backup-portal route exists in jahan_kodak
		app_dir = frappe.get_app_path("jahan_kodak")
		www_dir = os.path.join(app_dir, "www")
		if os.path.isdir(www_dir):
			for fname in os.listdir(www_dir):
				self.assertNotIn("backup", fname.lower())

		# Confirm page is not linked in any Workspace shortcut or link
		ws_links = frappe.get_all(
			"Workspace Link",
			filters={"link_to": "complete-backup-vault"},
			pluck="name",
			ignore_permissions=True,
		)
		ws_shortcuts = frappe.get_all(
			"Workspace Shortcut",
			filters={"link_to": "complete-backup-vault"},
			pluck="name",
			ignore_permissions=True,
		)
		self.assertEqual(ws_links, [])
		self.assertEqual(ws_shortcuts, [])

	# ------------------------------------------------------------------
	# 2. Initialization, static password auth, lockout, & password change
	# ------------------------------------------------------------------
	def test_initial_setup_rbac_and_non_admin_static_password_access(self):
		desk_user = self._ensure_user("jk_vault_operator@example.com", user_type="System User", roles=["Sales User"])

		# Non-System Manager cannot initialize an uninitialized vault
		frappe.set_user(desk_user)
		state = api.get_vault_state()
		self.assertFalse(state["initialized"])
		self.assertFalse(state["can_initialize"])
		with self.assertRaises(frappe.PermissionError):
			api.initialize_password("InitialVault#2026!", "InitialVault#2026!")

		# Administrator initializes vault password
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.ValidationError):
			api.initialize_password("short", "short")
		with self.assertRaises(frappe.ValidationError):
			api.initialize_password("InitialVault#2026!", "MismatchVault#2026!")

		init_res = api.initialize_password("InitialVault#2026!", "InitialVault#2026!")
		self.assertTrue(init_res["unlocked"])

		# Password must be stored as a passlib hash, never plaintext
		settings = auth.get_vault_settings()
		self.assertNotEqual(settings.password_hash, "InitialVault#2026!")
		self.assertNotIn("InitialVault#2026!", settings.password_hash)
		self.assertTrue(auth.verify_password_hash("InitialVault#2026!", settings.password_hash))

		# Cannot re-initialize once configured
		with self.assertRaises(frappe.ValidationError):
			api.initialize_password("AnotherVault#2026!", "AnotherVault#2026!")

		# Capture Admin's vault token and verify another Desk user cannot reuse it
		admin_token = getattr(frappe.local, "_jk_backup_vault_token", None)
		self.assertTrue(admin_token)

		frappe.set_user(desk_user)
		frappe.local._jk_backup_vault_token = admin_token
		with self.assertRaises(frappe.PermissionError):
			api.get_dashboard_data()

		# Non-System Manager Desk user unlocks cleanly with ONLY the static password
		frappe.local._jk_backup_vault_token = None
		unlock_res = api.unlock_vault("InitialVault#2026!")
		self.assertTrue(unlock_res["unlocked"])

		dash = api.get_dashboard_data()
		self.assertEqual(dash["site"], frappe.local.site)
		self.assertEqual(dash["desk_user"], desk_user)

		# Locking immediately revokes access
		api.lock_vault()
		with self.assertRaises(frappe.PermissionError):
			api.get_dashboard_data()

	def test_bruteforce_lockout_and_audit_log_sanitization(self):
		frappe.set_user("Administrator")
		settings = auth.get_vault_settings()
		settings.max_failed_attempts = 3
		settings.lockout_minutes = 15
		settings.save(ignore_permissions=True)

		api.initialize_password("VaultSecret#2026!", "VaultSecret#2026!")
		api.lock_vault()

		with patch.object(auth, "get_client_ip", return_value="10.20.30.40"):
			for _ in range(3):
				with self.assertRaises(frappe.ValidationError):
					api.unlock_vault("WrongPassword#0000")

			# Even the correct password must be rejected while locked out
			with self.assertRaises(frappe.ValidationError) as ctx:
				api.unlock_vault("VaultSecret#2026!")
			self.assertIn("locked", str(ctx.exception).lower())

			state = api.get_vault_state()
			self.assertGreater(state["lockout_remaining_seconds"], 0)

		# Verify no raw password ever appears in Backup Vault Log
		logs = auth.get_recent_audit_logs(limit=20)
		actions = [l["action"] for l in logs]
		self.assertIn("Lockout Triggered", actions)
		for log in logs:
			self.assertNotIn("WrongPassword#0000", log["details"])
			self.assertNotIn("VaultSecret#2026!", log["details"])

		auth.clear_failed_attempts("Administrator", "10.20.30.40")

	def test_password_change_revokes_other_active_sessions_and_cli_reset(self):
		user_b = self._ensure_user("jk_vault_user_b@example.com", user_type="System User", roles=["Sales User"])

		frappe.set_user("Administrator")
		api.initialize_password("FirstPassword#2026", "FirstPassword#2026")
		admin_token = frappe.local._jk_backup_vault_token

		# User B unlocks with FirstPassword#2026
		frappe.set_user(user_b)
		frappe.local._jk_backup_vault_token = None
		api.unlock_vault("FirstPassword#2026")
		user_b_token = frappe.local._jk_backup_vault_token
		self.assertTrue(user_b_token)

		# User B changes the static password from the UI
		with self.assertRaises(frappe.ValidationError):
			api.change_password("WrongCurrent#2026", "SecondPassword#2026", "SecondPassword#2026")
		with self.assertRaises(frappe.ValidationError):
			api.change_password("FirstPassword#2026", "FirstPassword#2026", "FirstPassword#2026")

		chg = api.change_password("FirstPassword#2026", "SecondPassword#2026", "SecondPassword#2026")
		self.assertTrue(chg["updated"])

		# User B stays unlocked seamlessly
		self.assertEqual(api.get_dashboard_data()["desk_user"], user_b)

		# Admin's previous session token is immediately invalidated by password_version bump
		frappe.set_user("Administrator")
		frappe.local._jk_backup_vault_token = admin_token
		with self.assertRaises(frappe.PermissionError):
			api.get_dashboard_data()

		# Old password no longer works; new password works
		frappe.local._jk_backup_vault_token = None
		with self.assertRaises(frappe.ValidationError):
			api.unlock_vault("FirstPassword#2026")
		self.assertTrue(api.unlock_vault("SecondPassword#2026")["unlocked"])

		# CLI emergency reset revokes current sessions and activates the CLI password
		old_admin_token = frappe.local._jk_backup_vault_token
		cli_res = api.set_vault_password_cli("CliResetPass#2026!")
		self.assertEqual(cli_res["status"], "ok")

		frappe.local._jk_backup_vault_token = old_admin_token
		with self.assertRaises(frappe.PermissionError):
			api.get_dashboard_data()

		frappe.local._jk_backup_vault_token = None
		self.assertTrue(api.unlock_vault("CliResetPass#2026!")["unlocked"])

	# ------------------------------------------------------------------
	# 3. End-to-end real backup bundle, streaming download, security, retention
	# ------------------------------------------------------------------
	def test_end_to_end_complete_backup_bundle_download_and_delete(self):
		frappe.set_user("Administrator")
		api.initialize_password("BundleTestPass#2026", "BundleTestPass#2026")

		# Snapshot pre-existing files in standard private/backups so we confirm we never touch them
		std_backups_dir = frappe.get_site_path("private", "backups")
		std_before = set(os.listdir(std_backups_dir)) if os.path.isdir(std_backups_dir) else set()

		# Run a real complete backup synchronously (database + public/private files + site_config)
		job_state = packager.start_complete_backup_job(
			desk_user="Administrator",
			include_site_config=True,
			ip_address="127.0.0.1",
			run_sync=True,
		)
		self.assertEqual(job_state["status"], "completed")
		self.assertEqual(job_state["percent"], 100)
		bundle_filename = job_state["filename"]
		self.assertTrue(packager.BUNDLE_FILENAME_RE.match(bundle_filename))

		bundle_path = os.path.join(packager.get_vault_backups_dir(), bundle_filename)
		self._created_files.append(bundle_path)
		self.assertTrue(os.path.isfile(bundle_path))

		# Verify staging folder was cleaned up completely
		staging_dir = os.path.join(packager.get_vault_staging_root(), job_state["run_id"])
		self.assertFalse(os.path.exists(staging_dir))

		# Verify standard private/backups was untouched
		std_after = set(os.listdir(std_backups_dir)) if os.path.isdir(std_backups_dir) else set()
		self.assertEqual(std_before, std_after)

		# Inspect real .tar bundle contents and verify every component & SHA-256 checksum
		with tarfile.open(bundle_path, "r") as tar:
			names = tar.getnames()
			self.assertIn("manifest.json", names)
			self.assertIn("RESTORE_README.txt", names)

			manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
			self.assertTrue(manifest["includes_site_config"])
			comp_types = {c["type"]: c for c in manifest["components"]}
			self.assertEqual(set(comp_types.keys()), {"database", "public_files", "private_files", "site_config"})

			# Verify every component SHA-256 matches actual bytes inside the .tar
			for comp in manifest["components"]:
				member_bytes = tar.extractfile(comp["filename"]).read()
				self.assertEqual(hashlib.sha256(member_bytes).hexdigest(), comp["sha256"])

			# Verify database.sql.gz is a valid gzip SQL dump with Frappe metadata
			db_bytes = tar.extractfile(comp_types["database"]["filename"]).read()
			decompressed_head = gzip.decompress(db_bytes)[:400].decode("utf-8", errors="ignore")
			self.assertIn("frappe", decompressed_head.lower())

			# Verify RESTORE_README.txt includes bench restore command
			readme_text = tar.extractfile("RESTORE_README.txt").read().decode("utf-8")
			self.assertIn("bench --site <target_site> restore", readme_text)
			self.assertIn(comp_types["database"]["filename"], readme_text)

		# Verify download_backup returns direct streaming Response in dev mode
		dev_req = self._make_request()
		with patch.object(frappe.local, "request", dev_req, create=True):
			resp = api.download_backup(bundle_filename)
			self.assertEqual(resp.status_code, 200)
			self.assertIn(f'attachment; filename="{bundle_filename}"', resp.headers.get("Content-Disposition", ""))
			self.assertEqual(resp.headers.get("Cache-Control"), "no-store, private")
			resp.close()

		# Verify download_backup returns X-Accel-Redirect in Nginx production mode
		nginx_req = self._make_request(headers={"X-Use-X-Accel-Redirect": "1"})
		with patch.object(frappe.local, "request", nginx_req, create=True):
			resp = api.download_backup(bundle_filename)
			self.assertEqual(
				resp.headers.get("X-Accel-Redirect"),
				f"/protected/private/vault_backups/{bundle_filename}",
			)
			self.assertIn(f'attachment; filename="{bundle_filename}"', resp.headers.get("Content-Disposition", ""))

		# Verify path traversal & invalid filenames are strictly rejected
		for bad_name in [
			"../site_config.json",
			"../../common_site_config.json",
			f"{bundle_filename}.meta.json",
			"arbitrary.tar",
			"",
		]:
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				api.download_backup(bad_name)
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				api.delete_backup(bad_name)

		# Verify delete_backup removes both bundle and .meta.json
		del_res = api.delete_backup(bundle_filename)
		self.assertEqual(del_res["deleted"], bundle_filename)
		self.assertFalse(os.path.exists(bundle_path))
		self.assertFalse(os.path.exists(f"{bundle_path}.meta.json"))

	def test_backup_without_site_config_and_retention_and_concurrency_lock(self):
		frappe.set_user("Administrator")
		api.initialize_password("RetentionPass#2026", "RetentionPass#2026")

		# Run backup with include_site_config=False
		job_state = packager.start_complete_backup_job(
			desk_user="Administrator",
			include_site_config=False,
			ip_address="127.0.0.1",
			run_sync=True,
		)
		bundle_path = os.path.join(packager.get_vault_backups_dir(), job_state["filename"])
		self._created_files.append(bundle_path)

		with tarfile.open(bundle_path, "r") as tar:
			manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
			self.assertFalse(manifest["includes_site_config"])
			comp_types = {c["type"] for c in manifest["components"]}
			self.assertEqual(comp_types, {"database", "public_files", "private_files"})

		# Test retention enforcement (keep latest 2 out of 3 bundles)
		vault_dir = packager.get_vault_backups_dir()
		fake_names = [
			"20260101_010000-test_site-complete-backup.tar",
			"20260102_010000-test_site-complete-backup.tar",
			"20260103_010000-test_site-complete-backup.tar",
		]
		base_ts = time.time() - 3600
		for idx, fname in enumerate(fake_names):
			p = os.path.join(vault_dir, fname)
			with open(p, "wb") as f:
				f.write(b"stub")
			os.utime(p, (base_ts + idx * 60, base_ts + idx * 60))
			with open(f"{p}.meta.json", "w") as mf:
				json.dump({"bundle_filename": fname}, mf)
			self._created_files.append(p)

		removed = packager.enforce_retention(2)
		self.assertGreaterEqual(len(removed), 2)
		self.assertFalse(os.path.exists(os.path.join(vault_dir, fake_names[0])))
		self.assertFalse(os.path.exists(os.path.join(vault_dir, f"{fake_names[0]}.meta.json")))

		# Test concurrent backup lock blocks second simultaneous start
		self.assertTrue(packager._acquire_backup_lock("fake_concurrent_run"))
		try:
			with self.assertRaises(frappe.ValidationError):
				packager.start_complete_backup_job("Administrator", include_site_config=True)
		finally:
			packager._release_backup_lock("fake_concurrent_run")

	def test_cookie_auth_path_and_desk_page_asset_loading(self):
		frappe.set_user("Administrator")
		api.initialize_password("CookieFlowPass#2026", "CookieFlowPass#2026")
		token = frappe.local._jk_backup_vault_token
		self.assertTrue(token)

		# Clear in-memory shortcut and authenticate purely via Request.cookies
		frappe.local._jk_backup_vault_token = None
		req_with_cookie = self._make_request(cookies={auth.VAULT_COOKIE_NAME: token})
		with patch.object(frappe.local, "request", req_with_cookie, create=True):
			state = api.get_vault_state()
			self.assertTrue(state["unlocked"])
			dash = api.get_dashboard_data()
			self.assertEqual(dash["site"], frappe.local.site)

		# Tampered cookie must be rejected
		req_bad_cookie = self._make_request(cookies={auth.VAULT_COOKIE_NAME: "tampered_token_value"})
		with patch.object(frappe.local, "request", req_bad_cookie, create=True):
			self.assertFalse(api.get_vault_state()["unlocked"])
			with self.assertRaises(frappe.PermissionError):
				api.get_dashboard_data()

		# Verify Desk Page loads JS & CSS assets cleanly via Frappe's Page loader
		page_doc = frappe.get_doc("Page", "complete-backup-vault")
		self.assertTrue(page_doc.is_permitted())
		page_doc.load_assets()
		self.assertIn("CompleteBackupVaultController", page_doc.script)
		self.assertIn(".jk-bv-shell", page_doc.style)

