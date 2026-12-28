import frappe
from frappe import _
import json

from .idempotency import check_idempotency
from .validators import (
    validate_original_invoice,
    calculate_remaining_returnable_qty,
    validate_return_request,
    validate_new_items,
    validate_payments
)
from .return_handler import create_return_invoice
from .sales_handler import create_replacement_invoice
from .calculator import calculate_exchange_difference
from .payment_handler import apply_settlement

def _build_exchange_context(payload, for_update=False):
    """
    Shared calculation/building logic.
    Builds the in-memory documents and calculates differences.
    """
    if isinstance(payload, str):
        payload = json.loads(payload)
        
    original_invoice_name = payload.get("original_invoice")
    return_items = payload.get("return_items", [])
    new_items = payload.get("new_items", [])
    current_pos_profile = payload.get("current_pos_profile")
    
    # 1. Validate original invoice
    original_invoice = validate_original_invoice(original_invoice_name, for_update=for_update)
    
    if not current_pos_profile:
        pos_profiles = frappe.get_all("POS Profile User", filters={"user": frappe.session.user, "default": 1}, pluck="parent")
        if pos_profiles:
            current_pos_profile = pos_profiles[0]
        else:
            pos_profiles = frappe.get_all("POS Profile User", filters={"user": frappe.session.user}, pluck="parent")
            if pos_profiles:
                current_pos_profile = pos_profiles[0]
            else:
                current_pos_profile = original_invoice.pos_profile
                
    # 2. Concurrency protection: Recalculate remaining quantities
    remaining_qty_map = calculate_remaining_returnable_qty(original_invoice)
    
    # 3. Validate return request against actual remaining quantities
    validate_return_request(original_invoice, return_items, remaining_qty_map)
    
    # 4. Validate new items
    validate_new_items(new_items)
    
    # 5. Create Draft Invoices (in-memory)
    return_doc = None
    new_doc = None
    
    if return_items:
        return_doc = create_return_invoice(original_invoice, return_items, current_pos_profile)
        
    if new_items:
        new_doc = create_replacement_invoice(original_invoice, new_items, current_pos_profile)
        
    # 6. Calculate authoritative difference
    return_total, new_total, difference = calculate_exchange_difference(return_doc, new_doc)
    
    return {
        "original_invoice": original_invoice,
        "return_doc": return_doc,
        "new_doc": new_doc,
        "return_total": return_total,
        "new_total": new_total,
        "difference": difference,
        "return_items": return_items,
        "new_items": new_items,
        "payload": payload,
        "current_pos_profile": current_pos_profile
    }

@frappe.whitelist()
def calculate_exchange(payload):
    """
    Preview-only endpoint for the frontend.
    Does not mutate the database.
    """
    if isinstance(payload, str):
        payload = json.loads(payload)
        
    context = _build_exchange_context(payload, for_update=False)
    
    difference = context["difference"]
    settlement_type = "exact"
    if difference > 0.001:
        settlement_type = "customer_pays"
    elif difference < -0.001:
        settlement_type = "customer_refund"
        
    payment_methods = []
    default_mode_of_payment = None
    if settlement_type != "exact":
        pos_profile = context.get("current_pos_profile")
        if pos_profile and frappe.db.exists("POS Profile", pos_profile):
            profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
            for pm in profile_doc.payments:
                is_default = bool(pm.default)
                if settlement_type == "customer_refund":
                    if pm.allow_in_returns or is_default:
                        payment_methods.append({
                            "mode_of_payment": pm.mode_of_payment,
                            "default": pm.default
                        })
                else:
                    payment_methods.append({
                        "mode_of_payment": pm.mode_of_payment,
                        "default": pm.default
                    })
                if is_default:
                    default_mode_of_payment = pm.mode_of_payment

            if not payment_methods and profile_doc.payments:
                for pm in profile_doc.payments:
                    payment_methods.append({
                        "mode_of_payment": pm.mode_of_payment,
                        "default": pm.default
                    })

            if not default_mode_of_payment and payment_methods:
                default_mode_of_payment = payment_methods[0]["mode_of_payment"]
            
    # Also fetch the items' rates and amounts for the frontend
    replacement_items_preview = []
    if context["new_doc"]:
        for item in context["new_doc"].items:
            replacement_items_preview.append({
                "item_code": item.item_code,
                "qty": item.qty,
                "rate": item.rate,
                "amount": item.amount,
                "discount_amount": item.discount_amount
            })
            
    return {
        "return_total": context["return_total"],
        "replacement_total": context["new_total"],
        "difference": difference,
        "settlement_type": settlement_type,
        "currency": context["original_invoice"].currency,
        "payment_required": settlement_type != "exact",
        "payment_methods": payment_methods,
        "default_mode_of_payment": default_mode_of_payment,
        "replacement_items_preview": replacement_items_preview
    }

@frappe.whitelist()
def process_exchange(payload):
    """
    The atomic entry point for the POS Exchange Workflow.
    """
    if isinstance(payload, str):
        payload = json.loads(payload)
        
    idempotency_key = payload.get("idempotency_key")
    customer_payments = payload.get("payments", [])
    
    # Check Idempotency before locking anything
    existing = check_idempotency(payload)
    if existing:
        return {"status": "success", "exchange_id": existing, "message": _("Exchange already completed.")}

    # All database operations must happen in a single transaction
    savepoint = "pos_exchange_start"
    frappe.db.savepoint(savepoint)
    
    try:
        context = _build_exchange_context(payload, for_update=True)
        
        return_doc = context["return_doc"]
        new_doc = context["new_doc"]
        difference = context["difference"]
        
        # 7. Validate frontend payment matches actual difference
        validate_payments(customer_payments, difference)
        
        # 8. Apply Settlement
        apply_settlement(return_doc, new_doc, difference, customer_payments)
        
        # 9. Insert and Submit documents
        return_invoice_name = None
        new_invoice_name = None
        
        if return_doc:
            return_doc.insert(ignore_permissions=True)
            return_doc.submit()
            return_invoice_name = return_doc.name
            
        if new_doc:
            new_doc.insert(ignore_permissions=True)
            new_doc.submit()
            new_invoice_name = new_doc.name
            
        # 10. Create the POS Exchange audit record
        from .idempotency import generate_payload_hash
        exchange_doc = frappe.new_doc("POS Exchange")
        exchange_doc.idempotency_key = idempotency_key
        exchange_doc.payload_hash = generate_payload_hash(payload)
        exchange_doc.original_invoice = context["original_invoice"].name
        exchange_doc.return_invoice = return_invoice_name
        exchange_doc.replacement_invoice = new_invoice_name
        exchange_doc.customer = context["original_invoice"].customer
        exchange_doc.company = context["original_invoice"].company
        exchange_doc.pos_profile = context["current_pos_profile"]
        exchange_doc.status = "Completed"
        exchange_doc.return_total = context["return_total"]
        exchange_doc.replacement_total = context["new_total"]
        exchange_doc.difference = difference
        
        # Extract item details from the generated draft invoices
        return_items_details = {}
        if return_doc:
            for item in return_doc.items:
                return_items_details[item.item_code] = {
                    "item_name": item.item_name,
                    "rate": item.rate,
                    "amount": abs(item.amount)  # Return amount is negative in invoice
                }
                
        new_items_details = {}
        if new_doc:
            for item in new_doc.items:
                new_items_details[item.item_code] = {
                    "item_name": item.item_name,
                    "rate": item.rate,
                    "amount": item.amount
                }

        # Add Items to Exchange Record
        for r in context["return_items"]:
            details = return_items_details.get(r.get("item_code"), {})
            exchange_doc.append("items", {
                "type": "Return",
                "item_code": r.get("item_code"),
                "item_name": details.get("item_name"),
                "qty": r.get("qty"),
                "rate": details.get("rate", 0.0),
                "amount": details.get("amount", 0.0),
                "is_return": 1
            })
            
        for n in context["new_items"]:
            details = new_items_details.get(n.get("item_code"), {})
            exchange_doc.append("items", {
                "type": "New Sale",
                "item_code": n.get("item_code"),
                "item_name": details.get("item_name"),
                "qty": n.get("qty"),
                "rate": details.get("rate", 0.0),
                "amount": details.get("amount", 0.0),
                "is_return": 0
            })
            
        # Add Payments to Exchange Record
        for p in customer_payments:
            exchange_doc.append("payments", {
                "mode_of_payment": p.get("mode_of_payment"),
                "amount": p.get("amount")
            })
            
        # Insert will fail here if idempotency_key is duplicate due to MariaDB unique constraint
        exchange_doc.insert(ignore_permissions=True)
        exchange_doc.submit()
        
        return {
            "status": "success",
            "exchange_id": exchange_doc.name,
            "return_invoice": return_invoice_name,
            "new_invoice": new_invoice_name,
            "difference": difference,
            "original_invoice": context["original_invoice"].name,
            "settlement_type": "exact" if abs(difference) < 0.001 else ("customer_pays" if difference > 0.001 else "customer_refund")
        }
    except Exception as e:
        frappe.db.rollback(save_point=savepoint)
        raise e

@frappe.whitelist()
def get_remaining_returnable_qty(original_invoice_name):
    """
    Frontend endpoint to get remaining returnable quantities.
    """
    original_invoice = frappe.get_doc("POS Invoice", original_invoice_name)
    return calculate_remaining_returnable_qty(original_invoice)


def _resolve_exchange_pos_profile(pos_profile=None, fallback_pos_profile=None):
    if pos_profile and frappe.db.exists("POS Profile", pos_profile):
        return pos_profile

    pos_profiles = frappe.get_all(
        "POS Profile User",
        filters={"user": frappe.session.user, "default": 1},
        pluck="parent",
    )
    if pos_profiles:
        return pos_profiles[0]

    pos_profiles = frappe.get_all(
        "POS Profile User",
        filters={"user": frappe.session.user},
        pluck="parent",
    )
    if pos_profiles:
        return pos_profiles[0]

    if fallback_pos_profile and frappe.db.exists("POS Profile", fallback_pos_profile):
        return fallback_pos_profile

    return pos_profile or fallback_pos_profile or ""


def _resolve_item_by_search_term(term):
    """
    Resolves a scanned barcode/QR code, serial/batch number, exact item_code/item_name,
    or partial search term to a single Item row without filtering out zero-stock or
    disabled items so callers can return clear diagnostic messages.
    """
    from erpnext.stock.utils import scan_barcode

    serial_no = ""
    batch_no = ""
    item_code = None

    scan_res = scan_barcode(term) or {}
    if scan_res.get("item_code"):
        item_code = scan_res.get("item_code")
        serial_no = scan_res.get("serial_no") or ""
        batch_no = scan_res.get("batch_no") or ""

    if not item_code:
        exact_name = frappe.db.get_value("Item", {"name": term}, "name")
        if exact_name:
            item_code = exact_name

    if not item_code:
        exact_by_item_name = frappe.db.sql(
            """
            SELECT name
            FROM `tabItem`
            WHERE item_name = %(term)s
            ORDER BY disabled ASC, is_sales_item DESC, has_variants ASC, is_fixed_asset ASC, name ASC
            LIMIT 1
            """,
            {"term": term},
            as_dict=True,
        )
        if exact_by_item_name:
            item_code = exact_by_item_name[0].name

    if not item_code:
        # Mirror ERPNext POS search fields safely using parameterized LIKE matching
        extra_clauses = []
        valid_columns = set(frappe.db.get_table_columns("Item") or [])
        for sf in frappe.get_all("POS Search Fields", fields=["fieldname"]):
            fieldname = sf.get("fieldname")
            if fieldname and fieldname in valid_columns:
                extra_clauses.append(f"OR item.`{fieldname}` LIKE %(pattern)s")

        extra_sql = " ".join(extra_clauses)
        partial = frappe.db.sql(
            f"""
            SELECT item.name
            FROM `tabItem` item
            WHERE (
                item.name LIKE %(pattern)s
                OR item.item_name LIKE %(pattern)s
                {extra_sql}
            )
            ORDER BY item.disabled ASC, item.is_sales_item DESC, item.has_variants ASC, item.is_fixed_asset ASC, item.name ASC
            LIMIT 1
            """,
            {"pattern": f"%{term}%"},
            as_dict=True,
        )
        if partial:
            item_code = partial[0].name

    return item_code, serial_no, batch_no


@frappe.whitelist()
def lookup_replacement_item(
    search_term,
    pos_profile=None,
    fallback_pos_profile=None,
    returning_qty=0,
    return_warehouse=None,
    return_items_map=None,
):
    """
    Read-only lookup for POS Exchange Replacement Items.
    Preserves barcode/QR/serial/batch/item_code/item_name search behavior while
    returning clear diagnostic messages for nonexistent codes, disabled/non-sales
    items, POS Profile item-group restrictions, and zero-stock items.
    """
    frappe.has_permission("Item", "read", throw=True)

    term = (search_term or "").strip()
    if not term:
        return {
            "ok": False,
            "reason": "empty",
            "message": _("Please scan a barcode/QR code or enter an item code."),
        }

    effective_pos_profile = _resolve_exchange_pos_profile(pos_profile, fallback_pos_profile)
    warehouse = (
        frappe.db.get_value("POS Profile", effective_pos_profile, "warehouse")
        if effective_pos_profile
        else None
    )

    item_code, serial_no, batch_no = _resolve_item_by_search_term(term)
    if not item_code:
        return {
            "ok": False,
            "reason": "not_found",
            "search_term": term,
            "message": _(
                "Item or barcode '{0}' was not found in the system. Please verify the code or create the item first."
            ).format(term),
        }

    item = frappe.db.get_value(
        "Item",
        item_code,
        [
            "name",
            "item_name",
            "disabled",
            "is_sales_item",
            "has_variants",
            "is_fixed_asset",
            "is_stock_item",
            "item_group",
            "stock_uom",
        ],
        as_dict=True,
    )
    if not item:
        return {
            "ok": False,
            "reason": "not_found",
            "search_term": term,
            "message": _(
                "Item or barcode '{0}' was not found in the system. Please verify the code or create the item first."
            ).format(term),
        }

    if item.disabled:
        return {
            "ok": False,
            "reason": "disabled",
            "item_code": item.name,
            "item_name": item.item_name,
            "message": _("Item '{0}' ({1}) is disabled and cannot be sold.").format(
                item.name, item.item_name
            ),
        }

    if item.has_variants:
        return {
            "ok": False,
            "reason": "has_variants",
            "item_code": item.name,
            "item_name": item.item_name,
            "message": _(
                "Item '{0}' ({1}) is a template item. Please scan or enter a specific variant code."
            ).format(item.name, item.item_name),
        }

    if not item.is_sales_item or item.is_fixed_asset:
        return {
            "ok": False,
            "reason": "not_sales_item",
            "item_code": item.name,
            "item_name": item.item_name,
            "message": _("Item '{0}' ({1}) is not configured as a sales item.").format(
                item.name, item.item_name
            ),
        }

    if effective_pos_profile and frappe.db.exists("POS Profile", effective_pos_profile):
        from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_item_group

        profile_doc = frappe.get_cached_doc("POS Profile", effective_pos_profile)
        allowed_groups = get_item_group(profile_doc)
        if allowed_groups and item.item_group not in allowed_groups:
            return {
                "ok": False,
                "reason": "not_in_pos_profile",
                "item_code": item.name,
                "item_name": item.item_name,
                "message": _(
                    "Item '{0}' ({1}) is not allowed under POS Profile '{2}'."
                ).format(item.name, item.item_name, effective_pos_profile),
            }

    available_qty = 0.0
    is_stock_item = int(bool(item.is_stock_item))
    is_negative_stock_allowed = int(
        bool(frappe.db.get_single_value("Stock Settings", "allow_negative_stock"))
    )

    # Resolve returning_qty from return_items_map (works even when barcode != item_code)
    parsed_return_map = {}
    if return_items_map:
        if isinstance(return_items_map, str):
            try:
                parsed_return_map = json.loads(return_items_map) or {}
            except (TypeError, ValueError):
                parsed_return_map = {}
        elif isinstance(return_items_map, dict):
            parsed_return_map = return_items_map

    try:
        map_ret_qty = float(parsed_return_map.get(item.name, 0) or 0)
    except (TypeError, ValueError):
        map_ret_qty = 0.0

    try:
        ret_qty_float = max(0.0, float(returning_qty or 0), map_ret_qty)
    except (TypeError, ValueError):
        ret_qty_float = max(0.0, map_ret_qty)

    same_warehouse_return_offset = (
        ret_qty_float
        if (ret_qty_float > 0 and warehouse and return_warehouse and warehouse == return_warehouse)
        else 0.0
    )

    if warehouse:
        from erpnext.accounts.doctype.pos_invoice.pos_invoice import (
            get_product_bundle_stock_availability,
            get_stock_availability,
        )

        if frappe.db.exists("Product Bundle", item.name):
            bundle_avail, bundle_is_stock, bundle_neg_allowed = (
                get_product_bundle_stock_availability(item.name, warehouse, 1)
            )
            is_stock_item = int(bool(bundle_is_stock))
            is_negative_stock_allowed = int(bool(bundle_neg_allowed))
            if isinstance(bundle_avail, list) and not is_negative_stock_allowed:
                short_items = [
                    b for b in bundle_avail if float(b.get("available") or 0) < float(b.get("required") or 0)
                ]
                if short_items:
                    details = ", ".join(
                        f"{b.get('item_code')} (Available: {b.get('available')})"
                        for b in short_items
                    )
                    return {
                        "ok": False,
                        "reason": "out_of_stock",
                        "item_code": item.name,
                        "item_name": item.item_name,
                        "warehouse": warehouse,
                        "available_qty": 0.0,
                        "is_stock_item": 1,
                        "is_negative_stock_allowed": 0,
                        "message": _(
                            "Bundle item '{0}' ({1}) has insufficient stock in warehouse '{2}': {3}."
                        ).format(item.name, item.item_name, warehouse, details),
                    }
        else:
            avail, stock_flag, neg_allowed = get_stock_availability(item.name, warehouse)
            available_qty = float(avail or 0)
            is_stock_item = int(bool(stock_flag))
            is_negative_stock_allowed = int(bool(neg_allowed))

            effective_available = available_qty + same_warehouse_return_offset
            if is_stock_item and not is_negative_stock_allowed and effective_available <= 0:
                return {
                    "ok": False,
                    "reason": "out_of_stock",
                    "item_code": item.name,
                    "item_name": item.item_name,
                    "warehouse": warehouse,
                    "available_qty": available_qty,
                    "is_stock_item": 1,
                    "is_negative_stock_allowed": 0,
                    "message": _(
                        "Item '{0}' ({1}) is out of stock (Available quantity: 0 in warehouse '{2}')."
                    ).format(item.name, item.item_name, warehouse),
                }

    return {
        "ok": True,
        "item_code": item.name,
        "item_name": item.item_name,
        "stock_uom": item.stock_uom,
        "warehouse": warehouse or "",
        "available_qty": available_qty,
        "effective_available_qty": available_qty + same_warehouse_return_offset,
        "is_stock_item": is_stock_item,
        "is_negative_stock_allowed": is_negative_stock_allowed,
        "serial_no": serial_no,
        "batch_no": batch_no,
    }
