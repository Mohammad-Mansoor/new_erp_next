# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import os
from typing import Any

import frappe
from frappe import _
from frappe.utils import sbool
from frappe.utils.response import send_private_file

from jahan_kodak.backup_vault.auth import (
	can_initialize_vault,
	change_vault_password,
	get_active_vault_session,
	get_client_ip,
	get_effective_config,
	get_lockout_remaining_seconds,
	get_recent_audit_logs,
	get_vault_settings,
	initialize_vault_password,
	is_vault_initialized,
	require_desk_user,
	require_unlocked_vault,
	revoke_current_vault_session,
	set_vault_password_from_cli,
	unlock_vault_with_password,
	write_audit_log,
)
from jahan_kodak.backup_vault.packager import (
	VAULT_BACKUPS_SUBDIR,
	delete_vault_backup,
	estimate_site_backup_footprint,
	get_backup_job_status,
	list_vault_backups,
	start_complete_backup_job,
	validate_bundle_filename,
)


@frappe.whitelist(methods=["GET", "POST"])
def get_vault_state() -> dict[str, Any]:
	"""Return lock/initialization status for the currently logged-in Desk user."""
	desk_user = require_desk_user()
	settings = get_vault_settings()
	cfg = get_effective_config(settings)
	initialized = is_vault_initialized(settings)
	session = get_active_vault_session(desk_user=desk_user, settings=settings) if initialized else None
	lockout_remaining = get_lockout_remaining_seconds(desk_user, get_client_ip()) if initialized and not session else 0

	return {
		"site": frappe.local.site,
		"desk_user": desk_user,
		"initialized": initialized,
		"can_initialize": can_initialize_vault(desk_user),
		"unlocked": bool(session),
		"expires_in_seconds": session["expires_in_seconds"] if session else 0,
		"lockout_remaining_seconds": lockout_remaining,
		"max_failed_attempts": cfg["max_failed_attempts"],
		"lockout_minutes": cfg["lockout_minutes"],
	}


@frappe.whitelist(methods=["POST"])
def initialize_password(new_password: str, confirm_password: str) -> dict[str, Any]:
	"""One-time setup of the initial static vault password (System Manager / Administrator only)."""
	desk_user = require_desk_user()
	session_info = initialize_vault_password(
		new_password=new_password,
		confirm_password=confirm_password,
		desk_user=desk_user,
		ip_address=get_client_ip(),
	)
	return {
		"unlocked": True,
		"expires_in_seconds": session_info["expires_in_seconds"],
		"message": _("Backup Vault password initialized."),
	}


@frappe.whitelist(methods=["POST"])
def unlock_vault(password: str) -> dict[str, Any]:
	"""Verify the static vault password and issue an HttpOnly session cookie."""
	desk_user = require_desk_user()
	session_info = unlock_vault_with_password(
		password=password,
		desk_user=desk_user,
		ip_address=get_client_ip(),
	)
	return {
		"unlocked": True,
		"expires_in_seconds": session_info["expires_in_seconds"],
		"message": _("Backup Vault unlocked."),
	}


@frappe.whitelist(methods=["POST"])
def lock_vault() -> dict[str, Any]:
	"""Immediately lock the current Backup Vault session and clear its HttpOnly cookie."""
	desk_user = require_desk_user()
	revoke_current_vault_session()
	write_audit_log(
		action="Vault Locked",
		status="Info",
		details="Vault session locked by user.",
		desk_user=desk_user,
		ip_address=get_client_ip(),
		commit=False,
	)
	return {"unlocked": False}


@frappe.whitelist(methods=["POST"])
def change_password(current_password: str, new_password: str, confirm_password: str) -> dict[str, Any]:
	"""Change the static Backup Vault password and revoke all other active sessions."""
	session_info = change_vault_password(
		current_password=current_password,
		new_password=new_password,
		confirm_password=confirm_password,
	)
	return {
		"updated": True,
		"expires_in_seconds": session_info["expires_in_seconds"],
		"message": _("Vault access password updated. All other active sessions have been signed out."),
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_dashboard_data() -> dict[str, Any]:
	"""Return footprint stats, available single-file bundles, active job status, and audit logs."""
	desk_user, settings, session = require_unlocked_vault()
	cfg = get_effective_config(settings)
	backups = list_vault_backups()
	footprint = estimate_site_backup_footprint(settings)
	active_job = get_backup_job_status()
	audit_logs = get_recent_audit_logs(limit=25)

	return {
		"site": frappe.local.site,
		"desk_user": desk_user,
		"expires_in_seconds": session["expires_in_seconds"],
		"config": {
			"retention_count": cfg["retention_count"],
			"default_include_site_config": cfg["default_include_site_config"],
			"session_timeout_minutes": cfg["session_timeout_minutes"],
			"max_failed_attempts": cfg["max_failed_attempts"],
			"lockout_minutes": cfg["lockout_minutes"],
		},
		"footprint": footprint,
		"backups": backups,
		"active_job": active_job,
		"audit_logs": audit_logs,
	}


@frappe.whitelist(methods=["POST"])
def start_backup(include_site_config: int | bool | str = 1) -> dict[str, Any]:
	"""Trigger an asynchronous complete site backup (--with-files) packaged into a single .tar file."""
	desk_user, _settings, _session = require_unlocked_vault()
	include_cfg = bool(sbool(include_site_config))
	job_state = start_complete_backup_job(
		desk_user=desk_user,
		include_site_config=include_cfg,
		ip_address=get_client_ip(),
	)
	return {"job": job_state}


@frappe.whitelist(methods=["GET", "POST"])
def get_backup_status() -> dict[str, Any]:
	"""Poll live status of the latest/active complete backup job."""
	_desk_user, _settings, session = require_unlocked_vault()
	job = get_backup_job_status()
	return {
		"expires_in_seconds": session["expires_in_seconds"],
		"job": job,
	}


@frappe.whitelist(methods=["POST"])
def delete_backup(filename: str) -> dict[str, Any]:
	"""Delete a stored complete backup bundle from the server."""
	desk_user, _settings, _session = require_unlocked_vault()
	result = delete_vault_backup(filename)
	write_audit_log(
		action="Backup Deleted",
		status="Info",
		details=f"Removed {result['deleted']} from vault storage.",
		desk_user=desk_user,
		ip_address=get_client_ip(),
		commit=False,
	)
	return result


@frappe.whitelist(methods=["GET"])
def download_backup(filename: str):
	"""Stream a stored single-file complete backup bundle directly from disk."""
	desk_user, _settings, _session = require_unlocked_vault()
	clean_name, target_path = validate_bundle_filename(filename)

	if not os.path.isfile(target_path):
		frappe.throw(_("Backup file not found."), frappe.DoesNotExistError)

	size_bytes = os.path.getsize(target_path)
	write_audit_log(
		action="Backup Downloaded",
		status="Success",
		details=f"Downloaded {clean_name} ({size_bytes} bytes).",
		desk_user=desk_user,
		ip_address=get_client_ip(),
		commit=True,
	)

	response = send_private_file(f"/{VAULT_BACKUPS_SUBDIR}/{clean_name}")
	response.headers["Content-Disposition"] = f'attachment; filename="{clean_name}"'
	response.headers["Cache-Control"] = "no-store, private"
	response.headers["X-Content-Type-Options"] = "nosniff"
	return response


def set_vault_password_cli(new_password: str) -> dict[str, Any]:
	"""Non-whitelisted CLI helper:
	bench --site <site> execute jahan_kodak.api.backup_vault.set_vault_password_cli --args '["YourStrongPassword"]'
	"""
	return set_vault_password_from_cli(new_password)
