# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import hashlib
import math
import secrets
import time
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime
from frappe.utils.password import passlibctx

VAULT_COOKIE_NAME = "jk_backup_vault_token"
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128

SESSION_CACHE_PREFIX = "jk_backup_vault:session:"
FAIL_CACHE_PREFIX = "jk_backup_vault:fail:"
LOCKOUT_CACHE_PREFIX = "jk_backup_vault:lockout:"

DEFAULT_SESSION_TIMEOUT_MINUTES = 30
DEFAULT_MAX_FAILED_ATTEMPTS = 5
DEFAULT_LOCKOUT_MINUTES = 15
DEFAULT_RETENTION_COUNT = 3
DEFAULT_MIN_FREE_SPACE_MB = 512


def get_vault_settings():
	"""Load Backup Vault Settings with safe defaults."""
	doc = frappe.get_single("Backup Vault Settings")
	return doc


def get_effective_config(settings=None) -> dict[str, Any]:
	settings = settings or get_vault_settings()
	return {
		"session_timeout_minutes": min(
			max(cint(settings.session_timeout_minutes) or DEFAULT_SESSION_TIMEOUT_MINUTES, 5), 120
		),
		"max_failed_attempts": min(
			max(cint(settings.max_failed_attempts) or DEFAULT_MAX_FAILED_ATTEMPTS, 3), 20
		),
		"lockout_minutes": min(
			max(cint(settings.lockout_minutes) or DEFAULT_LOCKOUT_MINUTES, 5), 120
		),
		"retention_count": min(
			max(cint(settings.retention_count) or DEFAULT_RETENTION_COUNT, 1), 10
		),
		"min_free_space_mb": min(
			max(cint(settings.min_free_space_mb) or DEFAULT_MIN_FREE_SPACE_MB, 128), 102400
		),
		"default_include_site_config": bool(
			1 if settings.default_include_site_config is None else cint(settings.default_include_site_config)
		),
		"password_version": cint(settings.password_version) or 1,
	}


def get_client_ip() -> str:
	ip = getattr(frappe.local, "request_ip", None)
	if not ip and getattr(frappe.local, "request", None):
		ip = getattr(frappe.local.request, "remote_addr", None)
	return (str(ip).strip() if ip else "unknown")[:120]


def require_desk_user() -> str:
	"""Enforce that the caller is an authenticated ERPNext Desk user (never Guest / Website User)."""
	user = getattr(frappe.session, "user", None)
	if not user or user == "Guest":
		frappe.throw(_("You must be logged into ERPNext Desk to access Complete Backup Vault."), frappe.PermissionError)

	if user != "Administrator":
		user_type = frappe.db.get_value("User", user, "user_type")
		if user_type != "System User":
			frappe.throw(
				_("Only Desk users are permitted to access Complete Backup Vault."),
				frappe.PermissionError,
			)

	return user


def can_initialize_vault(user: str | None = None) -> bool:
	user = user or getattr(frappe.session, "user", None)
	if not user or user == "Guest":
		return False
	if user == "Administrator":
		return True
	return "System Manager" in frappe.get_roles(user)


def is_vault_initialized(settings=None) -> bool:
	settings = settings or get_vault_settings()
	return bool((settings.password_hash or "").strip())


def validate_new_password(new_password: Any, confirm_password: Any | None = None) -> str:
	if not isinstance(new_password, str) or not new_password.strip():
		frappe.throw(_("Password is required."), frappe.ValidationError)

	if len(new_password) < MIN_PASSWORD_LENGTH:
		frappe.throw(
			_("Vault password must be at least {0} characters long.").format(MIN_PASSWORD_LENGTH),
			frappe.ValidationError,
		)

	if len(new_password) > MAX_PASSWORD_LENGTH:
		frappe.throw(
			_("Vault password must not exceed {0} characters.").format(MAX_PASSWORD_LENGTH),
			frappe.ValidationError,
		)

	if confirm_password is not None and new_password != confirm_password:
		frappe.throw(_("New password and confirmation do not match."), frappe.ValidationError)

	return new_password


def hash_password(raw_password: str) -> str:
	return passlibctx.hash(raw_password)


def verify_password_hash(raw_password: Any, stored_hash: str | None) -> bool:
	if not isinstance(raw_password, str) or not raw_password or not stored_hash:
		return False
	try:
		return bool(passlibctx.verify(raw_password, stored_hash))
	except (ValueError, TypeError):
		return False


def _token_cache_key(raw_token: str) -> str:
	digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
	return f"{SESSION_CACHE_PREFIX}{digest}"


def _get_request_vault_token() -> str | None:
	local_token = getattr(frappe.local, "_jk_backup_vault_token", None)
	if local_token:
		return local_token

	req = getattr(frappe.local, "request", None)
	if req and getattr(req, "cookies", None):
		token = req.cookies.get(VAULT_COOKIE_NAME)
		if token:
			return token

	return None


def _actor_scopes(desk_user: str, ip_address: str) -> list[str]:
	scopes = [f"user:{desk_user}"]
	if ip_address and ip_address != "unknown":
		scopes.append(f"ip:{ip_address}")
	return scopes


def get_lockout_remaining_seconds(desk_user: str, ip_address: str) -> int:
	now_ts = int(time.time())
	max_remaining = 0
	for scope in _actor_scopes(desk_user, ip_address):
		lock_until = frappe.cache.get_value(f"{LOCKOUT_CACHE_PREFIX}{scope}", expires=True)
		if lock_until:
			remaining = cint(lock_until) - now_ts
			if remaining > max_remaining:
				max_remaining = remaining
	return max(0, max_remaining)


def clear_failed_attempts(desk_user: str, ip_address: str) -> None:
	for scope in _actor_scopes(desk_user, ip_address):
		frappe.cache.delete_value(f"{FAIL_CACHE_PREFIX}{scope}")
		frappe.cache.delete_value(f"{LOCKOUT_CACHE_PREFIX}{scope}")


def record_failed_attempt(desk_user: str, ip_address: str, settings=None) -> dict[str, Any]:
	cfg = get_effective_config(settings)
	max_attempts = cfg["max_failed_attempts"]
	lockout_seconds = cfg["lockout_minutes"] * 60
	now_ts = int(time.time())

	highest_count = 0
	locked_now = False

	for scope in _actor_scopes(desk_user, ip_address):
		fail_key = f"{FAIL_CACHE_PREFIX}{scope}"
		current = cint(frappe.cache.get_value(fail_key, expires=True)) + 1
		if current > highest_count:
			highest_count = current

		if current >= max_attempts:
			locked_now = True
			frappe.cache.set_value(
				f"{LOCKOUT_CACHE_PREFIX}{scope}",
				now_ts + lockout_seconds,
				expires_in_sec=lockout_seconds,
			)
			frappe.cache.delete_value(fail_key)
		else:
			frappe.cache.set_value(fail_key, current, expires_in_sec=lockout_seconds)

	if locked_now:
		write_audit_log(
			action="Lockout Triggered",
			status="Error",
			details=f"Reached {max_attempts} consecutive invalid password attempts; locked for {cfg['lockout_minutes']} min.",
			desk_user=desk_user,
			ip_address=ip_address,
			commit=True,
		)
	else:
		write_audit_log(
			action="Unlock Failed",
			status="Warning",
			details=f"Invalid vault password ({highest_count} of {max_attempts} attempts).",
			desk_user=desk_user,
			ip_address=ip_address,
			commit=True,
		)

	return {
		"failed_attempts": highest_count,
		"max_attempts": max_attempts,
		"locked": locked_now,
		"lockout_minutes": cfg["lockout_minutes"],
	}


def issue_vault_session(desk_user: str, settings=None) -> dict[str, Any]:
	cfg = get_effective_config(settings)
	ttl_seconds = cfg["session_timeout_minutes"] * 60
	now_ts = int(time.time())
	expires_at = now_ts + ttl_seconds

	raw_token = secrets.token_urlsafe(32)
	payload = {
		"desk_user": desk_user,
		"password_version": cfg["password_version"],
		"created_at": now_ts,
		"expires_at": expires_at,
	}

	frappe.cache.set_value(_token_cache_key(raw_token), payload, expires_in_sec=ttl_seconds)
	frappe.local._jk_backup_vault_token = raw_token

	cookie_manager = getattr(frappe.local, "cookie_manager", None)
	if cookie_manager:
		cookie_manager.set_cookie(
			VAULT_COOKIE_NAME,
			raw_token,
			httponly=True,
			samesite="Strict",
			max_age=ttl_seconds,
		)

	return {
		"expires_at": expires_at,
		"expires_in_seconds": ttl_seconds,
	}


def revoke_current_vault_session() -> None:
	raw_token = _get_request_vault_token()
	if raw_token:
		frappe.cache.delete_value(_token_cache_key(raw_token))

	if hasattr(frappe.local, "_jk_backup_vault_token"):
		frappe.local._jk_backup_vault_token = None

	cookie_manager = getattr(frappe.local, "cookie_manager", None)
	if cookie_manager:
		cookie_manager.delete_cookie(VAULT_COOKIE_NAME)


def get_active_vault_session(desk_user: str | None = None, settings=None) -> dict[str, Any] | None:
	desk_user = desk_user or getattr(frappe.session, "user", None)
	if not desk_user or desk_user == "Guest":
		return None

	settings = settings or get_vault_settings()
	if not is_vault_initialized(settings):
		return None

	raw_token = _get_request_vault_token()
	if not raw_token:
		return None

	payload = frappe.cache.get_value(_token_cache_key(raw_token), expires=True)
	if not isinstance(payload, dict):
		return None

	cfg = get_effective_config(settings)
	now_ts = int(time.time())

	if payload.get("desk_user") != desk_user:
		return None
	if cint(payload.get("password_version")) != cfg["password_version"]:
		return None
	if cint(payload.get("expires_at")) <= now_ts:
		return None

	return {
		**payload,
		"expires_in_seconds": max(0, cint(payload.get("expires_at")) - now_ts),
	}


def require_unlocked_vault() -> tuple[str, Any, dict[str, Any]]:
	"""Validate both Desk authentication and an active, non-expired vault password session."""
	desk_user = require_desk_user()
	settings = get_vault_settings()

	if not is_vault_initialized(settings):
		frappe.throw(
			_("Backup Vault password has not been configured yet."),
			frappe.PermissionError,
		)

	session = get_active_vault_session(desk_user=desk_user, settings=settings)
	if not session:
		cookie_manager = getattr(frappe.local, "cookie_manager", None)
		if cookie_manager and _get_request_vault_token():
			cookie_manager.delete_cookie(VAULT_COOKIE_NAME)
		frappe.throw(
			_("Backup Vault is locked or your session expired. Please enter the vault password."),
			frappe.PermissionError,
		)

	return desk_user, settings, session


def _save_password_hash(settings, hashed_password: str, updated_by: str, bump_version: bool) -> int:
	new_version = (cint(settings.password_version) or 1) + (1 if bump_version else 0)
	settings.password_hash = hashed_password
	settings.password_version = new_version
	settings.password_updated_on = now_datetime()
	settings.password_updated_by = updated_by
	settings.save(ignore_permissions=True)
	return new_version


def initialize_vault_password(
	new_password: str,
	confirm_password: str,
	desk_user: str | None = None,
	ip_address: str | None = None,
) -> dict[str, Any]:
	desk_user = desk_user or require_desk_user()
	ip_address = ip_address or get_client_ip()

	if not can_initialize_vault(desk_user):
		frappe.throw(
			_("Only a System Manager or Administrator can set the initial Backup Vault password."),
			frappe.PermissionError,
		)

	settings = get_vault_settings()
	if is_vault_initialized(settings):
		frappe.throw(
			_("Backup Vault password is already configured. Unlock the vault to change it."),
			frappe.ValidationError,
		)

	validated = validate_new_password(new_password, confirm_password)
	hashed = hash_password(validated)
	_save_password_hash(settings, hashed, updated_by=desk_user, bump_version=False)
	clear_failed_attempts(desk_user, ip_address)
	session_info = issue_vault_session(desk_user, settings=settings)

	write_audit_log(
		action="Initial Password Set",
		status="Success",
		details="Initial static vault password configured.",
		desk_user=desk_user,
		ip_address=ip_address,
		commit=False,
	)
	return session_info


def unlock_vault_with_password(
	password: str,
	desk_user: str | None = None,
	ip_address: str | None = None,
) -> dict[str, Any]:
	desk_user = desk_user or require_desk_user()
	ip_address = ip_address or get_client_ip()
	settings = get_vault_settings()

	if not is_vault_initialized(settings):
		frappe.throw(
			_("Backup Vault is not initialized yet. Ask a System Manager to configure the initial password."),
			frappe.ValidationError,
		)

	lock_remaining = get_lockout_remaining_seconds(desk_user, ip_address)
	if lock_remaining > 0:
		mins = max(1, math.ceil(lock_remaining / 60))
		frappe.throw(
			_("Too many failed attempts. Backup Vault unlock is locked for about {0} minute(s).").format(mins),
			frappe.ValidationError,
		)

	if not verify_password_hash(password, settings.password_hash):
		result = record_failed_attempt(desk_user, ip_address, settings=settings)
		if result["locked"]:
			frappe.throw(
				_("Too many failed attempts. Backup Vault unlock is now locked for {0} minutes.").format(
					result["lockout_minutes"]
				),
				frappe.ValidationError,
			)
		frappe.throw(
			_("Incorrect vault password ({0} of {1} attempts used).").format(
				result["failed_attempts"], result["max_attempts"]
			),
			frappe.ValidationError,
		)

	# Transparently re-hash if passlib scheme policy was upgraded
	if passlibctx.needs_update(settings.password_hash):
		_save_password_hash(settings, hash_password(password), updated_by=desk_user, bump_version=False)

	clear_failed_attempts(desk_user, ip_address)
	session_info = issue_vault_session(desk_user, settings=settings)
	write_audit_log(
		action="Vault Unlocked",
		status="Success",
		details="Static vault password verified.",
		desk_user=desk_user,
		ip_address=ip_address,
		commit=False,
	)
	return session_info


def change_vault_password(
	current_password: str,
	new_password: str,
	confirm_password: str,
) -> dict[str, Any]:
	desk_user, settings, _session = require_unlocked_vault()
	ip_address = get_client_ip()

	if not verify_password_hash(current_password, settings.password_hash):
		write_audit_log(
			action="Unlock Failed",
			status="Warning",
			details="Password change rejected: current vault password did not match.",
			desk_user=desk_user,
			ip_address=ip_address,
			commit=True,
		)
		frappe.throw(_("Current vault password is incorrect."), frappe.ValidationError)

	validated = validate_new_password(new_password, confirm_password)
	if validated == current_password:
		frappe.throw(
			_("New vault password must be different from the current password."),
			frappe.ValidationError,
		)

	revoke_current_vault_session()
	_save_password_hash(settings, hash_password(validated), updated_by=desk_user, bump_version=True)
	session_info = issue_vault_session(desk_user, settings=settings)

	write_audit_log(
		action="Password Changed",
		status="Success",
		details="Static vault password updated; all other active vault sessions revoked.",
		desk_user=desk_user,
		ip_address=ip_address,
		commit=False,
	)
	return session_info


def set_vault_password_from_cli(new_password: str) -> dict[str, Any]:
	"""CLI-only helper for initial setup or emergency password reset via `bench execute`."""
	validated = validate_new_password(new_password)
	settings = get_vault_settings()
	was_initialized = is_vault_initialized(settings)
	new_version = _save_password_hash(
		settings,
		hash_password(validated),
		updated_by="CLI",
		bump_version=was_initialized,
	)
	write_audit_log(
		action="Password Changed" if was_initialized else "Initial Password Set",
		status="Success",
		details="Static vault password set via bench CLI; previous sessions revoked.",
		desk_user="CLI",
		ip_address="localhost",
		commit=True,
	)
	return {"status": "ok", "password_version": new_version}


def write_audit_log(
	action: str,
	status: str = "Info",
	details: str = "",
	desk_user: str | None = None,
	ip_address: str | None = None,
	commit: bool = False,
) -> None:
	"""Write a sanitized security/activity event to Backup Vault Log without ever raising on log failure."""
	try:
		doc = frappe.get_doc(
			{
				"doctype": "Backup Vault Log",
				"event_time": now_datetime(),
				"action": action,
				"status": status,
				"desk_user": (desk_user or getattr(frappe.session, "user", None) or "System")[:140],
				"ip_address": (ip_address or get_client_ip())[:120],
				"details": (details or "")[:500],
			}
		)
		doc.insert(ignore_permissions=True)
		if commit and not frappe.flags.in_test:
			frappe.db.commit()
	except Exception:
		frappe.logger("jahan_kodak.backup_vault").exception("Failed to write Backup Vault Log entry")


def get_recent_audit_logs(limit: int = 25) -> list[dict[str, Any]]:
	limit = min(max(cint(limit) or 25, 1), 100)
	rows = frappe.get_all(
		"Backup Vault Log",
		fields=["name", "event_time", "action", "status", "desk_user", "ip_address", "details"],
		order_by="event_time desc",
		limit_page_length=limit,
		ignore_permissions=True,
	)
	return [
		{
			"name": r.name,
			"event_time": str(r.event_time) if r.event_time else "",
			"action": r.action,
			"status": r.status,
			"desk_user": r.desk_user or "",
			"ip_address": r.ip_address or "",
			"details": r.details or "",
		}
		for r in rows
	]
