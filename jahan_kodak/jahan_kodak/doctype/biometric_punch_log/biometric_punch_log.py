# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from jahan_kodak.biometric.constants import (
	IMMUTABLE_PUNCH_EVIDENCE_FIELDS,
	compute_punch_uid,
	format_punch_time,
	normalize_punch_time,
)


class BiometricPunchLog(Document):
	def before_validate(self):
		if self.device_serial_number:
			self.device_serial_number = self.device_serial_number.strip()
		if self.branch_id:
			self.branch_id = self.branch_id.strip()
		if self.device_user_id is not None:
			self.device_user_id = str(self.device_user_id).strip()
		if self.punch_time:
			self.punch_time = normalize_punch_time(self.punch_time)
		if not self.punch_uid and self.device_serial_number and self.device_user_id and self.punch_time:
			self.punch_uid = compute_punch_uid(
				self.device_serial_number,
				self.device_user_id,
				self.punch_time,
			)

	def validate(self):
		expected_uid = compute_punch_uid(
			self.device_serial_number,
			self.device_user_id,
			self.punch_time,
		)
		if self.punch_uid != expected_uid:
			frappe.throw(
				_("Punch UID '{0}' does not match deterministic hash '{1}' for the punch evidence.").format(
					self.punch_uid, expected_uid
				)
			)

		self._validate_processing_history_json(self.processing_history)

		if not self.is_new():
			self._enforce_immutability_and_append_only_history()

	def _validate_processing_history_json(self, raw_value: str | None) -> list:
		if not raw_value:
			return []
		try:
			parsed = json.loads(raw_value)
		except Exception:
			frappe.throw(_("Processing History must be valid JSON."))
		if not isinstance(parsed, list):
			frappe.throw(_("Processing History must be a JSON array."))
		return parsed

	def _enforce_immutability_and_append_only_history(self):
		before = self.get_doc_before_save()
		if not before:
			before = frappe.db.get_value(
				"Biometric Punch Log",
				self.name,
				[*IMMUTABLE_PUNCH_EVIDENCE_FIELDS, "processing_history"],
				as_dict=True,
			)
		if not before:
			return

		for field in IMMUTABLE_PUNCH_EVIDENCE_FIELDS:
			old_val = before.get(field)
			new_val = self.get(field)
			if field == "punch_time":
				old_norm = format_punch_time(normalize_punch_time(old_val)) if old_val else ""
				new_norm = format_punch_time(normalize_punch_time(new_val)) if new_val else ""
				if old_norm != new_norm:
					frappe.throw(_("Original biometric evidence field '{0}' is immutable.").format(field))
			elif field in ("punch_state_code", "verify_type_code"):
				if cint(old_val) != cint(new_val):
					frappe.throw(_("Original biometric evidence field '{0}' is immutable.").format(field))
			else:
				if (old_val or "") != (new_val or ""):
					frappe.throw(_("Original biometric evidence field '{0}' is immutable.").format(field))

		old_history = self._validate_processing_history_json(before.get("processing_history"))
		new_history = self._validate_processing_history_json(self.processing_history)
		if len(new_history) < len(old_history) or new_history[: len(old_history)] != old_history:
			frappe.throw(_("Processing History is append-only; prior audit entries cannot be modified or removed."))


def on_doctype_update():
	frappe.db.add_index(
		"Biometric Punch Log",
		["device_serial_number", "device_user_id", "punch_time"],
		index_name="idx_bio_punch_device_user_time",
	)
	frappe.db.add_index(
		"Biometric Punch Log",
		["status", "punch_time"],
		index_name="idx_bio_punch_status_time",
	)
	frappe.db.add_index(
		"Biometric Punch Log",
		["employee", "status", "punch_time"],
		index_name="idx_bio_punch_emp_status_time",
	)
	frappe.db.add_index(
		"Biometric Punch Log",
		["branch_id", "status", "punch_time"],
		index_name="idx_bio_punch_branch_status_time",
	)
