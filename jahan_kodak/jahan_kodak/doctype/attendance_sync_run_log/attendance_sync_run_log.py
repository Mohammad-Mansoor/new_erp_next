# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime


class AttendanceSyncRunLog(Document):
	def before_validate(self):
		if not self.started_at:
			self.started_at = now_datetime()
		if self.branch_id:
			self.branch_id = self.branch_id.strip()


def on_doctype_update():
	frappe.db.add_index(
		"Attendance Sync Run Log",
		["run_type", "started_at"],
		index_name="idx_att_run_type_started",
	)
	frappe.db.add_index(
		"Attendance Sync Run Log",
		["branch_id", "started_at"],
		index_name="idx_att_run_branch_started",
	)
