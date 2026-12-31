# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile
import time
from typing import Any

import frappe
from frappe import _
from frappe.core.doctype.file.utils import check_path_safety
from frappe.database import get_command
from frappe.utils import cint, now_datetime
from frappe.utils.background_jobs import get_job
from frappe.utils.backups import BackupGenerator
from frappe.utils.data import convert_utc_to_system_timezone

from jahan_kodak.backup_vault.auth import get_effective_config, get_vault_settings, write_audit_log

VAULT_BACKUPS_SUBDIR = "vault_backups"
VAULT_STAGING_SUBDIR = ".vault_staging"

ACTIVE_JOB_CACHE_KEY = "jk_backup_vault:active_job"
BACKUP_LOCK_CACHE_KEY = "jk_backup_vault:backup_lock"
BACKUP_LOCK_TTL_SECONDS = 3600
ACTIVE_JOB_TTL_SECONDS = 86400

BUNDLE_FILENAME_RE = re.compile(r"^\d{8}_\d{6}-[A-Za-z0-9_]+-complete-backup\.tar$")


def get_vault_backups_dir() -> str:
	path = os.path.join(frappe.get_site_path("private"), VAULT_BACKUPS_SUBDIR)
	os.makedirs(path, exist_ok=True)
	return path


def get_vault_staging_root() -> str:
	path = os.path.join(frappe.get_site_path("private"), VAULT_STAGING_SUBDIR)
	os.makedirs(path, exist_ok=True)
	return path


def format_bytes(size_bytes: int | float | None) -> str:
	size = float(max(0, size_bytes or 0))
	for unit in ("B", "KB", "MB", "GB", "TB"):
		if size < 1024.0 or unit == "TB":
			if unit == "B":
				return f"{int(size)} B"
			return f"{size:.1f} {unit}"
		size /= 1024.0
	return f"{size:.1f} TB"


def _dir_size_bytes(path: str) -> int:
	if not path or not os.path.isdir(path):
		return 0
	total = 0
	stack = [path]
	while stack:
		current = stack.pop()
		try:
			with os.scandir(current) as entries:
				for entry in entries:
					try:
						if entry.is_symlink():
							continue
						if entry.is_file(follow_symlinks=False):
							total += entry.stat(follow_symlinks=False).st_size
						elif entry.is_dir(follow_symlinks=False):
							stack.append(entry.path)
					except OSError:
						continue
		except OSError:
			continue
	return total


def _database_size_bytes() -> int:
	try:
		db_name = frappe.conf.get("db_name")
		if not db_name:
			return 0
		if (frappe.conf.get("db_type") or "mariadb") == "mariadb":
			row = frappe.db.sql(
				"""
				SELECT COALESCE(SUM(data_length + index_length), 0)
				FROM information_schema.TABLES
				WHERE table_schema = %s
				""",
				(db_name,),
			)
			return int(row[0][0] or 0) if row else 0
	except Exception:
		pass
	return 0


def estimate_site_backup_footprint(settings=None) -> dict[str, Any]:
	cfg = get_effective_config(settings)
	vault_dir = get_vault_backups_dir()
	public_files_bytes = _dir_size_bytes(frappe.get_site_path("public", "files"))
	private_files_bytes = _dir_size_bytes(frappe.get_site_path("private", "files"))
	database_bytes = _database_size_bytes()

	# Conservative estimate: gzip DB (~35% raw) + files
	estimated_bundle_bytes = int(database_bytes * 0.35) + public_files_bytes + private_files_bytes
	# Staging + final .tar briefly coexist before atomic swap + cleanup
	buffer_bytes = cfg["min_free_space_mb"] * 1024 * 1024
	required_free_bytes = max(buffer_bytes, int(estimated_bundle_bytes * 2) + buffer_bytes)

	usage = shutil.disk_usage(vault_dir)
	disk_free_bytes = int(usage.free)
	disk_total_bytes = int(usage.total)
	disk_healthy = disk_free_bytes >= required_free_bytes

	return {
		"site": frappe.local.site,
		"database_bytes": database_bytes,
		"database_display": format_bytes(database_bytes),
		"public_files_bytes": public_files_bytes,
		"public_files_display": format_bytes(public_files_bytes),
		"private_files_bytes": private_files_bytes,
		"private_files_display": format_bytes(private_files_bytes),
		"files_total_bytes": public_files_bytes + private_files_bytes,
		"files_total_display": format_bytes(public_files_bytes + private_files_bytes),
		"estimated_bundle_bytes": estimated_bundle_bytes,
		"estimated_bundle_display": format_bytes(estimated_bundle_bytes),
		"required_free_bytes": required_free_bytes,
		"required_free_display": format_bytes(required_free_bytes),
		"disk_free_bytes": disk_free_bytes,
		"disk_free_display": format_bytes(disk_free_bytes),
		"disk_total_bytes": disk_total_bytes,
		"disk_total_display": format_bytes(disk_total_bytes),
		"disk_healthy": disk_healthy,
	}


def check_required_binaries() -> None:
	for binary in ("tar", "gzip"):
		if not shutil.which(binary):
			frappe.throw(
				_("Required system binary '{0}' was not found in PATH on the server.").format(binary),
				frappe.ValidationError,
			)

	db_bin, _args, bin_name = get_command(
		socket=frappe.conf.db_socket,
		host=frappe.conf.db_host,
		port=frappe.conf.db_port,
		user=frappe.conf.db_name,
		password=frappe.conf.db_password,
		db_name=frappe.conf.db_name,
		dump=True,
	)
	if not db_bin:
		frappe.throw(
			_("Database dump binary '{0}' was not found in PATH on the server.").format(bin_name),
			frappe.ValidationError,
		)


def validate_bundle_filename(filename: Any) -> tuple[str, str]:
	"""Validate bundle filename against strict regex + path traversal check. Returns (filename, abs_path)."""
	if not isinstance(filename, str):
		frappe.throw(_("Invalid backup filename."), frappe.ValidationError)

	clean = filename.strip()
	if not clean or os.path.basename(clean) != clean or not BUNDLE_FILENAME_RE.match(clean):
		frappe.throw(_("Invalid backup filename."), frappe.ValidationError)

	vault_dir = get_vault_backups_dir()
	target_path = os.path.join(vault_dir, clean)
	if not check_path_safety(base_path=vault_dir, requested_path=target_path):
		frappe.throw(_("Invalid backup path."), frappe.PermissionError)

	return clean, target_path


def _meta_path_for(bundle_path: str) -> str:
	return f"{bundle_path}.meta.json"


def _read_meta(bundle_path: str) -> dict[str, Any]:
	meta_path = _meta_path_for(bundle_path)
	if not os.path.isfile(meta_path):
		return {}
	try:
		with open(meta_path, encoding="utf-8") as f:
			data = json.load(f)
		return data if isinstance(data, dict) else {}
	except Exception:
		return {}


def _write_meta_atomic(bundle_path: str, payload: dict[str, Any]) -> None:
	meta_path = _meta_path_for(bundle_path)
	tmp_path = f"{meta_path}.tmp.{secrets.token_hex(4)}"
	with open(tmp_path, "w", encoding="utf-8") as f:
		json.dump(payload, f, indent=2)
	os.replace(tmp_path, meta_path)


def _format_mtime(mtime: float) -> str:
	dt = convert_utc_to_system_timezone(datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc))
	return dt.strftime("%Y-%m-%d %H:%M")


def list_vault_backups() -> list[dict[str, Any]]:
	vault_dir = get_vault_backups_dir()
	items: list[dict[str, Any]] = []

	try:
		entries = list(os.scandir(vault_dir))
	except OSError:
		return []

	for entry in entries:
		if not entry.is_file(follow_symlinks=False):
			continue
		if not BUNDLE_FILENAME_RE.match(entry.name):
			continue

		try:
			st = entry.stat(follow_symlinks=False)
		except OSError:
			continue

		meta = _read_meta(entry.path)
		items.append(
			{
				"filename": entry.name,
				"size_bytes": st.st_size,
				"size_display": format_bytes(st.st_size),
				"created_ts": st.st_mtime,
				"created_at": meta.get("created_at") or _format_mtime(st.st_mtime),
				"created_display": _format_mtime(st.st_mtime),
				"site": meta.get("site") or frappe.local.site,
				"includes_site_config": bool(meta.get("includes_site_config", True)),
				"encrypted": bool(meta.get("encrypted", False)),
				"created_by": meta.get("created_by") or "",
				"components": meta.get("components") or [],
			}
		)

	items.sort(key=lambda x: (x["created_ts"], x["filename"]), reverse=True)
	return items


def delete_vault_backup(filename: str) -> dict[str, Any]:
	clean, target_path = validate_bundle_filename(filename)

	active_job = get_backup_job_status()
	if active_job and active_job.get("status") in ("queued", "running") and active_job.get("filename") == clean:
		frappe.throw(_("Cannot delete a backup while it is being generated."), frappe.ValidationError)

	if not os.path.isfile(target_path):
		frappe.throw(_("Backup file not found."), frappe.DoesNotExistError)

	os.remove(target_path)
	meta_path = _meta_path_for(target_path)
	if os.path.isfile(meta_path):
		try:
			os.remove(meta_path)
		except OSError:
			pass

	return {"deleted": clean}


def enforce_retention(retention_count: int) -> list[str]:
	keep = min(max(cint(retention_count) or 3, 1), 10)
	backups = list_vault_backups()
	removed: list[str] = []
	vault_dir = get_vault_backups_dir()

	for item in backups[keep:]:
		bundle_path = os.path.join(vault_dir, item["filename"])
		try:
			if os.path.isfile(bundle_path):
				os.remove(bundle_path)
				removed.append(item["filename"])
			meta_path = _meta_path_for(bundle_path)
			if os.path.isfile(meta_path):
				os.remove(meta_path)
		except OSError:
			continue

	return removed


def _acquire_backup_lock(run_id: str) -> bool:
	redis_key = frappe.cache.make_key(BACKUP_LOCK_CACHE_KEY)
	acquired = frappe.cache.set(redis_key, run_id.encode("utf-8"), nx=True, ex=BACKUP_LOCK_TTL_SECONDS)
	return bool(acquired)


def _release_backup_lock(run_id: str | None = None) -> None:
	redis_key = frappe.cache.make_key(BACKUP_LOCK_CACHE_KEY)
	if run_id is None:
		frappe.cache.delete(redis_key)
		return
	try:
		holder = frappe.cache.get(redis_key)
		if holder is None or holder == run_id.encode("utf-8"):
			frappe.cache.delete(redis_key)
	except Exception:
		frappe.cache.delete(redis_key)


def _set_job_state(state: dict[str, Any]) -> dict[str, Any]:
	state = {**state, "updated_at": int(time.time())}
	frappe.cache.set_value(ACTIVE_JOB_CACHE_KEY, state, expires_in_sec=ACTIVE_JOB_TTL_SECONDS)
	return state


def get_backup_job_status() -> dict[str, Any] | None:
	state = frappe.cache.get_value(ACTIVE_JOB_CACHE_KEY, expires=True)
	if not isinstance(state, dict):
		return None

	if state.get("status") in ("queued", "running") and state.get("rq_job_id"):
		try:
			rq_job = get_job(state["rq_job_id"])
			if rq_job is None:
				# Job vanished from RQ (e.g. Redis restart / worker crash)
				age = int(time.time()) - cint(state.get("updated_at") or state.get("started_ts") or 0)
				if age > 60:
					_release_backup_lock(state.get("run_id"))
					state = _set_job_state(
						{
							**state,
							"status": "failed",
							"stage": "failed",
							"stage_label": "Background backup job was interrupted before completion.",
							"error": "Background worker job is no longer active. Please try again.",
						}
					)
			else:
				rq_status = rq_job.get_status(refresh=True)
				if rq_status in ("failed", "stopped", "canceled"):
					_release_backup_lock(state.get("run_id"))
					state = _set_job_state(
						{
							**state,
							"status": "failed",
							"stage": "failed",
							"stage_label": "Backup job stopped unexpectedly.",
							"error": "The background backup worker stopped or timed out. Check Error Log for details.",
						}
					)
		except Exception:
			pass

	return state


def _sha256_file(path: str) -> str:
	h = hashlib.sha256()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(1024 * 1024), b""):
			h.update(chunk)
	return h.hexdigest()


def _build_restore_readme(
	site: str,
	db_name: str,
	files_name: str,
	private_files_name: str,
	config_name: str | None,
	encrypted: bool,
) -> str:
	lines = [
		"JAHAN KODAK — COMPLETE ERPNEXT SITE BACKUP",
		"==========================================",
		f"Source Site:      {site}",
		f"Generated At:     {now_datetime().strftime('%Y-%m-%d %H:%M:%S')}",
		f"Frappe Version:   {getattr(frappe, '__version__', 'unknown')}",
		f"Backup Encrypted: {'Yes (GPG — requires backup_encryption_key)' if encrypted else 'No'}",
		"",
		"INCLUDED FILES",
		"--------------",
		f"- Database Dump:  {db_name}",
		f"- Public Files:   {files_name}",
		f"- Private Files:  {private_files_name}",
	]
	if config_name:
		lines.append(f"- Site Config:    {config_name}  (SENSITIVE — contains DB password & encryption_key)")
	else:
		lines.append("- Site Config:    Not included (excluded by operator)")

	lines.extend(
		[
			"",
			"HOW TO RESTORE ON A TARGET BENCH",
			"--------------------------------",
			"1. Extract this archive into a temporary folder:",
			"   mkdir -p /tmp/erpnext_restore && tar -xf <this-backup>.tar -C /tmp/erpnext_restore",
			"",
			"2. Run Frappe's standard restore command from your frappe-bench directory:",
			f"   bench --site <target_site> restore /tmp/erpnext_restore/{db_name} \\",
			f"     --with-public-files /tmp/erpnext_restore/{files_name} \\",
			f"     --with-private-files /tmp/erpnext_restore/{private_files_name}",
			"",
			"3. Run migrations and clear cache:",
			"   bench --site <target_site> migrate",
			"   bench --site <target_site> clear-cache",
			"",
			"NOTE: If you are restoring onto a brand-new server and need encrypted fields",
			"(such as stored API secrets / passwords) to remain readable, ensure the",
			"encryption_key from site_config_backup.json is copied into target site_config.json.",
		]
	)
	return "\n".join(lines) + "\n"


def start_complete_backup_job(
	desk_user: str,
	include_site_config: bool = True,
	ip_address: str = "",
	run_sync: bool = False,
) -> dict[str, Any]:
	"""Validate prerequisites, acquire site-level lock, and enqueue a complete backup bundle job."""
	settings = get_vault_settings()
	cfg = get_effective_config(settings)

	# Check existing job first (and clean up stale crashed state if any)
	existing = get_backup_job_status()
	if existing and existing.get("status") in ("queued", "running"):
		frappe.throw(
			_("A complete backup job is already in progress. Please wait for it to finish."),
			frappe.ValidationError,
		)

	check_required_binaries()
	footprint = estimate_site_backup_footprint(settings)
	if not footprint["disk_healthy"]:
		frappe.throw(
			_(
				"Insufficient free disk space on server ({0} free, at least {1} recommended for safe complete backup)."
			).format(footprint["disk_free_display"], footprint["required_free_display"]),
			frappe.ValidationError,
		)

	run_id = f"vault_{now_datetime().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}"
	if not _acquire_backup_lock(run_id):
		frappe.throw(
			_("Another complete backup job just started. Please wait for it to finish."),
			frappe.ValidationError,
		)

	rq_job_id = f"jk_backup_vault_{run_id}"
	initial_state = {
		"run_id": run_id,
		"rq_job_id": rq_job_id,
		"status": "queued",
		"stage": "queued",
		"stage_label": "Queued for background worker…",
		"percent": 5,
		"include_site_config": bool(include_site_config),
		"started_by": desk_user,
		"started_ts": int(time.time()),
		"started_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		"filename": None,
		"size_bytes": 0,
		"size_display": "",
		"error": None,
	}
	_set_job_state(initial_state)

	write_audit_log(
		action="Backup Started",
		status="Info",
		details=f"Complete backup queued (include_site_config={bool(include_site_config)}, retention={cfg['retention_count']}).",
		desk_user=desk_user,
		ip_address=ip_address,
		commit=False,
	)

	try:
		if run_sync:
			run_complete_backup_job(
				run_id=run_id,
				desk_user=desk_user,
				include_site_config=bool(include_site_config),
				ip_address=ip_address,
			)
			return get_backup_job_status() or initial_state

		frappe.enqueue(
			"jahan_kodak.backup_vault.packager.run_complete_backup_job",
			queue="long",
			timeout=BACKUP_LOCK_TTL_SECONDS,
			job_id=rq_job_id,
			deduplicate=True,
			enqueue_after_commit=True,
			run_id=run_id,
			desk_user=desk_user,
			include_site_config=bool(include_site_config),
			ip_address=ip_address,
		)
	except Exception:
		_release_backup_lock(run_id)
		_set_job_state(
			{
				**initial_state,
				"status": "failed",
				"stage": "failed",
				"stage_label": "Could not enqueue background backup job.",
				"error": "Failed to schedule background backup job. Ensure Redis & workers are running.",
			}
		)
		raise

	return initial_state


def run_complete_backup_job(
	run_id: str,
	desk_user: str,
	include_site_config: bool = True,
	ip_address: str = "",
) -> dict[str, Any]:
	"""Execute full site backup (--with-files --compress) and bundle into a single .tar archive."""
	staging_dir = os.path.join(get_vault_staging_root(), run_id)
	current_state = frappe.cache.get_value(ACTIVE_JOB_CACHE_KEY, expires=True) or {
		"run_id": run_id,
		"started_by": desk_user,
		"started_ts": int(time.time()),
		"started_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
		"include_site_config": bool(include_site_config),
	}

	def update_progress(stage: str, stage_label: str, percent: int, **extra):
		nonlocal current_state
		current_state = _set_job_state(
			{
				**current_state,
				"status": "running",
				"stage": stage,
				"stage_label": stage_label,
				"percent": percent,
				**extra,
			}
		)

	try:
		os.makedirs(staging_dir, exist_ok=True)
		settings = get_vault_settings()
		cfg = get_effective_config(settings)

		# Stage 1: Pre-flight disk & binaries check
		update_progress("preflight", "Checking free disk space and server tools…", 12)
		check_required_binaries()
		footprint = estimate_site_backup_footprint(settings)
		if not footprint["disk_healthy"]:
			raise RuntimeError(
				f"Insufficient free disk space ({footprint['disk_free_display']} free; "
				f"{footprint['required_free_display']} required)."
			)

		# Ensure standard file folders exist so tar never fails on an empty site
		os.makedirs(frappe.get_site_path("public", "files"), exist_ok=True)
		os.makedirs(frappe.get_site_path("private", "files"), exist_ok=True)

		odb = BackupGenerator(
			db_name=frappe.conf.db_name,
			user=frappe.conf.db_name,
			password=frappe.conf.db_password,
			backup_path=staging_dir,
			db_socket=frappe.conf.db_socket,
			db_host=frappe.conf.db_host,
			db_port=frappe.conf.db_port,
			db_type=frappe.conf.db_type,
			compress_files=True,
			ignore_conf=False,
		)
		odb.set_backup_file_name()

		# Stage 2: MariaDB Dump
		update_progress("database", "Dumping MariaDB database (mariadb-dump + gzip)…", 32)
		odb.take_dump()

		# Stage 3: Site config copy (optional)
		config_copied = False
		if include_site_config:
			update_progress("config", "Copying site_config.json…", 45)
			odb.copy_site_config()
			config_copied = os.path.isfile(odb.backup_path_conf)

		# Stage 4: Public & Private files
		update_progress("files", "Archiving public/files and private/files (.tgz)…", 68)
		odb.backup_files()

		encrypted = bool(frappe.get_system_settings("encrypt_backup"))
		if encrypted:
			update_progress("encrypt", "Encrypting backup files with GPG…", 80)
			odb.backup_encryption()

		# Stage 5: Package single .tar bundle
		update_progress("bundle", "Packaging single downloadable .tar archive…", 90)

		db_basename = os.path.basename(odb.backup_path_db)
		files_basename = os.path.basename(odb.backup_path_files)
		private_files_basename = os.path.basename(odb.backup_path_private_files)
		config_basename = os.path.basename(odb.backup_path_conf) if config_copied else None

		files_to_pack: list[tuple[str, str, str]] = [
			("database", odb.backup_path_db, db_basename),
			("public_files", odb.backup_path_files, files_basename),
			("private_files", odb.backup_path_private_files, private_files_basename),
		]
		if config_copied and config_basename:
			files_to_pack.append(("site_config", odb.backup_path_conf, config_basename))

		components_meta = []
		for comp_type, abs_path, arc_name in files_to_pack:
			if not os.path.isfile(abs_path):
				raise RuntimeError(f"Expected backup component '{arc_name}' was not created.")
			components_meta.append(
				{
					"type": comp_type,
					"filename": arc_name,
					"size_bytes": os.path.getsize(abs_path),
					"size_display": format_bytes(os.path.getsize(abs_path)),
					"sha256": _sha256_file(abs_path),
				}
			)

		readme_path = os.path.join(staging_dir, "RESTORE_README.txt")
		with open(readme_path, "w", encoding="utf-8") as f:
			f.write(
				_build_restore_readme(
					site=frappe.local.site,
					db_name=db_basename,
					files_name=files_basename,
					private_files_name=private_files_basename,
					config_name=config_basename,
					encrypted=encrypted,
				)
			)

		created_at_str = now_datetime().strftime("%Y-%m-%d %H:%M:%S")
		bundle_filename = f"{odb.todays_date}-{odb.site_slug}-complete-backup.tar"
		manifest_payload = {
			"bundle_filename": bundle_filename,
			"site": frappe.local.site,
			"frappe_version": getattr(frappe, "__version__", ""),
			"created_at": created_at_str,
			"created_by": desk_user,
			"includes_site_config": config_copied,
			"encrypted": encrypted,
			"components": components_meta,
		}
		manifest_path = os.path.join(staging_dir, "manifest.json")
		with open(manifest_path, "w", encoding="utf-8") as f:
			json.dump(manifest_payload, f, indent=2)

		tmp_bundle_path = os.path.join(staging_dir, bundle_filename)
		with tarfile.open(tmp_bundle_path, "w") as tar:
			for _comp_type, abs_path, arc_name in files_to_pack:
				tar.add(abs_path, arcname=arc_name)
			tar.add(manifest_path, arcname="manifest.json")
			tar.add(readme_path, arcname="RESTORE_README.txt")

		vault_dir = get_vault_backups_dir()
		final_bundle_path = os.path.join(vault_dir, bundle_filename)
		os.replace(tmp_bundle_path, final_bundle_path)
		final_size = os.path.getsize(final_bundle_path)

		_write_meta_atomic(
			final_bundle_path,
			{
				**manifest_payload,
				"size_bytes": final_size,
				"size_display": format_bytes(final_size),
			},
		)

		removed_old = enforce_retention(cfg["retention_count"])

		final_state = _set_job_state(
			{
				**current_state,
				"status": "completed",
				"stage": "completed",
				"stage_label": "Complete backup bundle ready for download.",
				"percent": 100,
				"filename": bundle_filename,
				"size_bytes": final_size,
				"size_display": format_bytes(final_size),
				"includes_site_config": config_copied,
				"completed_at": now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
				"error": None,
			}
		)

		detail_parts = [f"{bundle_filename} ({format_bytes(final_size)})"]
		if config_copied:
			detail_parts.append("includes site_config")
		if removed_old:
			detail_parts.append(f"pruned {len(removed_old)} older bundle(s)")

		write_audit_log(
			action="Backup Completed",
			status="Success",
			details="; ".join(detail_parts),
			desk_user=desk_user,
			ip_address=ip_address,
			commit=True,
		)
		return final_state

	except Exception as exc:
		frappe.log_error("Complete Backup Vault Failed", frappe.get_traceback())
		safe_err = _sanitize_error_message(exc)
		_set_job_state(
			{
				**current_state,
				"status": "failed",
				"stage": "failed",
				"stage_label": "Complete backup failed.",
				"error": safe_err,
			}
		)
		write_audit_log(
			action="Backup Failed",
			status="Error",
			details=safe_err,
			desk_user=desk_user,
			ip_address=ip_address,
			commit=True,
		)
		raise
	finally:
		shutil.rmtree(staging_dir, ignore_errors=True)
		_release_backup_lock(run_id)


def _sanitize_error_message(exc: Exception) -> str:
	msg = str(exc or "").strip()
	if isinstance(exc, (frappe.ValidationError, frappe.ExecutableNotFound, RuntimeError)) and msg:
		return msg[:260]
	return "Backup job failed on the server. Check ERPNext Error Log for technical details."
