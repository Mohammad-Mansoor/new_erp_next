frappe.provide("jahan_kodak.pos");

jahan_kodak.POSExchangeUI = class POSExchangeUI {
    constructor(opts) {
        this.original_invoice_doc = opts.original_invoice;
        this.current_pos_profile = opts.current_pos_profile || "";
        this.idempotency_key = frappe.utils.get_random(20);
        this.item_meta_map = {}; // UI-only item metadata (never sent in exchange payload)

        this.state = {
            return_items: {},      // item_code: qty
            replacement_items: [], // [{item_code, qty}]
            preview: null,
            submitting: false,
            loading: false
        };

        this.ensure_styles();
        this.setup_overlay();
        this.render_base_layout();
        this.bind_events();
        this.fetch_remaining_quantities();
        this.setup_item_search();
        this.calculate_exchange();
    }

    escape_html(val) {
        if (typeof frappe !== "undefined" && frappe.utils && typeof frappe.utils.escape_html === "function") {
            return frappe.utils.escape_html(String(val ?? ""));
        }
        return String(val ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    get_original_warehouse() {
        const doc = this.original_invoice_doc || {};
        if (doc.set_warehouse) return doc.set_warehouse;
        if (Array.isArray(doc.items) && doc.items.length && doc.items[0].warehouse) {
            return doc.items[0].warehouse;
        }
        return "";
    }

    get_effective_available_qty(item_code) {
        const meta = this.item_meta_map[item_code];
        if (!meta) return null;
        let avail = parseFloat(meta.available_qty) || 0;
        const orig_wh = this.get_original_warehouse();
        if (meta.warehouse && orig_wh && meta.warehouse === orig_wh) {
            const ret_qty = parseFloat(this.state.return_items[item_code]) || 0;
            if (ret_qty > 0) {
                avail += ret_qty;
            }
        }
        return avail;
    }

    ensure_styles() {
        if ($("#jk-pos-exchange-style").length) return;
        $("head").append(`
            <style id="jk-pos-exchange-style">
                .pos-exchange-overlay {
                    position: fixed;
                    top: 0;
                    left: 0;
                    width: 100vw;
                    height: 100vh;
                    background-color: var(--bg-color, #f4f5f7);
                    /* Sit above Frappe navbar (1020) and fixed headers (1030),
                       but below modal backdrop (1040), error modals (1050), and toast alerts (1050) */
                    z-index: 1035;
                    overflow-y: auto;
                    padding: 20px;
                    display: flex;
                    justify-content: center;
                    align-items: flex-start;
                }
                .pos-exchange-overlay .exchange-container {
                    width: 100%;
                    max-width: 1120px;
                    background: var(--card-bg, #ffffff);
                    border: 1px solid var(--border-color, #e2e8f0);
                    border-radius: 12px;
                    box-shadow: var(--shadow-md, 0 6px 24px rgba(15, 23, 42, 0.08));
                    padding: 22px 24px;
                    display: flex;
                    flex-direction: column;
                    gap: 18px;
                    margin-bottom: 24px;
                }
                .pos-exchange-overlay .exchange-header {
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    gap: 16px;
                    flex-wrap: wrap;
                    border-bottom: 1px solid var(--border-color, #e2e8f0);
                    padding-bottom: 14px;
                }
                .pos-exchange-overlay .exchange-title {
                    margin: 0;
                    font-size: 20px;
                    font-weight: 700;
                    color: var(--text-color, #1f272e);
                    letter-spacing: -0.01em;
                }
                .pos-exchange-overlay .exchange-meta-row {
                    display: flex;
                    flex-wrap: wrap;
                    gap: 8px;
                    margin-top: 6px;
                }
                .pos-exchange-overlay .exchange-meta-pill {
                    display: inline-flex;
                    align-items: center;
                    gap: 5px;
                    font-size: 12px;
                    color: var(--text-muted, #525c65);
                    background: var(--control-bg, #f3f4f6);
                    border: 1px solid var(--border-color, #e2e8f0);
                    border-radius: 6px;
                    padding: 3px 9px;
                }
                .pos-exchange-overlay .exchange-meta-pill strong {
                    color: var(--text-color, #1f272e);
                }
                .pos-exchange-overlay .exchange-card {
                    background: var(--card-bg, #ffffff);
                    border: 1px solid var(--border-color, #e2e8f0);
                    border-radius: 10px;
                    padding: 16px;
                }
                .pos-exchange-overlay .exchange-section-header {
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    gap: 10px;
                    flex-wrap: wrap;
                    margin-bottom: 12px;
                }
                .pos-exchange-overlay .exchange-section-title {
                    margin: 0;
                    font-size: 15px;
                    font-weight: 700;
                    color: var(--text-color, #1f272e);
                }
                .pos-exchange-overlay .exchange-table {
                    margin-bottom: 0;
                    font-size: 13px;
                }
                .pos-exchange-overlay .exchange-table thead th {
                    background: var(--control-bg, #f8fafc);
                    color: var(--text-muted, #475569);
                    font-size: 12px;
                    font-weight: 600;
                    border-bottom: 1px solid var(--border-color, #e2e8f0);
                    white-space: nowrap;
                    vertical-align: middle;
                }
                .pos-exchange-overlay .exchange-table td {
                    vertical-align: middle;
                }
                .pos-exchange-overlay .exchange-table tr.return-row-active {
                    background-color: rgba(16, 185, 129, 0.06);
                }
                .pos-exchange-overlay .exchange-nowrap {
                    white-space: nowrap;
                }
                .pos-exchange-overlay .exchange-code-pill {
                    display: inline-block;
                    font-family: var(--font-stack-monospace, ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace);
                    font-size: 11.5px;
                    font-weight: 600;
                    color: var(--text-muted, #4c5a67);
                    background: var(--control-bg-on-gray, rgba(127, 127, 127, 0.09));
                    border: 1px solid var(--border-color, #d1d8dd);
                    border-radius: 4px;
                    padding: 1px 6px;
                    margin-top: 2px;
                }
                .pos-exchange-overlay .exchange-stock-pill {
                    display: inline-block;
                    font-size: 11.5px;
                    font-weight: 600;
                    color: #047857;
                    background: rgba(16, 185, 129, 0.12);
                    border: 1px solid rgba(16, 185, 129, 0.25);
                    border-radius: 4px;
                    padding: 1px 6px;
                    margin-top: 2px;
                    margin-left: 4px;
                }
                .pos-exchange-overlay .exchange-search-input {
                    height: 40px;
                    font-size: 14px;
                    font-weight: 500;
                    border: 2px solid #2563eb;
                    border-radius: 8px;
                    padding: 6px 12px;
                    box-shadow: 0 1px 2px rgba(37, 99, 235, 0.08);
                }
                .pos-exchange-overlay .exchange-search-input:focus {
                    border-color: #1d4ed8;
                    box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.16);
                }
                .pos-exchange-overlay .exchange-search-hint {
                    font-size: 12px;
                    color: var(--text-muted, #64748b);
                    margin-top: 4px;
                }
                .pos-exchange-overlay .exchange-feedback-banner {
                    display: none;
                    align-items: flex-start;
                    justify-content: space-between;
                    gap: 10px;
                    margin-top: 10px;
                    padding: 10px 12px;
                    border-radius: 8px;
                    font-size: 13px;
                    line-height: 1.4;
                    border: 1px solid transparent;
                }
                .pos-exchange-overlay .exchange-feedback-banner.is-visible {
                    display: flex;
                }
                .pos-exchange-overlay .exchange-feedback-banner.is-error {
                    background: #fef2f2;
                    border-color: #fecaca;
                    color: #991b1b;
                }
                .pos-exchange-overlay .exchange-feedback-banner.is-warning {
                    background: #fffbeb;
                    border-color: #fde68a;
                    color: #92400e;
                }
                .pos-exchange-overlay .exchange-feedback-close {
                    background: transparent;
                    border: none;
                    color: inherit;
                    font-size: 18px;
                    line-height: 1;
                    cursor: pointer;
                    padding: 0 4px;
                    opacity: 0.75;
                }
                .pos-exchange-overlay .exchange-feedback-close:hover {
                    opacity: 1;
                }
                .pos-exchange-overlay .exchange-summary-box {
                    background: var(--control-bg, #f8fafc);
                    border-radius: 10px;
                    border: 1px solid var(--border-color, #e2e8f0);
                    padding: 18px;
                    position: sticky;
                    top: 12px;
                }
                .pos-exchange-overlay .exchange-summary-row {
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    margin-bottom: 10px;
                    font-size: 14px;
                }
                .pos-exchange-overlay .exchange-settlement-card {
                    background: var(--card-bg, #ffffff);
                    border: 1px solid var(--border-color, #e2e8f0);
                    border-radius: 8px;
                    padding: 14px 12px;
                    text-align: center;
                    margin: 14px 0 18px;
                }
                .pos-exchange-overlay .return-qty-input,
                .pos-exchange-overlay .replace-qty-input {
                    min-width: 72px;
                    font-weight: 600;
                }
            </style>
        `);
    }

    setup_overlay() {
        this.$wrapper = $(`<div class="pos-exchange-overlay">
            <div class="exchange-container"></div>
        </div>`);
        $("body").append(this.$wrapper);

        // Hide the underlying POS to prevent Frappe's native onScan from adding items to the background invoice
        if (window.cur_pos && cur_pos.item_selector && cur_pos.item_selector.$component) {
            cur_pos.item_selector.$component.hide();
        }
    }

    render_base_layout() {
        const doc = this.original_invoice_doc;
        const container = this.$wrapper.find(".exchange-container");
        const safe_invoice = this.escape_html(doc.name);
        const safe_customer = this.escape_html(doc.customer_name || doc.customer);
        const active_profile = this.current_pos_profile || doc.pos_profile || "";
        const safe_profile = this.escape_html(active_profile);

        container.html(`
            <!-- Header -->
            <div class="exchange-header">
                <div>
                    <h3 class="exchange-title">${__("POS EXCHANGE")}</h3>
                    <div class="exchange-meta-row">
                        <span class="exchange-meta-pill">
                            <span>${__("Original Invoice:")}</span>
                            <strong>${safe_invoice}</strong>
                        </span>
                        <span class="exchange-meta-pill">
                            <span>${__("Customer:")}</span>
                            <strong>${safe_customer}</strong>
                        </span>
                        ${safe_profile ? `<span class="exchange-meta-pill"><span>${__("POS Profile:")}</span><strong>${safe_profile}</strong></span>` : ""}
                    </div>
                </div>
                <button type="button" class="btn btn-default btn-cancel-exchange" style="font-weight: 600;">${__("✕ Cancel")}</button>
            </div>

            <div class="row">
                <!-- Left Column (Items) -->
                <div class="col-md-8">
                    <!-- Return Items -->
                    <div class="exchange-section return-items-section exchange-card">
                        <div class="exchange-section-header">
                            <h4 class="exchange-section-title">${__("Return Items")}</h4>
                            <div class="return-actions-container">
                                <button type="button" class="btn btn-xs btn-primary btn-return-all" style="font-weight: 600; padding: 4px 10px; border-radius: 5px;">
                                    <i class="fa fa-reply-all"></i> ${__("Return All Remaining")}
                                </button>
                                <button type="button" class="btn btn-xs btn-default btn-clear-all" style="font-weight: 600; padding: 4px 10px; border-radius: 5px; margin-left: 5px;">
                                    ${__("Clear")}
                                </button>
                            </div>
                        </div>
                        <div class="table-responsive">
                            <table class="table table-bordered exchange-table">
                                <thead>
                                    <tr>
                                        <th>${__("Item")}</th>
                                        <th class="text-right">${__("Price")}</th>
                                        <th class="text-right">${__("Orig. Qty")}</th>
                                        <th class="text-right">${__("Returned")}</th>
                                        <th class="text-right">${__("Remaining")}</th>
                                        <th class="text-center" style="width: 110px;">${__("Return Qty")}</th>
                                        <th class="text-right">${__("Total Price")}</th>
                                    </tr>
                                </thead>
                                <tbody id="return-items-body">
                                    <tr><td colspan="7" class="text-center text-muted">${__("Calculating returnable quantities...")}</td></tr>
                                </tbody>
                            </table>
                        </div>
                    </div>

                    <!-- Replacement Items -->
                    <div class="exchange-section replacement-items-section exchange-card mt-3">
                        <div class="exchange-section-header">
                            <h4 class="exchange-section-title">${__("Replacement Items")}</h4>
                        </div>
                        <div class="form-group mb-3">
                            <input type="text"
                                id="replacement-item-search"
                                class="form-control exchange-search-input"
                                autocomplete="off"
                                placeholder="${__('📷 Scan barcode / QR code or search item...')}" />
                            <div class="exchange-search-hint">
                                ${__("Scan with barcode/QR scanner, or type an item code / name and press Enter.")}
                            </div>
                            <div id="replacement-search-feedback" class="exchange-feedback-banner" role="alert" aria-live="assertive">
                                <div class="exchange-feedback-body"></div>
                                <button type="button" class="exchange-feedback-close" aria-label="${__('Dismiss')}">&times;</button>
                            </div>
                        </div>
                        <div class="table-responsive">
                            <table class="table table-bordered exchange-table">
                                <thead>
                                    <tr>
                                        <th>${__("Item")}</th>
                                        <th class="text-center" style="width: 105px;">${__("Qty")}</th>
                                        <th class="text-right">${__("Price")}</th>
                                        <th class="text-right">${__("Total Price")}</th>
                                        <th class="text-center" style="width: 48px;"></th>
                                    </tr>
                                </thead>
                                <tbody id="replacement-items-body">
                                    <tr><td colspan="5" class="text-center text-muted">${__("No replacement items selected.")}</td></tr>
                                </tbody>
                            </table>
                        </div>
                    </div>
                </div>

                <!-- Right Column (Summary) -->
                <div class="col-md-4 mt-3 mt-md-0">
                    <div class="exchange-summary-box">
                        <h4 class="exchange-section-title" style="border-bottom: 1px solid var(--border-color, #e2e8f0); padding-bottom: 10px; margin-bottom: 14px;">${__("Exchange Summary")}</h4>
                        
                        <div class="exchange-summary-row">
                            <span class="text-muted">${__("Returned Amount:")}</span>
                            <strong id="summary-returned-amount" class="exchange-nowrap">0.00</strong>
                        </div>
                        <div class="exchange-summary-row">
                            <span class="text-muted">${__("Replacement Amount:")}</span>
                            <strong id="summary-replacement-amount" class="exchange-nowrap">0.00</strong>
                        </div>
                        
                        <div class="exchange-settlement-card">
                            <div id="summary-settlement-label" style="font-size: 12px; font-weight: 700; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.04em;">${__("NO PAYMENT REQUIRED")}</div>
                            <div id="summary-difference" style="font-size: 28px; font-weight: 800; color: var(--text-color); margin-top: 4px;">0.00</div>
                        </div>

                        <div id="payment-method-container" style="display: none; margin-bottom: 16px;">
                            <label style="font-size: 12px; font-weight: 600;">${__("Payment Method")}</label>
                            <select id="payment-method-select" class="form-control"></select>
                        </div>

                        <button type="button" id="btn-submit-exchange" class="btn btn-primary btn-block btn-lg" style="font-weight: 700; border-radius: 8px;">
                            ${__("EXCHANGE & SUBMIT")}
                        </button>
                    </div>
                </div>
            </div>
        `);
    }

    show_search_feedback(title, message, level = "error") {
        const $banner = this.$wrapper.find("#replacement-search-feedback");
        const safe_title = this.escape_html(title || __("Error"));
        const safe_msg = this.escape_html(message || "");
        const variant_class = level === "warning" ? "is-warning" : "is-error";
        const indicator = level === "warning" ? "orange" : "red";

        $banner
            .removeClass("is-error is-warning")
            .addClass(`is-visible ${variant_class}`);
        $banner
            .find(".exchange-feedback-body")
            .html(`<strong>${safe_title}:</strong> ${safe_msg}`);

        frappe.show_alert({
            message: `<strong>${safe_title}:</strong> ${safe_msg}`,
            indicator: indicator
        }, 6);

        if (frappe.utils && typeof frappe.utils.play_sound === "function") {
            frappe.utils.play_sound("error");
        }
    }

    clear_search_feedback() {
        const $banner = this.$wrapper.find("#replacement-search-feedback");
        $banner.removeClass("is-visible is-error is-warning");
        $banner.find(".exchange-feedback-body").empty();
    }

    extract_server_error(r) {
        try {
            const raw = (r && r._server_messages) || (r && r.responseJSON && r.responseJSON._server_messages);
            if (!raw) return "";
            const arr = typeof raw === "string" ? JSON.parse(raw) : raw;
            if (!Array.isArray(arr) || !arr.length) return "";
            const messages = arr
                .map((entry) => {
                    try {
                        const obj = typeof entry === "string" ? JSON.parse(entry) : entry;
                        const text = obj && obj.message ? obj.message : String(entry);
                        return $("<div>").html(text).text().trim();
                    } catch (e) {
                        return $("<div>").html(String(entry)).text().trim();
                    }
                })
                .filter(Boolean);
            return messages.join(" ");
        } catch (e) {
            return "";
        }
    }

    fetch_remaining_quantities() {
        frappe.call({
            method: "jahan_kodak.api.pos_exchange.service.get_remaining_returnable_qty",
            args: {
                original_invoice_name: this.original_invoice_doc.name
            },
            callback: (r) => {
                this.remaining_qty_map = r.message || {};
                this.render_return_items();
            }
        });
    }

    render_return_items() {
        const tbody = this.$wrapper.find("#return-items-body");
        tbody.empty();

        let has_returnable = false;

        this.original_invoice_doc.items.forEach(item => {
            // Already returned = original - remaining
            const remaining = this.remaining_qty_map[item.item_code] || 0;
            const already_returned = item.qty - remaining;

            if (remaining > 0) {
                has_returnable = true;
                const current_return_qty = this.state.return_items[item.item_code] || 0;
                const safe_name = this.escape_html(item.item_name || item.item_code);
                const safe_code = this.escape_html(item.item_code);

                const tr = $(`
                    <tr class="${current_return_qty > 0 ? "return-row-active" : ""}">
                        <td>
                            <div style="font-weight: 600;">${safe_name}</div>
                            <span class="exchange-code-pill">${safe_code}</span>
                        </td>
                        <td class="text-right exchange-nowrap">${format_currency(item.rate, this.original_invoice_doc.currency)}</td>
                        <td class="text-right exchange-nowrap">${item.qty}</td>
                        <td class="text-right exchange-nowrap">${already_returned}</td>
                        <td class="text-right exchange-nowrap" style="font-weight: 700;">${remaining}</td>
                        <td class="text-center">
                            <input type="number" 
                                class="form-control input-sm text-center return-qty-input" 
                                data-item-code="${safe_code}" 
                                data-remaining="${remaining}"
                                data-rate="${item.rate}"
                                min="0" 
                                max="${remaining}" 
                                value="${current_return_qty > 0 ? current_return_qty : ''}" 
                                placeholder="0" />
                        </td>
                        <td class="text-right font-weight-bold return-amount-cell exchange-nowrap">
                            ${format_currency(current_return_qty * item.rate, this.original_invoice_doc.currency)}
                        </td>
                    </tr>
                `);
                tbody.append(tr);
            }
        });

        if (!has_returnable) {
            tbody.html(`<tr><td colspan="7" class="text-center text-muted">${__("No returnable items available on this invoice.")}</td></tr>`);
            this.$wrapper.find(".return-actions-container").hide();
            frappe.show_alert({message: __("This invoice has no remaining items available for return."), indicator: "orange"});
        } else {
            this.$wrapper.find(".return-actions-container").show();
        }
    }

    render_replacement_items() {
        const tbody = this.$wrapper.find("#replacement-items-body");
        tbody.empty();

        if (this.state.replacement_items.length === 0) {
            tbody.html(`<tr><td colspan="5" class="text-center text-muted">${__("No replacement items selected.")}</td></tr>`);
            return;
        }

        // If we have preview data, use it for authoritative rates/amounts
        let preview_items_map = {};
        if (this.state.preview && this.state.preview.replacement_items_preview) {
            this.state.preview.replacement_items_preview.forEach(p => {
                preview_items_map[p.item_code] = p;
            });
        }

        this.state.replacement_items.forEach((item, index) => {
            const preview_data = preview_items_map[item.item_code] || {};
            const meta = this.item_meta_map[item.item_code] || {};
            const rate = preview_data.rate !== undefined ? format_currency(preview_data.rate, this.original_invoice_doc.currency) : "---";
            const amount = preview_data.amount !== undefined ? format_currency(preview_data.amount, this.original_invoice_doc.currency) : "---";
            const safe_code = this.escape_html(item.item_code);
            const safe_name = meta.item_name && meta.item_name !== item.item_code ? this.escape_html(meta.item_name) : "";
            const effective_avail = this.get_effective_available_qty(item.item_code);
            const show_stock_badge = meta.is_stock_item && meta.warehouse && effective_avail !== null;
            const max_attr = (meta.is_stock_item && !meta.is_negative_stock_allowed && meta.warehouse && effective_avail > 0)
                ? `max="${effective_avail}"`
                : "";

            const tr = $(`
                <tr>
                    <td>
                        ${safe_name ? `<div style="font-weight: 600;">${safe_name}</div>` : ""}
                        <div>
                            <span class="exchange-code-pill">${safe_code}</span>
                            ${show_stock_badge ? `<span class="exchange-stock-pill">${__("Stock")}: ${effective_avail}</span>` : ""}
                        </div>
                    </td>
                    <td class="text-center">
                        <input type="number" class="form-control input-sm text-center replace-qty-input" data-index="${index}" min="1" ${max_attr} value="${item.qty}">
                    </td>
                    <td class="text-right exchange-nowrap">${rate}</td>
                    <td class="text-right font-weight-bold exchange-nowrap">${amount}</td>
                    <td class="text-center">
                        <button type="button" class="btn btn-xs btn-danger btn-remove-replace" data-index="${index}" title="${__('Remove')}">✕</button>
                    </td>
                </tr>
            `);
            tbody.append(tr);
        });
    }

    setup_item_search() {
        const me = this;
        const $input = this.$wrapper.find("#replacement-item-search");

        let is_searching = false;

        const finish_search = () => {
            is_searching = false;
            $input.prop("disabled", false);
            $input.val("");
            // Refocus for next scan immediately
            setTimeout(() => $input.focus(), 10);
        };

        const reason_titles = {
            empty: __("Empty Code"),
            not_found: __("Item Not Found"),
            out_of_stock: __("Out of Stock"),
            disabled: __("Item Disabled"),
            has_variants: __("Template Item"),
            not_sales_item: __("Not a Sales Item"),
            not_in_pos_profile: __("Not Allowed in POS Profile")
        };

        const execute_search = (term) => {
            const clean_term = (term || "").toString().trim();
            if (!clean_term || is_searching) return;

            is_searching = true;
            $input.prop("disabled", true);

            const active_pos_profile = me.current_pos_profile || me.original_invoice_doc.pos_profile || "";
            const return_warehouse = me.get_original_warehouse();

            frappe.call({
                method: "jahan_kodak.api.pos_exchange.service.lookup_replacement_item",
                args: {
                    search_term: clean_term,
                    pos_profile: active_pos_profile,
                    fallback_pos_profile: me.original_invoice_doc.pos_profile || "",
                    return_warehouse: return_warehouse,
                    return_items_map: JSON.stringify(me.state.return_items || {})
                },
                callback: function(r) {
                    const res = r && r.message;
                    if (res && res.ok && res.item_code) {
                        me.add_replacement_item(res.item_code, res);
                    } else if (res && res.message) {
                        const title = reason_titles[res.reason] || __("Cannot Add Item");
                        const level = (res.reason === "out_of_stock" || res.reason === "disabled") ? "error" : "warning";
                        me.show_search_feedback(title, res.message, level);
                    } else {
                        me.show_search_feedback(
                            __("Item Not Found"),
                            __("Item or barcode '{0}' was not found in the system. Please check the code and try again.", [clean_term]),
                            "warning"
                        );
                    }
                    finish_search();
                },
                error: function(r) {
                    const server_msg = me.extract_server_error(r);
                    me.show_search_feedback(
                        __("Lookup Error"),
                        server_msg || __("Could not look up item '{0}'. Please try again.", [clean_term]),
                        "error"
                    );
                    finish_search();
                }
            });
        };

        // Handle explicit 'Enter' (for manual typing or scanners that send Enter)
        $input.on("keypress", function(e) {
            if (e.which === 13) {
                e.preventDefault();
                e.stopPropagation();
                e.stopImmediatePropagation();
                const term = $(this).val().trim();
                execute_search(term);
            }
        });

        // Detect native ERPNext hardware barcode / QR scan
        this.scan_handler = (e) => {
            if (e.detail && e.detail.scanCode) {
                execute_search(e.detail.scanCode);
            }
        };
        document.addEventListener("scan", this.scan_handler);
    }

    add_replacement_item(item_code, item_info) {
        if (item_info && typeof item_info === "object") {
            this.item_meta_map[item_code] = {
                item_name: item_info.item_name || item_code,
                available_qty: item_info.available_qty,
                is_stock_item: Boolean(item_info.is_stock_item),
                is_negative_stock_allowed: Boolean(item_info.is_negative_stock_allowed),
                warehouse: item_info.warehouse || ""
            };
        }

        const existing = this.state.replacement_items.find(i => i.item_code === item_code);
        const next_qty = existing ? (existing.qty + 1) : 1;
        const meta = this.item_meta_map[item_code];

        // Guard against adding beyond available warehouse stock
        if (meta && meta.is_stock_item && !meta.is_negative_stock_allowed && meta.warehouse) {
            const effective_avail = this.get_effective_available_qty(item_code);
            const label = meta.item_name && meta.item_name !== item_code
                ? `'${item_code}' (${meta.item_name})`
                : `'${item_code}'`;

            if (effective_avail <= 0) {
                this.show_search_feedback(
                    __("Out of Stock"),
                    __("Item {0} is out of stock (Available quantity: 0 in warehouse '{1}').", [label, meta.warehouse]),
                    "error"
                );
                return;
            }
            if (next_qty > effective_avail) {
                this.show_search_feedback(
                    __("Insufficient Stock"),
                    __("Only {0} unit(s) of {1} available in warehouse '{2}' (already {3} selected).", [
                        effective_avail,
                        label,
                        meta.warehouse,
                        existing ? existing.qty : 0
                    ]),
                    "error"
                );
                return;
            }
        }

        // Merge identical items (keep state shape strictly {item_code, qty} for idempotency hash compatibility)
        if (existing) {
            existing.qty += 1;
        } else {
            this.state.replacement_items.push({ item_code: item_code, qty: 1 });
        }

        this.clear_search_feedback();
        this.render_replacement_items();
        this.debounce_calculate();
    }

    bind_events() {
        const me = this;

        this.$wrapper.on("click", ".btn-cancel-exchange", () => {
            this.close();
        });

        this.$wrapper.on("click", ".exchange-feedback-close", () => {
            this.clear_search_feedback();
            this.$wrapper.find("#replacement-item-search").focus();
        });

        // Handle return qty inputs
        this.$wrapper.on("input", ".return-qty-input", function() {
            const item_code = $(this).attr("data-item-code");
            let val = parseInt($(this).val()) || 0;
            const max = parseInt($(this).attr("data-remaining"));

            if (val > max) {
                val = max;
                $(this).val(val);
                frappe.show_alert({message: __("Max returnable for {0} is {1}", [item_code, max]), indicator: "orange"});
            }
            if (val < 0) {
                val = 0;
                $(this).val('');
            }

            if (val > 0) {
                me.state.return_items[item_code] = val;
            } else {
                delete me.state.return_items[item_code];
            }

            // Instantly update row highlight and Total Price cell
            const rate = parseFloat($(this).attr("data-rate")) || 0;
            const $tr = $(this).closest("tr");
            $tr.toggleClass("return-row-active", val > 0);
            $tr.find(".return-amount-cell").text(format_currency(val * rate, me.original_invoice_doc.currency));
            me.debounce_calculate();
        });

        // Handle replacement qty edits
        this.$wrapper.on("input", ".replace-qty-input", function() {
            const idx = parseInt($(this).attr("data-index"));
            const row = me.state.replacement_items[idx];
            if (!row) return;

            let val = parseFloat($(this).val()) || 1;
            if (val <= 0) val = 1;

            const meta = me.item_meta_map[row.item_code];
            if (meta && meta.is_stock_item && !meta.is_negative_stock_allowed && meta.warehouse) {
                const effective_avail = me.get_effective_available_qty(row.item_code);
                if (effective_avail !== null && val > effective_avail) {
                    val = effective_avail > 0 ? effective_avail : 1;
                    $(this).val(val);
                    const label = meta.item_name && meta.item_name !== row.item_code
                        ? `'${row.item_code}' (${meta.item_name})`
                        : `'${row.item_code}'`;
                    me.show_search_feedback(
                        __("Insufficient Stock"),
                        __("Maximum available quantity for {0} in warehouse '{1}' is {2}.", [
                            label,
                            meta.warehouse,
                            effective_avail
                        ]),
                        "error"
                    );
                }
            }

            row.qty = val;
            me.debounce_calculate();
        });

        // Handle replacement item removal
        this.$wrapper.on("click", ".btn-remove-replace", function() {
            const idx = parseInt($(this).attr("data-index"));
            me.state.replacement_items.splice(idx, 1);
            me.clear_search_feedback();
            me.render_replacement_items();
            me.debounce_calculate();
        });

        // Handle Return All and Clear All
        this.$wrapper.on("click", ".btn-return-all", () => {
            this.fill_all_return_quantities();
        });

        this.$wrapper.on("click", ".btn-clear-all", () => {
            this.clear_all_return_quantities();
        });

        // Handle Submit
        this.$wrapper.on("click", "#btn-submit-exchange", () => {
            this.submit_exchange();
        });
    }

    fill_all_return_quantities() {
        const me = this;
        let updated_any = false;

        this.$wrapper.find(".return-qty-input").each(function() {
            const $input = $(this);
            const item_code = $input.attr("data-item-code");
            const remaining = parseInt($input.attr("data-remaining")) || 0;
            const rate = parseFloat($input.attr("data-rate")) || 0;

            if (remaining > 0) {
                $input.val(remaining);
                me.state.return_items[item_code] = remaining;

                const $tr = $input.closest("tr");
                $tr.addClass("return-row-active");
                $tr.find(".return-amount-cell").text(
                    format_currency(remaining * rate, me.original_invoice_doc.currency)
                );
                updated_any = true;
            }
        });

        if (updated_any) {
            this.calculate_exchange();
        }
    }

    clear_all_return_quantities() {
        const me = this;
        this.$wrapper.find(".return-qty-input").each(function() {
            const $input = $(this);
            const item_code = $input.attr("data-item-code");
            $input.val('');
            delete me.state.return_items[item_code];
            const $tr = $input.closest("tr");
            $tr.removeClass("return-row-active");
            $tr.find(".return-amount-cell").text(
                format_currency(0, me.original_invoice_doc.currency)
            );
        });
        this.calculate_exchange();
    }

    debounce_calculate() {
        if (this.calc_timeout) clearTimeout(this.calc_timeout);
        this.calc_timeout = setTimeout(() => {
            this.calculate_exchange();
        }, 400); // 400ms debounce
    }

    get_payload() {
        // Build payload matching service.py and idempotency.py contract exactly
        const ret_items = [];
        for (const [item_code, qty] of Object.entries(this.state.return_items)) {
            ret_items.push({ item_code: item_code, qty: parseFloat(qty) });
        }

        return {
            idempotency_key: this.idempotency_key,
            original_invoice: this.original_invoice_doc.name,
            return_items: ret_items,
            new_items: [...this.state.replacement_items],
            payments: [], // Populated during submit
            current_pos_profile: this.current_pos_profile
        };
    }

    calculate_exchange() {
        const payload = this.get_payload();

        // If no items, reset summary
        if (payload.return_items.length === 0 && payload.new_items.length === 0) {
            this.state.preview = null;
            this.update_summary_ui();
            return;
        }

        frappe.call({
            method: "jahan_kodak.api.pos_exchange.service.calculate_exchange",
            args: { payload: payload },
            callback: (r) => {
                if (!r.exc && r.message) {
                    this.state.preview = r.message;
                    this.render_replacement_items(); // Update authoritative prices
                    this.update_summary_ui();
                }
            },
            error: (r) => {
                const server_msg = this.extract_server_error(r);
                if (server_msg) {
                    this.show_search_feedback(__("Calculation Error"), server_msg, "error");
                }
            }
        });
    }

    update_summary_ui() {
        const currency = this.original_invoice_doc.currency;

        if (!this.state.preview) {
            this.$wrapper.find("#summary-returned-amount").text(format_currency(0, currency));
            this.$wrapper.find("#summary-replacement-amount").text(format_currency(0, currency));
            this.$wrapper.find("#summary-difference").text(format_currency(0, currency));
            this.$wrapper.find("#summary-settlement-label").text(__("NO PAYMENT REQUIRED")).css("color", "var(--text-muted)");
            this.$wrapper.find("#payment-method-container").hide();
            return;
        }

        const p = this.state.preview;

        this.$wrapper.find("#summary-returned-amount").text(format_currency(Math.abs(p.return_total), p.currency));
        this.$wrapper.find("#summary-replacement-amount").text(format_currency(p.replacement_total, p.currency));

        let label_text = __("NO PAYMENT REQUIRED");
        let label_color = "var(--text-muted)";
        let diff_color = "var(--text-color)";

        if (p.settlement_type === "customer_pays") {
            label_text = __("CUSTOMER PAYS");
            label_color = "#dc3545"; // Red
            diff_color = "#dc3545";
        } else if (p.settlement_type === "customer_refund") {
            label_text = __("CUSTOMER REFUND");
            label_color = "#28a745"; // Green
            diff_color = "#28a745";
        }

        this.$wrapper.find("#summary-settlement-label").text(label_text).css("color", label_color);
        this.$wrapper.find("#summary-difference").text(format_currency(Math.abs(p.difference), p.currency)).css("color", diff_color);

        const pm_container = this.$wrapper.find("#payment-method-container");
        const pm_select = this.$wrapper.find("#payment-method-select");
        const pm_label = pm_container.find("label");

        if (p.payment_required) {
            pm_container.show();
            if (p.settlement_type === "customer_refund") {
                pm_label.text(__("Refund Method"));
            } else {
                pm_label.text(__("Payment Method"));
            }
            if (p.payment_methods && p.payment_methods.length > 0) {
                const current_val = pm_select.val();
                pm_select.empty();
                p.payment_methods.forEach(pm => {
                    const is_selected = current_val ? (pm.mode_of_payment === current_val) : pm.default;
                    const safe_pm = this.escape_html(pm.mode_of_payment);
                    pm_select.append(`<option value="${safe_pm}" ${is_selected ? 'selected' : ''}>${safe_pm}</option>`);
                });
            }
        } else {
            pm_container.hide();
        }
    }

    submit_exchange() {
        const payload = this.get_payload();

        if (payload.return_items.length === 0 && payload.new_items.length === 0) {
            frappe.show_alert({message: __("Please select items to return or replace."), indicator: "orange"});
            return;
        }

        if (this.state.submitting) return; // Double click protection

        const preview = this.state.preview;
        if (!preview) {
            frappe.show_alert({message: __("Still calculating totals, please wait..."), indicator: "orange"});
            return;
        }

        // Prepare payment object if required
        if (preview.payment_required) {
            let mode = this.$wrapper.find("#payment-method-select").val();
            if (!mode && preview.default_mode_of_payment) {
                mode = preview.default_mode_of_payment;
            }
            if (!mode && preview.payment_methods && preview.payment_methods.length > 0) {
                const def = preview.payment_methods.find(pm => pm.default);
                mode = def ? def.mode_of_payment : preview.payment_methods[0].mode_of_payment;
            }
            if (!mode) {
                frappe.show_alert({message: __("Please select a payment method."), indicator: "red"});
                return;
            }

            if (preview.settlement_type === "customer_pays") {
                payload.payments = [{
                    mode_of_payment: mode,
                    amount: Math.abs(preview.difference)
                }];
            } else if (preview.settlement_type === "customer_refund") {
                payload.payments = [{
                    mode_of_payment: mode,
                    amount: preview.difference // negative
                }];
            }
        }

        // Lock UI
        this.state.submitting = true;
        const btn = this.$wrapper.find("#btn-submit-exchange");
        btn.prop("disabled", true).text(__("PROCESSING..."));

        frappe.call({
            method: "jahan_kodak.api.pos_exchange.service.process_exchange",
            args: { payload: payload },
            callback: (r) => {
                if (r.message && r.message.status === "success") {
                    this.show_success(r.message);
                }
            },
            error: (r) => {
                this.state.submitting = false;
                btn.prop("disabled", false).text(__("EXCHANGE & SUBMIT"));
                const server_msg = this.extract_server_error(r);
                if (server_msg) {
                    this.show_search_feedback(__("Exchange Failed"), server_msg, "error");
                }
            }
            // In case of timeout, state.submitting remains true, blocking further clicks.
            // If the user refreshes, they can retry. The idempotency_key prevents duplication.
        });
    }

    show_success(result) {
        const container = this.$wrapper.find(".exchange-container");
        let settlement_text = __("NO PAYMENT REQUIRED");
        if (result.settlement_type === "customer_pays") {
            settlement_text = __("CUSTOMER PAYS: {0}", [format_currency(result.difference, this.original_invoice_doc.currency)]);
        } else if (result.settlement_type === "customer_refund") {
            settlement_text = __("CUSTOMER REFUND: {0}", [format_currency(Math.abs(result.difference), this.original_invoice_doc.currency)]);
        }

        container.html(`
            <div class="text-center" style="padding: 40px 20px;">
                <h2 style="color: #28a745; margin-bottom: 20px;">✓ ${__("EXCHANGE COMPLETED")}</h2>
                
                <div style="font-size: 16px; line-height: 2; margin-bottom: 30px;">
                    <div><strong>${__("Exchange:")}</strong> ${this.escape_html(result.exchange_id)}</div>
                    <div><strong>${__("Original:")}</strong> ${this.escape_html(result.original_invoice)}</div>
                    ${result.return_invoice ? `<div><strong>${__("Return:")}</strong> ${this.escape_html(result.return_invoice)}</div>` : ''}
                    ${result.new_invoice ? `<div><strong>${__("New Sale:")}</strong> ${this.escape_html(result.new_invoice)}</div>` : ''}
                </div>
                
                <h3 style="margin-bottom: 40px; color: var(--text-color);">${settlement_text}</h3>
                
                <div style="display: flex; justify-content: center; gap: 20px;">
                    <button type="button" class="btn btn-default btn-lg btn-print-receipt" data-exchange="${this.escape_html(result.exchange_id)}">${__("PRINT RECEIPT")}</button>
                    <button type="button" class="btn btn-primary btn-lg btn-close-success">${__("NEW EXCHANGE / CLOSE")}</button>
                </div>
            </div>
        `);

        container.on("click", ".btn-print-receipt", function() {
            const exchange_id = $(this).attr("data-exchange");
            frappe.utils.print(
                "POS Exchange",
                exchange_id,
                "POS Exchange Receipt",
                null,
                frappe.boot.lang
            );
        });

        container.on("click", ".btn-close-success", () => {
            this.close();
            // Refresh POS cart if necessary, but returning to POS clears it
        });

        // Automatically trigger print on success
        container.find(".btn-print-receipt").click();
    }

    close() {
        this.$wrapper.remove();

        // Clean up global scan listener
        if (this.scan_handler) {
            document.removeEventListener("scan", this.scan_handler);
        }

        // Restore the underlying POS component
        if (window.cur_pos && cur_pos.item_selector && cur_pos.item_selector.$component) {
            cur_pos.item_selector.$component.show();
        }

        // Remove object reference
        if (window.cur_pos_exchange) {
            delete window.cur_pos_exchange;
        }
    }
};
