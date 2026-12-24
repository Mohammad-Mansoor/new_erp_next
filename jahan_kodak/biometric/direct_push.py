# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

"""Local Branch Mode A Direct Push delivery, fallback spill, and mode-aware orchestrator.

Step 3.4 responsibilities:
- Orchestrate Mode A (``Direct to Cloud (Immediate Push)``) delivery from Local Branch
  to Cloud HQ ``/push_direct_attendance``:
  - Serialize concurrent Local Branch Direct Push workers with site-scoped Redis lock
    ``site_redis_lock("branch_direct_push")`` plus conditional claim ownership checks.
  - Reclaim stale ``Direct Pushing`` rows safely after mid-flight process crashes without
    re-polling biometric devices.
  - Preserve canonical ``event_id``, ``punch_uid``, and ``payload_hash`` identical to
    Mode B Outbox and Cloud HQ Inbox.
  - Support configurable fallback (``fallback_to_outbox_on_direct_failure``):
    - ``1`` (default): automatically spill failed/timed-out punches to
      ``Attendance Sync Outbox`` (``delivery_origin = "Direct Push Fallback"``) so
      ``outbox.sync_outbox_to_cloud()`` delivers them reliably in the background.
    - ``0``: transition to ``Direct Push Failed`` with bounded exponential backoff retries
      (``direct_retry_count`` / ``next_direct_retry_at``) and preserve failed rows visibly
      for operator recovery via ``spill_failed_direct_punches_to_outbox()``.
  - Preflight payload size check and HTTP 413 batch halving sharing the 15-minute Redis
    adaptive batch-size hint (never mutating ``Attendance Sync Config.batch_size``), and
    halting single oversized items (``N == 1``) with ``SINGLE_ITEM_TOO_LARGE`` instead of
    entering an infinite Outbox 413 loop.
- Provide ``run_branch_delivery_cycle()`` to coordinate Mode A, Mode B, and zero-loss
  live delivery-mode switching (``Direct <-> Outbox``).
- Strictly enforce Local Branch invariants: never create ``Employee Checkin`` records,
  never modify ``Shift Type.last_sync_of_checkin``, and never leak credentials or secrets.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jahan_kodak.biometric.constants import (
	DELIVERY_MODE_DIRECT,
	DELIVERY_MODE_OUTBOX,
	MAX_BATCH_EVENTS,
	MAX_COMPRESSED_BODY_BYTES,
	MAX_DECOMPRESSED_BODY_BYTES,
	PUNCH_STATUS_DIRECT_FAILED,
	PUNCH_STATUS_DIRECT_PUSHING,
	PUNCH_STATUS_PENDING,
	PUNCH_STATUS_QUEUED,
	PUNCH_STATUS_SYNCED,
	format_punch_time,
	normalize_punch_time,
	redact_sensitive_text,
)
from jahan_kodak.biometric.locks import site_redis_lock
from jahan_kodak.biometric.outbox import (
	ADAPTIVE_BATCH_SIZE_TTL_SECONDS,
	DEFAULT_MAX_BATCHES_PER_RUN,
	DEFAULT_OUTBOX_BATCH_SIZE,
	DEFAULT_WORKER_TIME_BUDGET_SECONDS,
	DELIVERY_ORIGIN_DIRECT_FALLBACK,
	MAX_DEAD_LETTER_RECOVERY_LIMIT,
	assert_local_branch_config,
	assert_system_manager,
	build_wire_event_from_punch_row,
	enqueue_punch_to_outbox,
	get_effective_batch_size,
	preflight_check_payload_size,
	record_adaptive_batch_success,
	record_branch_run_log,
	refresh_local_branch_watermarks_safely,
	set_adaptive_batch_size_hint,
	sync_outbox_to_cloud,
	update_local_punch_log_delivery_state,
)
from jahan_kodak.biometric.transport import (
	ENDPOINT_PUSH_DIRECT,
	FAILURE_MALFORMED_RESPONSE,
	FAILURE_SERVER_ERROR,
	TransportConfig,
	TransportResponse,
	build_http_session,
	compute_next_retry_at,
	load_transport_config,
	post_signed_json,
	redact_transport_text,
)

RUN_TYPE_DIRECT_PUSH = "Direct Push"
RUN_TYPE_DIRECT_RETRY = "Direct Retry"

DIRECT_PUSH_LOCK_NAME = "branch_direct_push"
MIN_STALE_DIRECT_SECONDS = 120

# Cloud /push_direct_attendance per-item statuses indicating durable Cloud HQ ownership.
CLOUD_DIRECT_DURABLE_STATUSES = frozenset(
	{
		"PROCESSED",
		"RECONCILED",
		"DUPLICATE_SUPPRESSED",
		"UNMAPPED_EMPLOYEE",
		"INACTIVE_EMPLOYEE",
		"CLOUD_BUSINESS_ERROR",
		"ACCEPTED_QUEUED",
	}
)


# ----------------------------------------------------------------------
# Stale Claim Reclamation & Conditional Claim Helpers
# ----------------------------------------------------------------------
def reclaim_stale_direct_pushing(
	*,
	stale_seconds: int = MIN_STALE_DIRECT_SECONDS,
	branch_id: str | None = None,
	reference_now: datetime | None = None,
) -> int:
	"""Reclaim local ``Biometric Punch Log`` rows stuck in ``Direct Pushing`` past timeout.

	Resets stale rows back to ``Pending`` (preserving ``direct_retry_count``) and appends
	an immutable ``STALE_DIRECT_PUSH_RECLAIMED`` audit entry into ``processing_history``.
	"""
	ref_now = normalize_punch_time(reference_now or now_datetime())
	cutoff = ref_now - timedelta(seconds=max(30, cint(stale_seconds)))

	params: list[Any] = [PUNCH_STATUS_DIRECT_PUSHING, cutoff]
	branch_clause = ""
	clean_bid = (branch_id or "").strip()
	if clean_bid:
		branch_clause = "AND `branch_id` = %s"
		params.append(clean_bid)

	stale_rows = frappe.db.sql(
		f"""
		SELECT `name`
		FROM `tabBiometric Punch Log`
		WHERE `status` = %s
		  AND (`last_direct_attempt_at` IS NULL OR `last_direct_attempt_at` < %s)
		  {branch_clause}
		ORDER BY `punch_time` ASC, `creation` ASC
		FOR UPDATE SKIP LOCKED
		""",
		tuple(params),
		as_dict=True,
	)

	reclaimed = 0
	for row in stale_rows:
		updated = update_local_punch_log_delivery_state(
			row["name"],
			new_status=PUNCH_STATUS_PENDING,
			last_outcome_code="STALE_DIRECT_PUSH_RECLAIMED",
			clear_next_direct_retry=True,
			history_entry={
				"event": "STALE_DIRECT_PUSH_RECLAIMED",
				"timestamp": format_punch_time(ref_now),
				"cutoff": format_punch_time(cutoff),
				"status": PUNCH_STATUS_PENDING,
			},
		)
		if updated:
			reclaimed += 1

	if reclaimed > 0:
		frappe.db.commit()
	return reclaimed


def _claim_direct_push_batch(
	*,
	branch_id: str,
	limit: int,
	max_retry_attempts: int,
	claim_ts: datetime,
) -> list[dict[str, Any]]:
	"""Atomically claim up to ``limit`` due local ``Biometric Punch Log`` rows into ``Direct Pushing``.

	Commits the claim BEFORE opening any HTTP socket so mid-flight crashes leave rows
	cleanly recoverable via ``reclaim_stale_direct_pushing()``.
	"""
	bounded_limit = max(1, min(MAX_BATCH_EVENTS, cint(limit)))
	params: list[Any] = [
		PUNCH_STATUS_PENDING,
		PUNCH_STATUS_DIRECT_FAILED,
		max(1, cint(max_retry_attempts)),
		claim_ts,
	]
	branch_clause = ""
	clean_bid = (branch_id or "").strip()
	if clean_bid:
		branch_clause = "AND `branch_id` = %s"
		params.append(clean_bid)
	params.append(bounded_limit)

	candidates = frappe.db.sql(
		f"""
		SELECT `name`, `punch_uid`, `device`, `device_serial_number`, `branch_id`,
		       `device_user_id`, `punch_time`, `punch_state_code`, `verify_type_code`,
		       `source_channel`, `status`, `direct_retry_count`, `raw_payload`
		FROM `tabBiometric Punch Log`
		WHERE (
			`status` = %s
			OR (
				`status` = %s
				AND COALESCE(`direct_retry_count`, 0) < %s
				AND `next_direct_retry_at` IS NOT NULL
				AND `next_direct_retry_at` <= %s
			)
		)
		{branch_clause}
		ORDER BY `punch_time` ASC, `creation` ASC
		LIMIT %s
		FOR UPDATE SKIP LOCKED
		""",
		tuple(params),
		as_dict=True,
	)
	if not candidates:
		frappe.db.commit()
		return []

	names = [r["name"] for r in candidates]
	placeholders = ", ".join(["%s"] * len(names))
	frappe.db.sql(
		f"""
		UPDATE `tabBiometric Punch Log`
		SET `status` = %s,
		    `last_direct_attempt_at` = %s,
		    `modified` = %s
		WHERE `name` IN ({placeholders})
		  AND `status` IN (%s, %s)
		""",
		(
			PUNCH_STATUS_DIRECT_PUSHING,
			claim_ts,
			claim_ts,
			*names,
			PUNCH_STATUS_PENDING,
			PUNCH_STATUS_DIRECT_FAILED,
		),
	)
	frappe.db.commit()

	for row in candidates:
		row["prior_status"] = row.get("status")
		row["claim_ts"] = claim_ts
	return candidates


def _is_direct_claim_still_owned(punch_uid: str, claim_ts: datetime) -> bool:
	"""Verify optimistic claim ownership (row still in ``Direct Pushing`` with our ``claim_ts``)."""
	rows = frappe.db.sql(
		"""
		SELECT `status`, `last_direct_attempt_at`
		FROM `tabBiometric Punch Log`
		WHERE `name` = %s
		FOR UPDATE
		""",
		(punch_uid,),
		as_dict=True,
	)
	if not rows:
		return False
	cur = rows[0]
	if cur.get("status") != PUNCH_STATUS_DIRECT_PUSHING:
		return False
	cur_ts = cur.get("last_direct_attempt_at")
	if cur_ts is None:
		return False
	return normalize_punch_time(cur_ts) == normalize_punch_time(claim_ts)


def _handle_direct_retryable_failure(
	*,
	row: Mapping[str, Any],
	claim_ts: datetime,
	ref_now: datetime,
	branch_id: str,
	fallback_to_outbox: bool,
	max_retry_attempts: int,
	failure_class: str,
	error_code: str,
	error_message: str,
	http_status: int = 0,
	retry_after_seconds: int | None = None,
	secrets_to_mask: Iterable[str | None] = (),
	rand_fn: Callable[[], float] | None = None,
) -> str:
	"""Handle a retryable Direct Push failure for one claimed row (spill to Outbox or schedule retry).

	Returns one of: ``"SPILLED"``, ``"RETRY_SCHEDULED"``, ``"RETRY_EXHAUSTED"``, ``"FENCED_OUT"``.
	"""
	eid = row["name"]
	if not _is_direct_claim_still_owned(eid, claim_ts):
		return "FENCED_OUT"

	safe_err = redact_transport_text(
		f"{error_code}: {error_message}" if error_code else error_message,
		secrets_to_mask=secrets_to_mask,
		max_length=500,
	)

	if fallback_to_outbox:
		enq_res = enqueue_punch_to_outbox(
			row,
			delivery_origin=DELIVERY_ORIGIN_DIRECT_FALLBACK,
			branch_id=branch_id,
			actor="Administrator",
			reason=safe_err,
			now_dt=ref_now,
		)
		if enq_res.get("status") in ("ENQUEUED", "ALREADY_EXISTS"):
			return "SPILLED"
		# Defensive fallback if Outbox insert itself failed unexpectedly: keep visible in Direct Push Failed.

	prev_retry = max(0, cint(row.get("direct_retry_count")))
	new_retry = prev_retry + 1
	exhausted = new_retry >= max_retry_attempts
	next_retry = (
		None
		if exhausted
		else compute_next_retry_at(
			new_retry,
			failure_class=failure_class,
			retry_after_seconds=retry_after_seconds,
			now_dt=ref_now,
			rand_fn=rand_fn,
		)
	)
	outcome_code = "DIRECT_RETRY_EXHAUSTED" if exhausted else (error_code or failure_class)
	update_local_punch_log_delivery_state(
		eid,
		new_status=PUNCH_STATUS_DIRECT_FAILED,
		last_outcome_code=outcome_code,
		direct_retry_count=new_retry,
		next_direct_retry_at=next_retry,
		clear_next_direct_retry=exhausted,
		error_message=safe_err,
		secrets_to_mask=secrets_to_mask,
		history_entry={
			"event": "DIRECT_PUSH_RETRY_EXHAUSTED" if exhausted else "DIRECT_PUSH_FAILED_RETRY",
			"timestamp": format_punch_time(ref_now),
			"http_status": cint(http_status),
			"error_code": outcome_code,
			"error_message": safe_err,
			"direct_retry_count": new_retry,
			"next_direct_retry_at": format_punch_time(next_retry) if next_retry else None,
			"status": PUNCH_STATUS_DIRECT_FAILED,
		},
	)
	return "RETRY_EXHAUSTED" if exhausted else "RETRY_SCHEDULED"


def _handle_direct_permanent_failure(
	*,
	row: Mapping[str, Any],
	claim_ts: datetime,
	ref_now: datetime,
	max_retry_attempts: int,
	error_code: str,
	error_message: str,
	http_status: int = 0,
	secrets_to_mask: Iterable[str | None] = (),
) -> str:
	"""Mark a claimed Direct Push row permanently failed without entering an infinite retry/Outbox loop."""
	eid = row["name"]
	if not _is_direct_claim_still_owned(eid, claim_ts):
		return "FENCED_OUT"

	safe_err = redact_transport_text(
		f"{error_code}: {error_message}" if error_code else error_message,
		secrets_to_mask=secrets_to_mask,
		max_length=500,
	)
	update_local_punch_log_delivery_state(
		eid,
		new_status=PUNCH_STATUS_DIRECT_FAILED,
		last_outcome_code=error_code or "PERMANENT_REJECTED",
		direct_retry_count=max(1, cint(max_retry_attempts)),
		clear_next_direct_retry=True,
		error_message=safe_err,
		secrets_to_mask=secrets_to_mask,
		history_entry={
			"event": "DIRECT_PUSH_PERMANENT_FAILED",
			"timestamp": format_punch_time(ref_now),
			"http_status": cint(http_status),
			"error_code": error_code or "PERMANENT_REJECTED",
			"error_message": safe_err,
			"status": PUNCH_STATUS_DIRECT_FAILED,
		},
	)
	return "PERMANENT_FAILED"


def _handle_direct_http_413(
	*,
	valid_rows: list[dict[str, Any]],
	claim_ts: datetime,
	ref_now: datetime,
	branch_id: str,
	max_retry_attempts: int,
	error_code: str,
	error_message: str,
	secrets_to_mask: Iterable[str | None] = (),
) -> dict[str, Any]:
	"""Handle preflight or server HTTP 413 for a claimed Direct Push batch.

	- ``N > 1``: release claimed ``Direct Pushing`` rows back to ``Pending`` WITHOUT
	  incrementing ``direct_retry_count``, halve ``effective_batch_size``, and store the
	  15-minute Redis adaptive hint (never modifying ``Attendance Sync Config.batch_size``).
	- ``N == 1``: splitting is impossible; do NOT spill into an infinite Outbox 413 loop.
	  Mark the single row ``Direct Push Failed`` with ``SINGLE_ITEM_TOO_LARGE`` and
	  ``direct_retry_count = max_retry_attempts``.
	"""
	n = len(valid_rows)
	released_for_split = 0
	permanent_failed = 0
	fenced_conflicts = 0
	new_batch_size: int | None = None

	if n > 1:
		new_batch_size = max(1, n // 2)
		safe_err = redact_transport_text(
			f"HTTP_413_SPLIT ({error_code}): direct batch of {n} exceeded size limit; splitting to {new_batch_size}. {error_message}",
			secrets_to_mask=secrets_to_mask,
			max_length=500,
		)
		for row in valid_rows:
			eid = row["name"]
			if not _is_direct_claim_still_owned(eid, claim_ts):
				fenced_conflicts += 1
				continue
			update_local_punch_log_delivery_state(
				eid,
				new_status=PUNCH_STATUS_PENDING,
				last_outcome_code="HTTP_413_SPLIT",
				clear_next_direct_retry=True,
				error_message=safe_err,
				secrets_to_mask=secrets_to_mask,
				history_entry={
					"event": "DIRECT_PUSH_HTTP_413_SPLIT",
					"timestamp": format_punch_time(ref_now),
					"previous_batch_size": n,
					"new_batch_size": new_batch_size,
					"status": PUNCH_STATUS_PENDING,
				},
			)
			released_for_split += 1
		frappe.db.commit()
		set_adaptive_batch_size_hint(
			branch_id,
			new_batch_size,
			ttl_seconds=ADAPTIVE_BATCH_SIZE_TTL_SECONDS,
		)
	elif n == 1:
		row = valid_rows[0]
		outcome = _handle_direct_permanent_failure(
			row=row,
			claim_ts=claim_ts,
			ref_now=ref_now,
			max_retry_attempts=max_retry_attempts,
			error_code="SINGLE_ITEM_TOO_LARGE",
			error_message=error_message or "Single event exceeds HTTP 413 payload limit.",
			http_status=413,
			secrets_to_mask=secrets_to_mask,
		)
		if outcome == "PERMANENT_FAILED":
			permanent_failed = 1
		else:
			fenced_conflicts = 1
		frappe.db.commit()

	return {
		"released_for_split": released_for_split,
		"permanent_failed": permanent_failed,
		"fenced_conflicts": fenced_conflicts,
		"new_batch_size": new_batch_size,
	}


# ----------------------------------------------------------------------
# Mode A Direct Push Execution Engine
# ----------------------------------------------------------------------
def push_pending_punches_direct(
	*,
	batch_size: int | None = None,
	max_batches: int = DEFAULT_MAX_BATCHES_PER_RUN,
	stale_seconds: int | None = None,
	time_budget_seconds: float = DEFAULT_WORKER_TIME_BUDGET_SECONDS,
	ignore_mode_check: bool = False,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	rand_fn: Callable[[], float] | None = None,
	http_sender: Callable[..., Any] | None = None,
	record_run_log: bool = True,
	refresh_local_watermarks: bool = True,
	max_compressed_bytes: int = MAX_COMPRESSED_BODY_BYTES,
	max_decompressed_bytes: int = MAX_DECOMPRESSED_BODY_BYTES,
	before_send_hook: Callable[[datetime, list[str]], None] | None = None,
) -> dict[str, Any]:
	"""Claim staged local punches and push them directly to Cloud HQ ``/push_direct_attendance``.

	Guarantees:
	- Strictly enforces ``Local Branch`` role and never creates local ``Employee Checkin``.
	- Serialized via site-scoped Redis lock ``branch_direct_push`` plus conditional
	  ``(status='Direct Pushing', last_direct_attempt_at=claim_ts)`` ownership checks.
	- Falls back cleanly to ``Attendance Sync Outbox`` when
	  ``fallback_to_outbox_on_direct_failure == 1``, or executes bounded exponential backoff
	  Direct Retries when fallback is disabled.
	"""
	started_mono = time.monotonic()
	config = assert_local_branch_config(require_enabled=False)
	if not cint(getattr(config, "enabled", 0)):
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"reclaimed": 0,
			"claimed": 0,
			"synced": 0,
			"spilled_to_outbox": 0,
			"retried": 0,
			"permanent_failed": 0,
			"split_events": 0,
			"fenced_conflicts": 0,
			"batches_sent": 0,
			"watermarks_advanced": 0,
			"run_log": None,
		}

	delivery_mode = (getattr(config, "delivery_mode", "") or DELIVERY_MODE_OUTBOX).strip()
	if not ignore_mode_check and delivery_mode != DELIVERY_MODE_DIRECT:
		return {
			"status": "Skipped",
			"reason": "NOT_DIRECT_PUSH_MODE",
			"reclaimed": 0,
			"claimed": 0,
			"synced": 0,
			"spilled_to_outbox": 0,
			"retried": 0,
			"permanent_failed": 0,
			"split_events": 0,
			"fenced_conflicts": 0,
			"batches_sent": 0,
			"watermarks_advanced": 0,
			"run_log": None,
		}

	ref_now = normalize_punch_time(reference_now or now_datetime())
	cfg = transport_config or load_transport_config(require_enabled=True)
	secrets_to_mask = (cfg.api_key, cfg.api_secret)

	fallback_enabled = bool(cint(getattr(config, "fallback_to_outbox_on_direct_failure", 1)))
	configured_batch = max(
		1,
		min(
			MAX_BATCH_EVENTS,
			cint(batch_size or getattr(config, "batch_size", DEFAULT_OUTBOX_BATCH_SIZE) or DEFAULT_OUTBOX_BATCH_SIZE),
		),
	)
	effective_batch_size = get_effective_batch_size(configured_batch, cfg.branch_id)
	max_retries = max(1, cint(cfg.max_retry_attempts or getattr(config, "max_retry_attempts", 10) or 10))
	eff_stale_seconds = max(
		MIN_STALE_DIRECT_SECONDS,
		cint(stale_seconds or (cfg.http_timeout_seconds + 60)),
	)
	lock_timeout = max(MIN_STALE_DIRECT_SECONDS, cfg.http_timeout_seconds + 90)
	bounded_max_batches = max(1, cint(max_batches or DEFAULT_MAX_BATCHES_PER_RUN))

	with site_redis_lock(DIRECT_PUSH_LOCK_NAME, timeout=lock_timeout, blocking=False) as acquired:
		if not acquired:
			return {
				"status": "Skipped",
				"reason": "DIRECT_PUSH_LOCK_BUSY",
				"reclaimed": 0,
				"claimed": 0,
				"synced": 0,
				"spilled_to_outbox": 0,
				"retried": 0,
				"permanent_failed": 0,
				"split_events": 0,
				"fenced_conflicts": 0,
				"batches_sent": 0,
				"watermarks_advanced": 0,
				"run_log": None,
			}

		reclaimed = reclaim_stale_direct_pushing(
			stale_seconds=eff_stale_seconds,
			branch_id=cfg.branch_id,
			reference_now=ref_now,
		)

		claimed_total = 0
		synced_total = 0
		spilled_total = 0
		retried_total = 0
		permanent_failed_total = 0
		split_events_total = 0
		fenced_total = 0
		batches_sent = 0
		saw_fresh_pending = False
		saw_direct_retry = False
		last_failure_note = ""

		owned_session = build_http_session() if (http_sender is None and session is None) else None
		active_session = session or owned_session

		try:
			for _batch_idx in range(bounded_max_batches):
				if time_budget_seconds > 0 and (time.monotonic() - started_mono) >= time_budget_seconds:
					break

				claim_ts = normalize_punch_time(ref_now)
				claimed_rows = _claim_direct_push_batch(
					branch_id=cfg.branch_id,
					limit=effective_batch_size,
					max_retry_attempts=max_retries,
					claim_ts=claim_ts,
				)
				if not claimed_rows:
					break

				claimed_total += len(claimed_rows)
				for row in claimed_rows:
					if row.get("prior_status") == PUNCH_STATUS_DIRECT_FAILED:
						saw_direct_retry = True
					else:
						saw_fresh_pending = True

				valid_rows: list[dict[str, Any]] = []
				valid_events: list[dict[str, Any]] = []
				invalid_happened = False

				for row in claimed_rows:
					try:
						_canon, wire_ev, _pjson, _phash = build_wire_event_from_punch_row(
							row,
							branch_id_override=cfg.branch_id,
						)
					except Exception as exc:
						invalid_happened = True
						outcome = _handle_direct_permanent_failure(
							row=row,
							claim_ts=claim_ts,
							ref_now=ref_now,
							max_retry_attempts=max_retries,
							error_code="INVALID_LOCAL_PUNCH_PAYLOAD",
							error_message=str(exc),
							secrets_to_mask=secrets_to_mask,
						)
						if outcome == "PERMANENT_FAILED":
							permanent_failed_total += 1
						else:
							fenced_total += 1
						continue
					valid_rows.append(row)
					valid_events.append(wire_ev)

				if invalid_happened:
					frappe.db.commit()
				if not valid_rows:
					continue

				# Optional deterministic test hook strictly AFTER claim commit and BEFORE send/completion.
				if before_send_hook is not None:
					before_send_hook(claim_ts, [r["name"] for r in valid_rows])

				batch_id = f"DP-{cfg.branch_id}-{secrets.token_hex(6)}"
				payload = {
					"branch_id": cfg.branch_id,
					"batch_id": batch_id,
					"events": valid_events,
				}

				# Pre-flight size check before opening HTTP socket.
				fits_limit, preflight_code, uncomp_len, wire_len = preflight_check_payload_size(
					payload,
					use_gzip=cfg.use_gzip,
					max_compressed_bytes=max_compressed_bytes,
					max_decompressed_bytes=max_decompressed_bytes,
				)
				if not fits_limit:
					split_res = _handle_direct_http_413(
						valid_rows=valid_rows,
						claim_ts=claim_ts,
						ref_now=ref_now,
						branch_id=cfg.branch_id,
						max_retry_attempts=max_retries,
						error_code=preflight_code or "LOCAL_PAYLOAD_TOO_LARGE",
						error_message=(
							f"Preflight size check failed (uncompressed={uncomp_len}B, wire={wire_len}B)."
						),
						secrets_to_mask=secrets_to_mask,
					)
					split_events_total += split_res["released_for_split"]
					permanent_failed_total += split_res["permanent_failed"]
					fenced_total += split_res["fenced_conflicts"]
					if split_res["new_batch_size"] is not None:
						effective_batch_size = split_res["new_batch_size"]
					continue

				batches_sent += 1
				resp: TransportResponse = post_signed_json(
					cfg,
					ENDPOINT_PUSH_DIRECT,
					payload,
					session=active_session,
					clock_fn=clock_fn,
					nonce_fn=nonce_fn,
					http_sender=http_sender,
				)

				# Case 1: HTTP 413 (from Cloud HQ, proxy, or transport preflight)
				if resp.http_status == 413 or resp.should_split_batch:
					split_res = _handle_direct_http_413(
						valid_rows=valid_rows,
						claim_ts=claim_ts,
						ref_now=ref_now,
						branch_id=cfg.branch_id,
						max_retry_attempts=max_retries,
						error_code=resp.error_code or "PAYLOAD_TOO_LARGE",
						error_message=resp.error_message or "Cloud HQ rejected Direct Push batch with HTTP 413.",
						secrets_to_mask=secrets_to_mask,
					)
					split_events_total += split_res["released_for_split"]
					permanent_failed_total += split_res["permanent_failed"]
					fenced_total += split_res["fenced_conflicts"]
					if split_res["new_batch_size"] is not None:
						effective_batch_size = split_res["new_batch_size"]
					continue

				# Case 2: HTTP 200 with structured per-item results list
				if resp.ok and isinstance(resp.data, dict) and isinstance(resp.data.get("results"), list):
					record_adaptive_batch_success(cfg.branch_id)
					by_id: dict[str, dict[str, Any]] = {}
					for item in resp.data["results"]:
						if isinstance(item, dict):
							item_eid = str(item.get("event_id") or "").strip()
							if item_eid:
								by_id[item_eid] = item

					for row in valid_rows:
						eid = row["name"]
						item = by_id.get(eid)

						# Missing event_id in HTTP 200 response -> NEVER mark Synced to Cloud.
						if item is None:
							outcome = _handle_direct_retryable_failure(
								row=row,
								claim_ts=claim_ts,
								ref_now=ref_now,
								branch_id=cfg.branch_id,
								fallback_to_outbox=fallback_enabled,
								max_retry_attempts=max_retries,
								failure_class=FAILURE_MALFORMED_RESPONSE,
								error_code="MISSING_FROM_CLOUD_RESPONSE",
								error_message=f"Cloud HQ Direct Push HTTP 200 omitted event_id '{eid}'.",
								http_status=resp.http_status,
								secrets_to_mask=secrets_to_mask,
								rand_fn=rand_fn,
							)
							if outcome == "SPILLED":
								spilled_total += 1
							elif outcome == "RETRY_SCHEDULED":
								retried_total += 1
							elif outcome == "RETRY_EXHAUSTED":
								permanent_failed_total += 1
							else:
								fenced_total += 1
							continue

						item_status = str(item.get("status") or "").strip().upper()
						if item_status in CLOUD_DIRECT_DURABLE_STATUSES:
							if not _is_direct_claim_still_owned(eid, claim_ts):
								fenced_total += 1
								continue
							cloud_checkin = str(item.get("employee_checkin") or "").strip()[:140]
							outcome_code = str(item.get("outcome_code") or item_status).strip()[:140]
							err_note = str(item.get("error_message") or item.get("warning") or "").strip()

							update_local_punch_log_delivery_state(
								eid,
								new_status=PUNCH_STATUS_SYNCED,
								last_outcome_code=outcome_code,
								cloud_status=item_status,
								cloud_employee_checkin=cloud_checkin,
								clear_next_direct_retry=True,
								error_message=err_note if item_status in ("UNMAPPED_EMPLOYEE", "INACTIVE_EMPLOYEE", "CLOUD_BUSINESS_ERROR") else "",
								secrets_to_mask=secrets_to_mask,
								history_entry={
									"event": "DIRECT_PUSH_SYNCED_TO_CLOUD",
									"timestamp": format_punch_time(ref_now),
									"batch_id": batch_id,
									"cloud_status": item_status,
									"outcome_code": outcome_code,
									"cloud_employee_checkin": cloud_checkin or None,
									"status": PUNCH_STATUS_SYNCED,
								},
							)
							synced_total += 1
						elif item_status == "PERMANENT_REJECTED":
							err_code = str(item.get("error_code") or "PERMANENT_REJECTED").strip()[:64]
							err_msg = str(item.get("error_message") or "Permanently rejected by Cloud HQ.")
							outcome = _handle_direct_permanent_failure(
								row=row,
								claim_ts=claim_ts,
								ref_now=ref_now,
								max_retry_attempts=max_retries,
								error_code=err_code,
								error_message=err_msg,
								http_status=resp.http_status,
								secrets_to_mask=secrets_to_mask,
							)
							if outcome == "PERMANENT_FAILED":
								permanent_failed_total += 1
							else:
								fenced_total += 1
						else:
							err_code = str(item.get("error_code") or item_status or "RETRYABLE_ERROR").strip()[:64]
							err_msg = str(
								item.get("error_message")
								or f"Cloud HQ returned retryable/unrecognized Direct Push status '{item_status or '<empty>'}'."
							)
							outcome = _handle_direct_retryable_failure(
								row=row,
								claim_ts=claim_ts,
								ref_now=ref_now,
								branch_id=cfg.branch_id,
								fallback_to_outbox=fallback_enabled,
								max_retry_attempts=max_retries,
								failure_class=FAILURE_SERVER_ERROR,
								error_code=err_code,
								error_message=err_msg,
								http_status=resp.http_status,
								secrets_to_mask=secrets_to_mask,
								rand_fn=rand_fn,
							)
							if outcome == "SPILLED":
								spilled_total += 1
							elif outcome == "RETRY_SCHEDULED":
								retried_total += 1
							elif outcome == "RETRY_EXHAUSTED":
								permanent_failed_total += 1
							else:
								fenced_total += 1

					frappe.db.commit()
					continue

				# Case 3: Batch-level network/timeout/HTTP failure or malformed 200 body
				batch_retryable = bool(resp.retryable) if not resp.ok else True
				batch_failure_class = resp.failure_class if not resp.ok else FAILURE_MALFORMED_RESPONSE
				batch_err_code = resp.error_code or (
					"MALFORMED_DIRECT_RESPONSE" if resp.ok else batch_failure_class
				)
				batch_err_msg = resp.error_message or (
					"Cloud HQ Direct Push HTTP 200 missing valid 'results' array."
					if resp.ok
					else f"Cloud HQ Direct Push failed ({batch_failure_class})."
				)
				last_failure_note = redact_transport_text(
					f"{batch_err_code}: {batch_err_msg}",
					secrets_to_mask=secrets_to_mask,
					max_length=300,
				)

				for row in valid_rows:
					if batch_retryable:
						outcome = _handle_direct_retryable_failure(
							row=row,
							claim_ts=claim_ts,
							ref_now=ref_now,
							branch_id=cfg.branch_id,
							fallback_to_outbox=fallback_enabled,
							max_retry_attempts=max_retries,
							failure_class=batch_failure_class,
							error_code=batch_err_code,
							error_message=batch_err_msg,
							http_status=resp.http_status,
							retry_after_seconds=resp.retry_after_seconds,
							secrets_to_mask=secrets_to_mask,
							rand_fn=rand_fn,
						)
						if outcome == "SPILLED":
							spilled_total += 1
						elif outcome == "RETRY_SCHEDULED":
							retried_total += 1
						elif outcome == "RETRY_EXHAUSTED":
							permanent_failed_total += 1
						else:
							fenced_total += 1
					else:
						outcome = _handle_direct_permanent_failure(
							row=row,
							claim_ts=claim_ts,
							ref_now=ref_now,
							max_retry_attempts=max_retries,
							error_code=batch_err_code,
							error_message=batch_err_msg,
							http_status=resp.http_status,
							secrets_to_mask=secrets_to_mask,
						)
						if outcome == "PERMANENT_FAILED":
							permanent_failed_total += 1
						else:
							fenced_total += 1

				frappe.db.commit()
				# Stop after a batch-level outage/auth/rate-limit failure in this tick.
				break
		finally:
			if owned_session is not None:
				owned_session.close()

		watermarks_advanced = 0
		if refresh_local_watermarks and synced_total > 0:
			watermarks_advanced = refresh_local_branch_watermarks_safely()
			frappe.db.commit()

		duration_ms = int((time.monotonic() - started_mono) * 1000)
		run_type = RUN_TYPE_DIRECT_RETRY if (saw_direct_retry and not saw_fresh_pending) else RUN_TYPE_DIRECT_PUSH
		run_log_name = None
		if record_run_log and (claimed_total > 0 or reclaimed > 0):
			failed_total = spilled_total + retried_total + permanent_failed_total
			if failed_total == 0 and split_events_total == 0:
				run_status = "Success"
			elif synced_total > 0:
				run_status = "Partial"
			else:
				run_status = "Failed"

			msg = (
				f"reclaimed={reclaimed}; claimed={claimed_total}; synced={synced_total}; "
				f"spilled_to_outbox={spilled_total}; retried={retried_total}; "
				f"permanent_failed={permanent_failed_total}; split_413={split_events_total}; "
				f"fenced={fenced_total}; effective_batch_size={effective_batch_size}; "
				f"watermarks_advanced={watermarks_advanced}"
			)
			if last_failure_note:
				msg = f"{msg}; last_error={last_failure_note}"

			run_log_name = record_branch_run_log(
				run_type=run_type,
				branch_id=cfg.branch_id,
				status=run_status,
				started_at=ref_now,
				duration_ms=duration_ms,
				records_fetched=claimed_total,
				records_synced=synced_total,
				records_failed=failed_total,
				message=msg,
				secrets_to_mask=secrets_to_mask,
			)
			frappe.db.commit()

		return {
			"status": "OK",
			"run_type": run_type,
			"branch_id": cfg.branch_id,
			"fallback_enabled": fallback_enabled,
			"reclaimed": reclaimed,
			"claimed": claimed_total,
			"synced": synced_total,
			"spilled_to_outbox": spilled_total,
			"retried": retried_total,
			"permanent_failed": permanent_failed_total,
			"split_events": split_events_total,
			"fenced_conflicts": fenced_total,
			"batches_sent": batches_sent,
			"effective_batch_size": effective_batch_size,
			"watermarks_advanced": watermarks_advanced,
			"duration_ms": duration_ms,
			"run_log": run_log_name,
		}


# ----------------------------------------------------------------------
# Auditable System Manager Escape Hatch: Spill Direct Failed -> Outbox
# ----------------------------------------------------------------------
def spill_failed_direct_punches_to_outbox(
	punch_uids: list[str] | None = None,
	*,
	limit: int = 100,
	note: str = "Manual spill of Direct Push Failed punches to Attendance Sync Outbox",
) -> dict[str, Any]:
	"""Safely move ``Direct Push Failed`` local punches into ``Attendance Sync Outbox``.

	Enforces System Manager RBAC and ``Local Branch`` role, locks rows with ``FOR UPDATE``,
	rejects ``Synced to Cloud``, ``Pending``, ``Direct Pushing``, and ``Queued for Cloud``
	rows, preserves immutable evidence, and records an auditable ``Attendance Sync Run Log``.
	"""
	actor = assert_system_manager("Direct Push Failed recovery spill")
	config = assert_local_branch_config(require_enabled=False)

	bounded_limit = max(1, min(MAX_DEAD_LETTER_RECOVERY_LIMIT, cint(limit or 100)))
	ref_now = normalize_punch_time(now_datetime())
	branch_id = (getattr(config, "branch_id", "") or "").strip()

	if punch_uids is not None:
		clean_uids = [str(u).strip() for u in punch_uids if str(u).strip()]
		if not clean_uids or len(clean_uids) > MAX_DEAD_LETTER_RECOVERY_LIMIT:
			frappe.throw(
				_("punch_uids must contain between 1 and {0} Punch UIDs.").format(MAX_DEAD_LETTER_RECOVERY_LIMIT)
			)
		placeholders = ", ".join(["%s"] * len(clean_uids))
		locked_rows = frappe.db.sql(
			f"""
			SELECT `name`, `punch_uid`, `device`, `device_serial_number`, `branch_id`,
			       `device_user_id`, `punch_time`, `punch_state_code`, `verify_type_code`,
			       `source_channel`, `status`, `raw_payload`
			FROM `tabBiometric Punch Log`
			WHERE `name` IN ({placeholders})
			FOR UPDATE
			""",
			tuple(clean_uids),
			as_dict=True,
		)
	else:
		params: list[Any] = [PUNCH_STATUS_DIRECT_FAILED]
		branch_clause = ""
		if branch_id:
			branch_clause = "AND `branch_id` = %s"
			params.append(branch_id)
		params.append(bounded_limit)
		locked_rows = frappe.db.sql(
			f"""
			SELECT `name`, `punch_uid`, `device`, `device_serial_number`, `branch_id`,
			       `device_user_id`, `punch_time`, `punch_state_code`, `verify_type_code`,
			       `source_channel`, `status`, `raw_payload`
			FROM `tabBiometric Punch Log`
			WHERE `status` = %s
			  {branch_clause}
			ORDER BY `punch_time` ASC, `creation` ASC
			LIMIT %s
			FOR UPDATE
			""",
			tuple(params),
			as_dict=True,
		)

	spilled: list[str] = []
	skipped: list[dict[str, str]] = []

	for row in locked_rows:
		uid = row["name"]
		st = row.get("status")
		if st != PUNCH_STATUS_DIRECT_FAILED:
			skipped.append({"punch_uid": uid, "reason": f"STATUS_NOT_SPILLABLE:{st}"})
			continue

		res = enqueue_punch_to_outbox(
			row,
			delivery_origin=DELIVERY_ORIGIN_DIRECT_FALLBACK,
			branch_id=branch_id or row.get("branch_id"),
			actor=actor,
			reason=redact_sensitive_text(note, max_length=250),
			now_dt=ref_now,
		)
		if res.get("status") in ("ENQUEUED", "ALREADY_EXISTS"):
			spilled.append(uid)
		else:
			skipped.append({"punch_uid": uid, "reason": res.get("error_message") or "ENQUEUE_ERROR"})

	run_log_name = None
	if spilled:
		run_log_name = record_branch_run_log(
			run_type=RUN_TYPE_DIRECT_RETRY,
			branch_id=branch_id,
			status="Success",
			started_at=ref_now,
			duration_ms=0,
			records_fetched=len(locked_rows),
			records_synced=len(spilled),
			records_failed=len(skipped),
			message=f"MANUAL_SPILL_TO_OUTBOX by {actor}: spilled={len(spilled)}; note={note}",
		)

	return {
		"status": "OK",
		"actor": actor,
		"spilled_count": len(spilled),
		"spilled_punch_uids": spilled,
		"skipped": skipped,
		"run_log": run_log_name,
	}


# ----------------------------------------------------------------------
# Mode-Aware Local Branch Delivery Cycle (Handles Direct <-> Outbox Switching)
# ----------------------------------------------------------------------
def run_branch_delivery_cycle(
	*,
	batch_size: int | None = None,
	max_batches: int = DEFAULT_MAX_BATCHES_PER_RUN,
	time_budget_seconds: float = DEFAULT_WORKER_TIME_BUDGET_SECONDS,
	transport_config: TransportConfig | None = None,
	reference_now: datetime | None = None,
	session: Any = None,
	clock_fn: Callable[[], float] | None = None,
	nonce_fn: Callable[[], str] | None = None,
	rand_fn: Callable[[], float] | None = None,
	http_sender: Callable[..., Any] | None = None,
	record_run_log: bool = True,
	refresh_local_watermarks: bool = True,
	max_compressed_bytes: int = MAX_COMPRESSED_BODY_BYTES,
	max_decompressed_bytes: int = MAX_DECOMPRESSED_BODY_BYTES,
) -> dict[str, Any]:
	"""Execute one mode-aware Local Branch delivery cycle with zero-loss mode switching.

	- **Mode A (``Direct to Cloud (Immediate Push)``):**
	  1. Runs ``push_pending_punches_direct()`` for newly staged / retrying punches.
	  2. ALWAYS runs ``sync_outbox_to_cloud(enqueue_pending=False)`` to drain pre-switch
	     Outbox backlogs and any newly spilled ``Direct Push Fallback`` rows.
	- **Mode B (``Local Queue -> Sync to Cloud (Async Outbox)``):**
	  1. Reclaims any stale ``Direct Pushing`` rows left over from a prior Mode A switch.
	  2. Runs ``sync_outbox_to_cloud(enqueue_pending=True)`` to enqueue ``Pending`` and
	     orphaned ``Direct Push Failed`` rows into Outbox and drain batches to Cloud HQ.
	"""
	config = assert_local_branch_config(require_enabled=False)
	if not cint(getattr(config, "enabled", 0)):
		return {
			"status": "Skipped",
			"reason": "SYNC_DISABLED",
			"delivery_mode": getattr(config, "delivery_mode", None),
			"direct_result": None,
			"outbox_result": None,
		}

	delivery_mode = (getattr(config, "delivery_mode", "") or DELIVERY_MODE_OUTBOX).strip()
	ref_now = normalize_punch_time(reference_now or now_datetime())
	branch_id = (getattr(config, "branch_id", "") or "").strip()

	if delivery_mode == DELIVERY_MODE_DIRECT:
		direct_res = push_pending_punches_direct(
			batch_size=batch_size,
			max_batches=max_batches,
			time_budget_seconds=time_budget_seconds,
			transport_config=transport_config,
			reference_now=ref_now,
			session=session,
			clock_fn=clock_fn,
			nonce_fn=nonce_fn,
			rand_fn=rand_fn,
			http_sender=http_sender,
			record_run_log=record_run_log,
			refresh_local_watermarks=refresh_local_watermarks,
			max_compressed_bytes=max_compressed_bytes,
			max_decompressed_bytes=max_decompressed_bytes,
		)
		# Always drain pre-switch Outbox backlog and newly spilled Direct Push Fallback rows!
		outbox_res = sync_outbox_to_cloud(
			batch_size=batch_size,
			max_batches=max_batches,
			time_budget_seconds=time_budget_seconds,
			enqueue_pending=False,
			transport_config=transport_config,
			reference_now=ref_now,
			session=session,
			clock_fn=clock_fn,
			nonce_fn=nonce_fn,
			rand_fn=rand_fn,
			http_sender=http_sender,
			record_run_log=record_run_log,
			refresh_local_watermarks=refresh_local_watermarks,
			max_compressed_bytes=max_compressed_bytes,
			max_decompressed_bytes=max_decompressed_bytes,
		)
		return {
			"status": "OK",
			"delivery_mode": delivery_mode,
			"direct_result": direct_res,
			"outbox_result": outbox_res,
		}

	# Mode B: reclaim any stale Direct Pushing rows left from a Mode A -> Mode B switch first.
	stale_sec = max(
		MIN_STALE_DIRECT_SECONDS,
		cint(getattr(config, "http_timeout_seconds", 30) or 30) + 60,
	)
	reclaimed_direct = reclaim_stale_direct_pushing(
		stale_seconds=stale_sec,
		branch_id=branch_id,
		reference_now=ref_now,
	)
	outbox_res = sync_outbox_to_cloud(
		batch_size=batch_size,
		max_batches=max_batches,
		time_budget_seconds=time_budget_seconds,
		enqueue_pending=True,
		transport_config=transport_config,
		reference_now=ref_now,
		session=session,
		clock_fn=clock_fn,
		nonce_fn=nonce_fn,
		rand_fn=rand_fn,
		http_sender=http_sender,
		record_run_log=record_run_log,
		refresh_local_watermarks=refresh_local_watermarks,
		max_compressed_bytes=max_compressed_bytes,
		max_decompressed_bytes=max_decompressed_bytes,
	)
	return {
		"status": "OK",
		"delivery_mode": delivery_mode,
		"reclaimed_stale_direct": reclaimed_direct,
		"direct_result": None,
		"outbox_result": outbox_res,
	}
