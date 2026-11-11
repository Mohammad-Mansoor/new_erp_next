import frappe

def make_custom_variant_item_code(template_item_code, template_item_name, variant):
    """Overrides erpnext's standard make_variant_item_code to use our custom SKU format"""
    if variant.item_code:
        return

    group = "ITM"
    template = None
    if variant.variant_of:
        template = frappe.get_doc("Item", variant.variant_of)
        if template.item_group:
            group = frappe.db.get_value("Item Group", template.item_group, "name")[:3].upper()
            
    attr_abbrs = []
    if variant.get('attributes'):
        for attr in variant.attributes:
            is_included = False
            if template:
                for t_attr in template.attributes:
                    if t_attr.attribute == attr.attribute:
                        is_included = t_attr.get("custom_include_in_sku")
                        break
                        
            if is_included:
                val = frappe.db.get_value("Item Attribute Value", {"parent": attr.attribute, "attribute_value": attr.attribute_value}, "abbr")
                if not val:
                    val = str(attr.attribute_value)[:3].upper() if attr.attribute_value else "XXX"
                attr_abbrs.append(val)
                
    base_sku = f"{group}-" + "-".join(attr_abbrs) + "-" if attr_abbrs else f"{group}-"
    
    existing_items = frappe.db.get_all("Item", filters={"item_code": ("like", base_sku + "%")}, fields=["item_code"])
    
    max_num = 0
    for item in existing_items:
        code = item.item_code
        if code.startswith(base_sku):
            num_str = code[len(base_sku):]
            if num_str.isdigit():
                max_num = max(max_num, int(num_str))
                
    next_num = max_num + 1
    sku = f"{base_sku}{next_num:03d}"
    
    variant.item_code = sku
    variant.item_name = sku

def _patched_prepare_item_warehouse_map(self, item_warehouse_map, entry, group_by_key):
    from frappe.utils import flt

    qty_dict = item_warehouse_map[group_by_key]
    for field in self.inventory_dimensions:
        qty_dict[field] = entry.get(field)

    if (
        entry.voucher_type == "Stock Reconciliation"
        and not entry.get("is_adjustment_entry")
        and (not entry.batch_no or entry.serial_no or entry.serial_and_batch_bundle)
        and len(group_by_key) == 3
    ):
        if entry.serial_no and entry.voucher_detail_no in self.stock_reco_voucher_wise_count:
            qty_dict.opening_qty -= self.stock_reco_voucher_wise_count.get(entry.voucher_detail_no, 0)
            qty_dict.bal_qty = 0.0
            qty_diff = flt(entry.actual_qty)
            value_diff = flt(entry.stock_value_difference)
        else:
            qty_diff = flt(entry.qty_after_transaction) - flt(qty_dict.bal_qty)
            value_diff = flt(entry.stock_value) - flt(qty_dict.bal_val)
    else:
        qty_diff = flt(entry.actual_qty)
        value_diff = flt(entry.stock_value_difference)

    if entry.posting_date < self.from_date or entry.voucher_no in self.opening_vouchers.get(
        entry.voucher_type, []
    ):
        qty_dict.opening_qty += qty_diff
        qty_dict.opening_val += value_diff

    elif entry.posting_date >= self.from_date and entry.posting_date <= self.to_date:
        if flt(qty_diff, self.float_precision) >= 0:
            qty_dict.in_qty += qty_diff
        else:
            qty_dict.out_qty += abs(qty_diff)

        if flt(value_diff, self.float_precision) >= 0:
            qty_dict.in_val += value_diff
        else:
            qty_dict.out_val += abs(value_diff)

    qty_dict.val_rate = entry.valuation_rate
    qty_dict.bal_qty += qty_diff
    qty_dict.bal_val += value_diff


def apply_patch(*args, **kwargs):
    import erpnext.controllers.item_variant
    import erpnext.stock.doctype.item.item
    from erpnext.stock.report.stock_balance.stock_balance import StockBalanceReport

    erpnext.controllers.item_variant.make_variant_item_code = make_custom_variant_item_code
    erpnext.stock.doctype.item.item.make_variant_item_code = make_custom_variant_item_code
    StockBalanceReport.prepare_item_warehouse_map = _patched_prepare_item_warehouse_map

