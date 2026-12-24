# Copyright (c) 2026, Jahan Kodak and contributors
# For license information, please see license.txt

from __future__ import annotations

import ipaddress

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from jahan_kodak.biometric.constants import VALID_PUNCH_DIRECTION_MODES


class BiometricDevice(Document):
	def validate(self):
		self.device_name = (self.device_name or "").strip()
		self.serial_number = (self.serial_number or "").strip()
		self.branch_id = (self.branch_id or "").strip()

		if not self.serial_number:
			frappe.throw(_("Serial Number is required."))
		if not self.branch_id:
			frappe.throw(_("Branch ID is required."))

		self._validate_ip_address()
		self._validate_numeric_settings()
		self._validate_pin_range()
		self._validate_linked_shifts()

		if self.punch_direction_mode not in VALID_PUNCH_DIRECTION_MODES:
			frappe.throw(_("Invalid Punch Direction Mode: {0}").format(self.punch_direction_mode))

	def _validate_ip_address(self):
		raw_ip = (self.ip_address or "").strip()
		if not raw_ip:
			frappe.throw(_("IP Address is required."))
		try:
			parsed = ipaddress.ip_address(raw_ip)
		except ValueError:
			frappe.throw(
				_("Invalid IP Address '{0}'. Enter a valid IPv4 or IPv6 address (no hostnames or extra characters).").format(
					raw_ip
				)
			)
		self.ip_address = str(parsed)

	def _validate_numeric_settings(self):
		port = cint(self.port)
		if port < 1 or port > 65535:
			frappe.throw(_("Port must be between 1 and 65535."))

		comm_key = cint(self.comm_key)
		if comm_key < 0 or comm_key > 999999:
			frappe.throw(_("Comm Key must be between 0 and 999999."))

		timeout = cint(self.socket_timeout_seconds)
		if timeout < 5 or timeout > 120:
			frappe.throw(_("Socket Timeout (Seconds) must be between 5 and 120."))

		interval = cint(self.poll_interval_minutes)
		if interval < 1 or interval > 60:
			frappe.throw(_("Poll Interval (Minutes) must be between 1 and 60."))

		debounce = cint(self.debounce_minutes)
		if debounce < 0 or debounce > 60:
			frappe.throw(_("Debounce Minutes Override must be between 0 and 60."))

	def _validate_pin_range(self):
		start = cint(self.pin_range_start)
		end = cint(self.pin_range_end)
		if start or end:
			if start <= 0 or end <= 0:
				frappe.throw(_("Both Branch PIN Range Start and End must be positive integers."))
			if start > end:
				frappe.throw(_("Branch PIN Range Start cannot be greater than Branch PIN Range End."))

	def _validate_linked_shifts(self):
		seen: set[str] = set()
		for row in self.linked_shifts or []:
			if row.shift_type in seen:
				frappe.throw(_("Duplicate Shift Type '{0}' in Linked Shifts.").format(row.shift_type))
			if row.shift_type:
				seen.add(row.shift_type)


def on_doctype_update():
	frappe.db.add_index("Biometric Device", ["branch_id", "enabled"], index_name="idx_bio_dev_branch_enabled")
