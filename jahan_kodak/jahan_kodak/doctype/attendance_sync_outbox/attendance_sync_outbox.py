# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe.model.document import Document

from jahan_kodak.biometric.constants import normalize_punch_time


class AttendanceSyncOutbox(Document):
	def before_validate(self):
		if self.event_id:
			self.event_id = self.event_id.strip()
		if self.branch_id:
			self.branch_id = self.branch_id.strip()
		if self.device_serial_number:
			self.device_serial_number = self.device_serial_number.strip()
		if self.punch_time:
			self.punch_time = normalize_punch_time(self.punch_time)


def on_doctype_update():
	frappe.db.add_index(
		"Attendance Sync Outbox",
		["status", "next_retry_at", "punch_time"],
		index_name="idx_att_outbox_status_retry",
	)
	frappe.db.add_index(
		"Attendance Sync Outbox",
		["device_serial_number", "status", "punch_time"],
		index_name="idx_att_outbox_device_status",
	)
	frappe.db.add_index(
		"Attendance Sync Outbox",
		["status", "lease_expires_at"],
		index_name="idx_att_outbox_lease",
	)
