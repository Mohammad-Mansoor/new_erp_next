# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime


class BackupVaultLog(Document):
	def before_validate(self):
		if not self.event_time:
			self.event_time = now_datetime()


def on_doctype_update():
	frappe.db.add_index(
		"Backup Vault Log",
		["event_time"],
		index_name="idx_backup_vault_log_event_time",
	)
	frappe.db.add_index(
		"Backup Vault Log",
		["action", "event_time"],
		index_name="idx_backup_vault_log_action_time",
	)
