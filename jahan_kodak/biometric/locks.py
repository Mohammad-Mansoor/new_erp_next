# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

import frappe
from frappe.utils import now_datetime
from redis.exceptions import LockNotOwnedError

ALLOWED_LEASE_DOCTYPES = frozenset({"Attendance Sync Outbox", "Attendance Sync Inbox"})


def make_site_lock_key(lock_name: str) -> str:
	"""Return a site-prefixed Redis key so multi-site benches sharing Redis never collide."""
	clean = (lock_name or "").strip()
	if not clean:
		raise ValueError("lock_name is required.")
	raw_key = frappe.cache.make_key(f"attendance_sync::lock::{clean}")
	return raw_key.decode("utf-8") if isinstance(raw_key, bytes) else str(raw_key)


@contextmanager
def site_redis_lock(
	lock_name: str,
	*,
	timeout: int = 120,
	blocking: bool = False,
	blocking_timeout: float | None = None,
) -> Iterator[bool]:
	"""Acquire a site-scoped distributed Redis lock with safe token-verified release."""
	full_key = make_site_lock_key(lock_name)
	lock = frappe.cache.lock(
		full_key,
		timeout=timeout,
		blocking=blocking,
		blocking_timeout=blocking_timeout,
	)
	acquired = bool(lock.acquire(blocking=blocking, blocking_timeout=blocking_timeout))
	try:
		yield acquired
	finally:
		if acquired:
			try:
				lock.release()
			except LockNotOwnedError:
				# Lock expired naturally before release; avoid clobbering a new owner.
				pass


def _validate_lease_doctype(doctype: str) -> str:
	if doctype not in ALLOWED_LEASE_DOCTYPES:
		raise ValueError(f"Unsupported lease doctype: {doctype!r}")
	return f"`tab{doctype}`"


def reclaim_expired_leases(
	doctype: str,
	*,
	locked_status: str,
	reset_status: str = "Retry",
	now_dt: datetime | None = None,
) -> int:
	"""Reset rows stuck in ``locked_status`` whose ``lease_expires_at`` has passed."""
	table = _validate_lease_doctype(doctype)
	ref_now = now_dt or now_datetime()
	frappe.db.sql(
		f"""
		UPDATE {table}
		SET
			`status` = %s,
			`locked_by` = NULL,
			`claim_token` = NULL,
			`lease_expires_at` = NULL,
			`modified` = %s
		WHERE `status` = %s
		  AND `lease_expires_at` IS NOT NULL
		  AND `lease_expires_at` < %s
		""",
		(reset_status, ref_now, locked_status, ref_now),
	)
	return int(frappe.db._cursor.rowcount or 0)


def claim_batch_with_lease(
	doctype: str,
	*,
	eligible_statuses: tuple[str, ...],
	locked_status: str,
	worker_id: str,
	lease_seconds: int = 120,
	limit: int = 100,
	now_dt: datetime | None = None,
) -> tuple[str, list[str]]:
	"""Atomically claim a bounded batch of rows using FOR UPDATE SKIP LOCKED and a fenced lease token.

	Must be called within the caller's transaction; does not commit internally.
	"""
	table = _validate_lease_doctype(doctype)
	if not eligible_statuses:
		return "", []
	if limit < 1:
		return "", []

	ref_now = now_dt or now_datetime()
	lease_until = ref_now + timedelta(seconds=max(10, int(lease_seconds)))
	claim_token = secrets.token_hex(12)

	placeholders = ", ".join(["%s"] * len(eligible_statuses))
	rows = frappe.db.sql(
		f"""
		SELECT `name`
		FROM {table}
		WHERE `status` IN ({placeholders})
		  AND (`next_retry_at` IS NULL OR `next_retry_at` <= %s)
		ORDER BY `punch_time` ASC, `creation` ASC
		LIMIT %s
		FOR UPDATE SKIP LOCKED
		""",
		(*eligible_statuses, ref_now, int(limit)),
	)
	names = [row[0] for row in rows]
	if not names:
		return "", []

	name_placeholders = ", ".join(["%s"] * len(names))
	frappe.db.sql(
		f"""
		UPDATE {table}
		SET
			`status` = %s,
			`locked_by` = %s,
			`claim_token` = %s,
			`lease_expires_at` = %s,
			`modified` = %s
		WHERE `name` IN ({name_placeholders})
		  AND `status` IN ({placeholders})
		""",
		(locked_status, worker_id, claim_token, lease_until, ref_now, *names, *eligible_statuses),
	)
	return claim_token, names


def complete_leased_row(
	doctype: str,
	*,
	name: str,
	claim_token: str,
	expected_locked_status: str,
	new_status: str,
	extra_fields: dict | None = None,
	now_dt: datetime | None = None,
) -> bool:
	"""Fenced state transition that succeeds only if ``claim_token`` and ``expected_locked_status`` still match."""
	table = _validate_lease_doctype(doctype)
	ref_now = now_dt or now_datetime()

	assignments = [
		"`status` = %s",
		"`locked_by` = NULL",
		"`claim_token` = NULL",
		"`lease_expires_at` = NULL",
		"`modified` = %s",
	]
	params: list = [new_status, ref_now]

	allowed_extra = {
		"cloud_inbox_id",
		"cloud_punch_status",
		"cloud_employee_checkin",
		"synced_at",
		"retry_count",
		"next_retry_at",
		"last_http_status",
		"last_error",
		"punch_log",
		"punch_outcome",
		"employee_checkin",
		"processed_at",
	}
	for col, val in (extra_fields or {}).items():
		if col not in allowed_extra:
			raise ValueError(f"Column '{col}' is not permitted in fenced lease completion.")
		assignments.append(f"`{col}` = %s")
		params.append(val)

	params.extend([name, expected_locked_status, claim_token])
	frappe.db.sql(
		f"""
		UPDATE {table}
		SET {", ".join(assignments)}
		WHERE `name` = %s
		  AND `status` = %s
		  AND `claim_token` = %s
		""",
		tuple(params),
	)
	return int(frappe.db._cursor.rowcount or 0) == 1
