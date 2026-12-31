# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

from frappe.model.document import Document
from frappe.utils import cint


class BackupVaultSettings(Document):
	def validate(self):
		self.session_timeout_minutes = min(max(cint(self.session_timeout_minutes) or 30, 5), 120)
		self.max_failed_attempts = min(max(cint(self.max_failed_attempts) or 5, 3), 20)
		self.lockout_minutes = min(max(cint(self.lockout_minutes) or 15, 5), 120)
		self.retention_count = min(max(cint(self.retention_count) or 3, 1), 10)
		self.min_free_space_mb = min(max(cint(self.min_free_space_mb) or 512, 128), 102400)
		if not cint(self.password_version):
			self.password_version = 1
