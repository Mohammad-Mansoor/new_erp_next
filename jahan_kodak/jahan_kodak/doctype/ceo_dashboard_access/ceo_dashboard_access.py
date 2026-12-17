from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document


class CEODashboardAccess(Document):
	def validate(self):
		seen: set[tuple[str, str, str]] = set()
		for row in self.get("tab_permissions") or []:
			if row.assign_by == "Role":
				if not row.role:
					frappe.throw(_("Row #{0}: Please select a Role.").format(row.idx))
				row.user = None
				key = (row.tab, "Role", row.role)
			else:
				if not row.user:
					frappe.throw(_("Row #{0}: Please select a User.").format(row.idx))
				row.role = None
				key = (row.tab, "User", row.user)

			if key in seen:
				frappe.throw(
					_("Row #{0}: Duplicate tab access rule for {1} ({2}: {3}).").format(
						row.idx, row.tab, row.assign_by, key[2]
					)
				)
			seen.add(key)
