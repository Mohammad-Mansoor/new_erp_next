# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from jahan_kodak.biometric.constants import normalize_punch_time


class AttendanceSyncInbox(Document):
	def before_validate(self):
		if self.event_id:
			self.event_id = self.event_id.strip()
		if self.branch_id:
			self.branch_id = self.branch_id.strip()
		if self.device_serial_number:
			self.device_serial_number = self.device_serial_number.strip()
		if self.punch_time:
			self.punch_time = normalize_punch_time(self.punch_time)
		if not self.received_at:
			self.received_at = now_datetime()


def on_doctype_update():
	frappe.db.add_index(
		"Attendance Sync Inbox",
		["branch_id", "status", "punch_time"],
		index_name="idx_att_inbox_branch_status_time",
	)
	frappe.db.add_index(
		"Attendance Sync Inbox",
		["status", "next_retry_at"],
		index_name="idx_att_inbox_status_retry",
	)
	frappe.db.add_index(
		"Attendance Sync Inbox",
		["status", "lease_expires_at"],
		index_name="idx_att_inbox_lease",
	)
