/**
 * Jahan Kodak POS Cart Item Code Display
 *
 * Replaces the item description line with the Item Code inside the Point of Sale
 * Item Cart without modifying core ERPNext files.
 *
 * Performance & stability guarantees:
 * - Zero extra DB/API calls (item_code is already present on frm.doc.items rows).
 * - No polling intervals or MutationObservers on the cart DOM.
 * - O(1) row lookup per rendered item and no extra layout measurements/reflows.
 * - Idempotent single prototype patch (safe across POS route changes).
 * - Defensive HTML escaping and error boundaries so cart updates never hang.
 */

frappe.provide("erpnext.PointOfSale");
frappe.provide("jahan_kodak.pos");

(function () {
	const STYLE_ID = "jk-pos-cart-item-code-style";
	const PATCH_FLAG = "__jk_cart_item_code_patched";
	const MAX_INIT_ATTEMPTS = 200; // 200 * 50ms = 10s bounded wait for POS bundle

	function ensureCartItemCodeStyles() {
		if (typeof $ === "undefined") return;
		if ($("#" + STYLE_ID).length) return;

		$("head").append(`
			<style id="${STYLE_ID}">
				.point-of-sale-app .cart-item-wrapper .item-name-desc {
					min-width: 0;
				}
				.point-of-sale-app .cart-item-wrapper .item-name-desc > .item-name {
					overflow: hidden;
					text-overflow: ellipsis;
					white-space: nowrap;
				}
				.point-of-sale-app .cart-item-wrapper .item-name-desc > .jk-cart-item-code {
					display: flex;
					align-items: center;
					margin-top: 2px;
					min-width: 0;
					overflow: hidden;
				}
				.point-of-sale-app .cart-item-wrapper .jk-item-code-pill {
					font-family: var(--font-stack-monospace, ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace);
					font-size: var(--text-xs, 12px);
					font-weight: 600;
					line-height: 1.3;
					color: var(--text-muted, var(--gray-700, #4c5a67));
					background-color: var(--control-bg-on-gray, rgba(127, 127, 127, 0.09));
					border: 1px solid var(--border-color, var(--gray-300, #d1d8dd));
					border-radius: var(--border-radius-sm, 4px);
					padding: 1px 6px;
					max-width: 100%;
					overflow: hidden;
					text-overflow: ellipsis;
					white-space: nowrap;
					display: inline-block;
				}
			</style>
		`);
	}

	function escapeHtml(value) {
		if (
			typeof frappe !== "undefined" &&
			frappe.utils &&
			typeof frappe.utils.escape_html === "function"
		) {
			return frappe.utils.escape_html(value);
		}
		return String(value)
			.replace(/&/g, "&amp;")
			.replace(/</g, "&lt;")
			.replace(/>/g, "&gt;")
			.replace(/"/g, "&quot;")
			.replace(/'/g, "&#39;");
	}

	function resolveCartRow(cart, item_data, $item_to_update) {
		if ($item_to_update && $item_to_update.length) {
			return $item_to_update;
		}
		if (!cart || !cart.$cart_items_wrapper || !item_data || !item_data.name) {
			return $();
		}
		// Fast O(1) path: newly added rows are appended to the end of $cart_items_wrapper
		const $last = cart.$cart_items_wrapper.children(".cart-item-wrapper").last();
		if ($last.length && $last.attr("data-row-name") === item_data.name) {
			return $last;
		}
		return typeof cart.get_cart_item === "function" ? cart.get_cart_item(item_data) : $();
	}

	function replaceDescriptionWithItemCode($row, item_data) {
		if (!$row || !$row.length || !item_data) return;

		const $name_desc = $row.children(".item-name-desc");
		if (!$name_desc.length) return;

		// Remove ERPNext's description node (or any previous item code node) so description is replaced cleanly
		$name_desc.children(".item-desc").remove();

		const raw_code = item_data.item_code != null ? String(item_data.item_code).trim() : "";
		if (!raw_code) return;

		const escaped_code = escapeHtml(raw_code);
		$name_desc.append(
			`<div class="item-desc jk-cart-item-code" title="${escaped_code}">` +
				`<span class="jk-item-code-pill">${escaped_code}</span>` +
			`</div>`
		);
	}

	function retroApplyToExistingCart() {
		if (typeof window === "undefined" || !window.cur_pos || !window.cur_pos.cart) return;

		const cart = window.cur_pos.cart;
		if (!cart.$cart_items_wrapper || !cart.$cart_items_wrapper.length) return;

		const frm = cart.events && typeof cart.events.get_frm === "function" ? cart.events.get_frm() : null;
		const items = frm && frm.doc && Array.isArray(frm.doc.items) ? frm.doc.items : [];
		if (!items.length) return;

		// Build O(N) lookup map instead of nested loops
		const item_by_name = new Map();
		for (let i = 0; i < items.length; i++) {
			const row = items[i];
			if (row && row.name) {
				item_by_name.set(row.name, row);
			}
		}

		cart.$cart_items_wrapper.children(".cart-item-wrapper").each(function () {
			const $row = $(this);
			const row_name = $row.attr("data-row-name");
			const item_data = item_by_name.get(row_name);
			if (item_data) {
				replaceDescriptionWithItemCode($row, item_data);
			}
		});
	}

	let init_timer = null;

	function initPOSCartItemCode(attempt) {
		const current_attempt = attempt || 0;

		if (
			typeof erpnext === "undefined" ||
			!erpnext.PointOfSale ||
			!erpnext.PointOfSale.ItemCart
		) {
			if (current_attempt < MAX_INIT_ATTEMPTS) {
				init_timer = setTimeout(function () {
					initPOSCartItemCode(current_attempt + 1);
				}, 50);
			}
			return;
		}

		ensureCartItemCodeStyles();

		const ItemCart = erpnext.PointOfSale.ItemCart;
		if (!ItemCart.prototype[PATCH_FLAG]) {
			ItemCart.prototype[PATCH_FLAG] = true;

			const original_render_cart_item = ItemCart.prototype.render_cart_item;

			ItemCart.prototype.render_cart_item = function (item_data, $item_to_update) {
				const result = original_render_cart_item.apply(this, arguments);

				try {
					ensureCartItemCodeStyles();
					const $row = resolveCartRow(this, item_data, $item_to_update);
					replaceDescriptionWithItemCode($row, item_data);
				} catch (err) {
					console.error("POS Cart Item Code render error:", err);
				}

				return result;
			};
		}

		try {
			retroApplyToExistingCart();
		} catch (err) {
			console.error("POS Cart Item Code retro-apply error:", err);
		}
	}

	jahan_kodak.pos.init_cart_item_code = initPOSCartItemCode;

	initPOSCartItemCode(0);

	if (typeof $ !== "undefined") {
		$(document)
			.off("page-change.jk_pos_cart_item_code")
			.on("page-change.jk_pos_cart_item_code", function () {
				if (
					typeof frappe !== "undefined" &&
					typeof frappe.get_route_str === "function" &&
					frappe.get_route_str() === "point-of-sale"
				) {
					if (init_timer) {
						clearTimeout(init_timer);
						init_timer = null;
					}
					initPOSCartItemCode(0);
				}
			});
	}
})();
