import frappe
from frappe import _


def _get_warehouse_error_cls():
    try:
        from jk_sync.sync.validators import MultiWarehouseNotAllowedError
        return MultiWarehouseNotAllowedError
    except ImportError:
        return frappe.ValidationError


def create_replacement_invoice(original_invoice, new_items, current_pos_profile=None):
    """
    Creates and returns a draft POS Invoice for the replacement items.
    """
    if not new_items:
        return None
        
    new_doc = frappe.new_doc("POS Invoice")
    
    # Inherit context from the original invoice to ensure POS consistency
    new_doc.customer = original_invoice.customer
    new_doc.company = original_invoice.company
    new_doc.pos_profile = current_pos_profile or original_invoice.pos_profile
    new_doc.currency = original_invoice.currency
    new_doc.selling_price_list = original_invoice.selling_price_list
    new_doc.is_pos = 1
    new_doc.update_billed_amount_in_delivery_note = True
    new_doc.set_posting_time = 1

    profile_warehouse = (
        frappe.db.get_value("POS Profile", new_doc.pos_profile, "warehouse")
        if new_doc.pos_profile
        else None
    )
    if profile_warehouse:
        new_doc.set_warehouse = profile_warehouse
    
    for req_item in new_items:
        # Standard Frappe row initialization
        row = new_doc.append("items", {})
        row.item_code = req_item.get("item_code")
        row.qty = float(req_item.get("qty", 0))
        
        # Phase 1D Option 2A: enforce single-warehouse POS Profile authority on replacement items.
        # Reject any caller-supplied target_warehouse or cross-warehouse override.
        if req_item.get("target_warehouse"):
            frappe.throw(
                _("Target Warehouse {0} is not allowed on POS Exchange replacement items.").format(
                    frappe.bold(req_item.get("target_warehouse"))
                ),
                exc=_get_warehouse_error_cls(),
            )

        req_warehouse = (req_item.get("warehouse") or "").strip()
        if req_warehouse and profile_warehouse and req_warehouse != profile_warehouse:
            frappe.throw(
                _(
                    "Replacement item {0}: Warehouse {1} does not match POS Profile {2} warehouse {3}."
                ).format(
                    frappe.bold(row.item_code or ""),
                    frappe.bold(req_warehouse),
                    frappe.bold(new_doc.pos_profile),
                    frappe.bold(profile_warehouse),
                ),
                exc=_get_warehouse_error_cls(),
            )

        if profile_warehouse:
            row.warehouse = profile_warehouse
        elif req_warehouse:
            row.warehouse = req_warehouse

        if req_item.get("serial_no"):
            row.serial_no = req_item.get("serial_no")
        if req_item.get("batch_no"):
            row.batch_no = req_item.get("batch_no")
            
    # Trigger standard ERPNext authoritative calculations
    # This fetches prices, taxes, pricing rules, and sets standard defaults
    new_doc.set_missing_values()
    new_doc.calculate_taxes_and_totals()
    
    return new_doc
