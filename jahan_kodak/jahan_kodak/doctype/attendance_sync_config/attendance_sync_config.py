# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from jahan_kodak.biometric.constants import (
	MAX_BATCH_EVENTS,
	SERVER_ROLE_BRANCH,
	SERVER_ROLE_CLOUD,
	VALID_DELIVERY_MODES,
	VALID_SERVER_ROLES,
)


class AttendanceSyncConfig(Document):
	def validate(self):
		if self.server_role not in VALID_SERVER_ROLES:
			frappe.throw(_("Invalid Server Role: {0}").format(self.server_role))

		if self.branch_id:
			self.branch_id = self.branch_id.strip()

		if self.api_key:
			self.api_key = self.api_key.strip()

		if self.cloud_url:
			cleaned_url = self.cloud_url.strip().rstrip("/")
			parsed = urlparse(cleaned_url)
			if parsed.scheme not in ("http", "https") or not parsed.netloc:
				frappe.throw(_("Cloud URL must be a valid http:// or https:// URL."))
			self.cloud_url = cleaned_url

		if self.delivery_mode and self.delivery_mode not in VALID_DELIVERY_MODES:
			frappe.throw(_("Invalid Delivery Mode: {0}").format(self.delivery_mode))

		self._validate_bounds()

		if cint(self.enabled) and self.server_role == SERVER_ROLE_BRANCH:
			missing = []
			if not self.branch:
				missing.append(_("Branch"))
			if not self.branch_id:
				missing.append(_("Branch ID (Cloud Branch Master)"))
			if not self.cloud_url:
				missing.append(_("Cloud URL"))
			if not self.api_key:
				missing.append(_("API Key"))
			if not self.get_password("api_secret", raise_exception=False):
				missing.append(_("API Secret"))
			if missing:
				frappe.throw(
					_("The following fields are required when Attendance Sync is enabled on a Local Branch: {0}").format(
						", ".join(missing)
					)
				)

		if self.server_role == SERVER_ROLE_CLOUD and not self.delivery_mode:
			self.delivery_mode = "Local Queue -> Sync to Cloud (Async Outbox)"

	def _validate_bounds(self):
		checks = [
			("batch_size", 1, MAX_BATCH_EVENTS, _("Batch Size")),
			("http_timeout_seconds", 5, 120, _("HTTP Timeout (Seconds)")),
			("max_retry_attempts", 1, 100, _("Max Retry Attempts")),
			("watermark_interval_minutes", 1, 60, _("Watermark Report Interval (Minutes)")),
			("default_debounce_minutes", 0, 60, _("Default Debounce Window (Minutes)")),
			("max_clock_skew_seconds", 10, 3600, _("Max Device Clock Skew (Seconds)")),
			("pull_safety_overlap_minutes", 0, 1440, _("Pull Safety Overlap (Minutes)")),
			("flash_capacity_warn_threshold", 1000, 200000, _("Device Flash Warning Threshold")),
			("stale_device_alert_minutes", 5, 1440, _("Stale Device Alert Threshold (Minutes)")),
			("hmac_replay_window_seconds", 30, 3600, _("HMAC Replay Window (Seconds)")),
			("log_retention_days", 7, 3650, _("Log Retention (Days)")),
		]
		for fieldname, low, high, label in checks:
			val = cint(self.get(fieldname))
			if val < low or val > high:
				frappe.throw(_("{0} must be between {1} and {2}.").format(label, low, high))
