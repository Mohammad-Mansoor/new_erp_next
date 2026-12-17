from __future__ import annotations

from typing import Any

import frappe


def get_warehouse_branch(warehouse: str | None) -> str | None:
	"""Return the ``Branch`` DocType linked on ``Warehouse.branch``, or ``None``."""
	if not warehouse or not frappe.db.has_column("Warehouse", "branch"):
		return None
	branch = frappe.get_cached_value("Warehouse", warehouse, "branch")
	return (branch or "").strip() or None


def get_pos_profile_branch(pos_profile: str | None) -> str | None:
	"""Return the ``Branch`` DocType linked on ``POS Profile.branch``, or ``None``."""
	if not pos_profile or not frappe.db.has_column("POS Profile", "branch"):
		return None
	branch = frappe.get_cached_value("POS Profile", pos_profile, "branch")
	return (branch or "").strip() or None


def get_account_branch(account: str | None) -> str | None:
	"""Return the ``Branch`` DocType linked on ``Account.custom_branch``, or ``None``."""
	if not account or not frappe.db.has_column("Account", "custom_branch"):
		return None
	branch = frappe.get_cached_value("Account", account, "custom_branch")
	return (branch or "").strip() or None


def _propagate_branch_to_items(doc: Any, branch: str | None, *, warehouse_field: str = "warehouse") -> None:
	"""Fill blank ``branch`` on child ``items`` rows using item warehouse branch or header ``branch``."""
	for item in doc.get("items") or []:
		if item.get("branch"):
			continue
		wh_branch = get_warehouse_branch(item.get(warehouse_field)) if warehouse_field else None
		resolved = wh_branch or branch
		if resolved and hasattr(item, "branch"):
			item.branch = resolved


def _infer_single_warehouse_branch(doc: Any, warehouse_fields: tuple[str, ...]) -> str | None:
	"""Infer a ``Branch`` from document/item warehouses only if all resolved warehouses agree."""
	found: set[str] = set()

	for fieldname in warehouse_fields:
		wh = doc.get(fieldname)
		if wh:
			b = get_warehouse_branch(wh)
			if b:
				found.add(b)

	for item in doc.get("items") or []:
		for fieldname in ("warehouse", "s_warehouse", "t_warehouse"):
			wh = item.get(fieldname)
			if wh:
				b = get_warehouse_branch(wh)
				if b:
					found.add(b)

	if len(found) == 1:
		return next(iter(found))
	return None


def set_pos_invoice_branch(doc: Any, method: str | None = None) -> None:
	"""Auto-populate ``POS Invoice.branch`` and blank item ``branch`` from ``POS Profile.branch``.

	Core ERPNext ``POSInvoice.set_pos_fields()`` omits custom accounting dimensions; this hook
	ensures every POS Invoice carries its ``Branch`` DocType both locally and when synced to
	Cloud via ``jk_sync`` (which serializes ``doc.as_dict()``).
	"""
	if not frappe.db.has_column("POS Invoice", "branch"):
		return

	branch = (doc.get("branch") or "").strip() or None
	if not branch and doc.get("pos_profile"):
		branch = get_pos_profile_branch(doc.get("pos_profile"))
		if branch:
			doc.branch = branch

	if not branch:
		branch = _infer_single_warehouse_branch(doc, ("set_warehouse",))
		if branch:
			doc.branch = branch

	if branch:
		_propagate_branch_to_items(doc, branch, warehouse_field="warehouse")


def set_sales_invoice_branch(doc: Any, method: str | None = None) -> None:
	"""Defensive branch propagation on ``Sales Invoice`` (POS and standard sales).

	Never overwrites an explicitly chosen ``branch``. Falls back to ``POS Profile.branch``
	for POS invoices and unambiguous ``Warehouse.branch`` for stock-updating invoices.
	"""
	if not frappe.db.has_column("Sales Invoice", "branch"):
		return

	branch = (doc.get("branch") or "").strip() or None
	if not branch and doc.get("is_pos") and doc.get("pos_profile"):
		branch = get_pos_profile_branch(doc.get("pos_profile"))
		if branch:
			doc.branch = branch

	if not branch:
		branch = _infer_single_warehouse_branch(doc, ("set_warehouse",))
		if branch:
			doc.branch = branch

	_propagate_branch_to_items(doc, branch, warehouse_field="warehouse")


def set_warehouse_inferred_branch(doc: Any, method: str | None = None) -> None:
	"""Auto-populate blank ``branch`` on Buying/Stock vouchers from ``Warehouse.branch``.

	Applies to ``Purchase Receipt``, ``Purchase Invoice``, ``Delivery Note``, and
	``Stock Reconciliation``. Never overwrites an explicit user selection.
	"""
	if not frappe.db.has_column(doc.doctype, "branch"):
		return

	branch = (doc.get("branch") or "").strip() or None
	if not branch:
		branch = _infer_single_warehouse_branch(doc, ("set_warehouse",))
		if branch:
			doc.branch = branch

	if doc.doctype != "Stock Reconciliation":
		_propagate_branch_to_items(doc, branch, warehouse_field="warehouse")
