from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.doctype.payment_entry.payment_entry import PaymentEntry
from erpnext.accounts.general_ledger import process_gl_map
from erpnext.stock import get_warehouse_account_map
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry

from jahan_kodak.branch_accounting.doc_events import (
	get_account_branch,
	get_warehouse_branch,
)

TRANSFER_PURPOSES = (
	"Material Transfer",
	"Send to Warehouse",
	"Receive at Warehouse",
	"Material Transfer for Manufacture",
)


class BranchAwareStockEntry(StockEntry):
	"""Extends ``StockEntry`` so inter-branch transfers post balanced branch GL entries.

	When a stock transfer moves goods between warehouses belonging to different ``Branch``
	records, each stock leg is stamped with its own warehouse's ``Branch`` (while cancelling
	``Stock Adjustment`` so neither branch's P&L is distorted). ERPNext's native
	``make_acc_dimensions_offsetting_entry()`` then posts balanced ``Inter-Branch Clearing``
	entries automatically on both branches.
	"""

	def before_validate(self):
		super().before_validate()
		self._infer_single_branch_from_warehouses()

	def _infer_single_branch_from_warehouses(self) -> None:
		if not frappe.db.has_column("Stock Entry", "branch"):
			return
		if self.get("branch"):
			return

		branches: set[str] = set()
		for wh in (self.get("from_warehouse"), self.get("to_warehouse")):
			b = get_warehouse_branch(wh)
			if b:
				branches.add(b)
		for row in self.get("items") or []:
			for wh in (row.get("s_warehouse"), row.get("t_warehouse")):
				b = get_warehouse_branch(wh)
				if b:
					branches.add(b)

		if len(branches) == 1:
			only_branch = next(iter(branches))
			self.branch = only_branch
			for row in self.get("items") or []:
				if not row.get("branch") and hasattr(row, "branch"):
					row.branch = only_branch

	def _get_inter_branch_row_map(self) -> dict[str, tuple[str | None, str | None]]:
		"""Return ``{item_row.name: (s_branch, t_branch)}`` for rows crossing branches."""
		if self.purpose not in TRANSFER_PURPOSES:
			return {}
		if "branch" not in get_accounting_dimensions():
			return {}
		if not frappe.db.has_column("Warehouse", "branch"):
			return {}

		inter_branch: dict[str, tuple[str | None, str | None]] = {}
		for row in self.get("items") or []:
			s_wh = row.get("s_warehouse")
			t_wh = row.get("t_warehouse")
			if not s_wh or not t_wh:
				continue
			s_branch = get_warehouse_branch(s_wh)
			t_branch = get_warehouse_branch(t_wh)
			if s_branch != t_branch:
				inter_branch[row.name] = (s_branch, t_branch)
		return inter_branch

	def get_gl_entries(self, warehouse_account=None):
		inter_branch_rows = self._get_inter_branch_row_map()
		if not inter_branch_rows:
			return super().get_gl_entries(warehouse_account)

		if not warehouse_account:
			warehouse_account = get_warehouse_account_map(self.company)

		sle_map = self.get_stock_ledger_details()
		voucher_details = self.get_voucher_details(None, None, sle_map)
		precision = self.get_debit_field_precision()

		gl_list = []
		warehouse_with_no_account: list[str] = []

		for item_row in voucher_details:
			sle_list = sle_map.get(item_row.name) or []
			if not sle_list:
				continue

			if item_row.name not in inter_branch_rows:
				# Standard single-branch StockController GL logic for non-crossing rows
				for sle in sle_list:
					if warehouse_account.get(sle.warehouse):
						self.check_expense_account(item_row)
						expense_account = item_row.expense_account
						gl_list.append(
							self.get_gl_dict(
								{
									"account": warehouse_account[sle.warehouse]["account"],
									"against": expense_account,
									"cost_center": item_row.cost_center,
									"project": sle.get("project") or item_row.project or self.get("project"),
									"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
									"debit": flt(sle.stock_value_difference, precision),
									"is_opening": item_row.get("is_opening") or self.get("is_opening") or "No",
								},
								warehouse_account[sle.warehouse]["account_currency"],
								item=item_row,
							)
						)
						gl_list.append(
							self.get_gl_dict(
								{
									"account": expense_account,
									"against": warehouse_account[sle.warehouse]["account"],
									"cost_center": item_row.cost_center,
									"project": sle.get("project") or item_row.project or self.get("project"),
									"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
									"debit": -1 * flt(sle.stock_value_difference, precision),
									"is_opening": item_row.get("is_opening") or self.get("is_opening") or "No",
								},
								item=item_row,
							)
						)
					elif sle.warehouse not in warehouse_with_no_account:
						warehouse_with_no_account.append(sle.warehouse)
				continue

			# Inter-branch transfer row: attribute each warehouse's stock asset leg to its own Branch
			s_wh = item_row.s_warehouse
			t_wh = item_row.t_warehouse
			s_branch, t_branch = inter_branch_rows[item_row.name]

			if not warehouse_account.get(s_wh):
				if s_wh not in warehouse_with_no_account:
					warehouse_with_no_account.append(s_wh)
				continue
			if not warehouse_account.get(t_wh):
				if t_wh not in warehouse_with_no_account:
					warehouse_with_no_account.append(t_wh)
				continue

			self.check_expense_account(item_row)

			s_val = sum(flt(sle.stock_value_difference, precision) for sle in sle_list if sle.warehouse == s_wh)
			t_val = sum(flt(sle.stock_value_difference, precision) for sle in sle_list if sle.warehouse == t_wh)

			s_acc = warehouse_account[s_wh]["account"]
			t_acc = warehouse_account[t_wh]["account"]
			is_opening = item_row.get("is_opening") or self.get("is_opening") or "No"
			project = item_row.project or self.get("project")
			remarks = self.get("remarks") or _("Accounting Entry for Stock")

			if flt(s_val, precision):
				gl_list.append(
					self.get_gl_dict(
						{
							"account": s_acc,
							"against": t_acc,
							"cost_center": item_row.cost_center,
							"project": project,
							"remarks": remarks,
							"debit": flt(s_val, precision),
							"is_opening": is_opening,
							"branch": s_branch,
						},
						warehouse_account[s_wh]["account_currency"],
						item=item_row,
					)
				)

			if flt(t_val, precision):
				gl_list.append(
					self.get_gl_dict(
						{
							"account": t_acc,
							"against": s_acc,
							"cost_center": item_row.cost_center,
							"project": project,
							"remarks": remarks,
							"debit": flt(t_val, precision),
							"is_opening": is_opening,
							"branch": t_branch,
						},
						warehouse_account[t_wh]["account_currency"],
						item=item_row,
					)
				)

			# Any valuation difference (e.g., capitalized additional costs) hits expense_account on target branch
			net_diff = flt(s_val + t_val, precision)
			if flt(net_diff, precision):
				gl_list.append(
					self.get_gl_dict(
						{
							"account": item_row.expense_account,
							"against": t_acc,
							"cost_center": item_row.cost_center,
							"project": project,
							"remarks": remarks,
							"debit": -1 * net_diff,
							"is_opening": is_opening,
							"branch": t_branch,
						},
						item=item_row,
					)
				)

		if warehouse_with_no_account:
			for wh in warehouse_with_no_account:
				if frappe.get_cached_value("Warehouse", wh, "company"):
					frappe.throw(
						_(
							"Warehouse {0} is not linked to any account, please mention the account in the "
							"warehouse record or set default inventory account in company {1}."
						).format(wh, self.company)
					)

		# Append Stock Entry additional_costs entries (preserving standard ERPNext distribution)
		self._append_additional_cost_gl_entries(gl_list, inter_branch_rows)

		return process_gl_map(gl_list, from_repost=frappe.flags.through_repost_item_valuation)

	def _append_additional_cost_gl_entries(
		self,
		gl_list: list[dict],
		inter_branch_rows: dict[str, tuple[str | None, str | None]],
	) -> None:
		if not self.get("additional_costs"):
			return

		total_basic_amount = sum(flt(t.basic_amount) for t in self.get("items") if t.t_warehouse)
		divide_based_on = total_basic_amount or sum(flt(item.qty) for item in self.get("items"))
		if not divide_based_on:
			return

		item_account_wise_additional_cost: dict[tuple[str, str], dict[str, dict[str, float]]] = {}
		for t in self.get("additional_costs"):
			for d in self.get("items"):
				if not d.t_warehouse:
					continue
				key = (d.item_code, d.name)
				item_account_wise_additional_cost.setdefault(key, {})
				item_account_wise_additional_cost[key].setdefault(
					t.expense_account, {"amount": 0.0, "base_amount": 0.0}
				)
				multiply_based_on = d.basic_amount if total_basic_amount else d.qty
				item_account_wise_additional_cost[key][t.expense_account]["amount"] += (
					flt(t.amount * multiply_based_on) / divide_based_on
				)
				item_account_wise_additional_cost[key][t.expense_account]["base_amount"] += (
					flt(t.base_amount * multiply_based_on) / divide_based_on
				)

		for d in self.get("items"):
			branch_override = inter_branch_rows[d.name][1] if d.name in inter_branch_rows else None
			for account, amount in item_account_wise_additional_cost.get((d.item_code, d.name), {}).items():
				if not amount or not flt(amount["base_amount"]):
					continue

				cr_args = {
					"account": account,
					"against": d.expense_account,
					"cost_center": d.cost_center,
					"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
					"credit_in_account_currency": flt(amount["amount"]),
					"credit": flt(amount["base_amount"]),
				}
				dr_args = {
					"account": d.expense_account,
					"against": account,
					"cost_center": d.cost_center,
					"remarks": self.get("remarks") or _("Accounting Entry for Stock"),
					"credit": -1 * flt(amount["base_amount"]),
				}
				if d.name in inter_branch_rows:
					cr_args["branch"] = branch_override
					dr_args["branch"] = branch_override

				gl_list.append(self.get_gl_dict(cr_args, item=d))
				gl_list.append(self.get_gl_dict(dr_args, item=d))


class BranchAwarePaymentEntry(PaymentEntry):
	"""Extends ``PaymentEntry`` so inter-branch ``Internal Transfer`` sweeps balance cleanly.

	When ``paid_from`` and ``paid_to`` are linked to distinct ``Branch`` values via
	``Account.custom_branch``, each bank/cash leg is stamped with its account's ``Branch``,
	triggering ERPNext's native ``Inter-Branch Clearing`` offsetting entry automatically.
	"""

	def add_bank_gl_entries(self, gl_entries):
		start_idx = len(gl_entries)
		super().add_bank_gl_entries(gl_entries)

		if self.payment_type != "Internal Transfer":
			return
		if "branch" not in get_accounting_dimensions():
			return

		from_branch = get_account_branch(self.paid_from)
		to_branch = get_account_branch(self.paid_to)
		if from_branch == to_branch:
			return

		for entry in gl_entries[start_idx:]:
			if entry.get("account") == self.paid_from and flt(entry.get("credit")) > 0:
				entry["branch"] = from_branch
			elif entry.get("account") == self.paid_to and flt(entry.get("debit")) > 0:
				entry["branch"] = to_branch
