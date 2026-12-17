/**
 * Jahan Kodak POS Recent Orders Cashier Filter
 *
 * Adds a Cashier filter dropdown above the Search and Status filters in
 * Point of Sale -> Recent Orders without modifying core ERPNext files.
 * - Cloud (Branch Sync Config.is_cloud = 1): lists all enabled System Users.
 * - Local Branch (is_cloud = 0): lists only users matching that branch's branch_id
 *   (and always defaults to the current logged-in POS user).
 */

frappe.provide("erpnext.PointOfSale");
frappe.provide("jahan_kodak.pos");

(function () {
	function ensureCashierFilterStyles() {
		if (typeof $ === "undefined") return;
		if ($("#jk-pos-recent-order-cashier-filter-style").length) return;

		$("head").append(`
			<style id="jk-pos-recent-order-cashier-filter-style">
				.point-of-sale-app > .past-order-list > .filter-section > .cashier-field {
					width: 100%;
					display: flex;
					align-items: center;
					margin-top: var(--margin-md);
					margin-bottom: var(--margin-xs);
				}
				.point-of-sale-app > .past-order-list > .filter-section > .search-field {
					margin-top: 0;
				}
			</style>
		`);
	}

	function formatInitialUserLabel(user_id) {
		const full_name =
			frappe.user && typeof frappe.user.full_name === "function"
				? frappe.user.full_name(user_id)
				: "";
		if (full_name && full_name.toLowerCase() !== String(user_id).toLowerCase()) {
			return `${full_name} (${user_id})`;
		}
		return user_id;
	}

	function mountCashierFilterOnInstance(instance) {
		if (!instance || !instance.$component || !instance.$component.length) return;

		ensureCashierFilterStyles();

		const $filter_section = instance.$component.find(".filter-section");
		if (!$filter_section.length) return;

		if (!$filter_section.find(".cashier-field").length) {
			const $search_field = $filter_section.find(".search-field");
			if ($search_field.length) {
				$search_field.before('<div class="cashier-field"></div>');
			} else {
				$filter_section.append('<div class="cashier-field"></div>');
			}
		}

		if (!instance.cashier_field) {
			instance.make_cashier_filter();
		}
	}

	function patchPastOrderList() {
		if (
			typeof erpnext === "undefined" ||
			!erpnext.PointOfSale ||
			!erpnext.PointOfSale.PastOrderList
		) {
			setTimeout(patchPastOrderList, 50);
			return;
		}

		const PastOrderList = erpnext.PointOfSale.PastOrderList;

		if (!PastOrderList.prototype.__jk_cashier_filter_patched) {
			PastOrderList.prototype.__jk_cashier_filter_patched = true;

			const original_prepare_dom = PastOrderList.prototype.prepare_dom;
			const original_make_filter_section = PastOrderList.prototype.make_filter_section;
			const original_toggle_component = PastOrderList.prototype.toggle_component;

			PastOrderList.prototype.prepare_dom = function () {
				ensureCashierFilterStyles();
				original_prepare_dom.apply(this, arguments);

				const $filter_section = this.$component.find(".filter-section");
				if ($filter_section.length && !$filter_section.find(".cashier-field").length) {
					const $search_field = $filter_section.find(".search-field");
					if ($search_field.length) {
						$search_field.before('<div class="cashier-field"></div>');
					} else {
						$filter_section.append('<div class="cashier-field"></div>');
					}
				}
			};

			PastOrderList.prototype.make_filter_section = function () {
				original_make_filter_section.apply(this, arguments);
				this.make_cashier_filter();
			};

			PastOrderList.prototype.get_selected_cashier = function () {
				const field_val = this.cashier_field ? this.cashier_field.get_value() : "";
				return field_val || this.selected_cashier || frappe.session.user;
			};

			PastOrderList.prototype.make_cashier_filter = function () {
				if (this.cashier_field) return;

				const me = this;
				const current_user = frappe.session.user;
				const $parent = this.$component.find(".cashier-field");
				if (!$parent.length) return;

				this.selected_cashier = current_user;
				this._cashier_options_loaded = false;
				this._loading_cashier_options = false;
				this._refresh_seq = this._refresh_seq || 0;

				const initial_options = [
					{
						label: frappe.utils.escape_html(formatInitialUserLabel(current_user)),
						value: current_user,
					},
				];

				this.cashier_field = frappe.ui.form.make_control({
					df: {
						label: __("Cashier"),
						fieldtype: "Select",
						options: initial_options,
						placeholder: __("Filter by cashier"),
						onchange: function () {
							const val = me.cashier_field.get_value();
							if (!val || val === me.selected_cashier) return;
							me.selected_cashier = val;
							if (me.$component && me.$component.is(":visible")) {
								me.refresh_list();
							}
						},
					},
					parent: $parent,
					render_input: true,
				});

				this.cashier_field.toggle_label(false);
				this.cashier_field.set_input(current_user);

				this.load_cashier_options();
			};

			PastOrderList.prototype.load_cashier_options = function () {
				if (this._loading_cashier_options || !this.cashier_field) return;

				const me = this;
				this._loading_cashier_options = true;

				frappe.call({
					method: "jahan_kodak.api.pos_recent_orders.get_cashier_filter_options",
					callback: (response) => {
						me._loading_cashier_options = false;
						const data = response && response.message;
						if (!data || !Array.isArray(data.cashiers) || !data.cashiers.length) {
							return;
						}

						me._cashier_options_loaded = true;

						const options = data.cashiers.map((c) => ({
							label: frappe.utils.escape_html(c.label || c.value),
							value: c.value,
						}));
						const valid_values = data.cashiers.map((c) => c.value);
						const default_user = data.current_user || frappe.session.user;

						const prev_cashier = me.selected_cashier;
						let target_cashier = prev_cashier;
						if (!target_cashier || !valid_values.includes(target_cashier)) {
							target_cashier = valid_values.includes(default_user)
								? default_user
								: valid_values[0];
						}

						me.cashier_field.df.options = options;
						me.cashier_field.last_options = null;
						me.cashier_field.set_input(target_cashier);
						me.selected_cashier = target_cashier;

						if (target_cashier !== prev_cashier && me.$component && me.$component.is(":visible")) {
							me.refresh_list();
						}
					},
					error: () => {
						me._loading_cashier_options = false;
					},
				});
			};

			PastOrderList.prototype.refresh_list = function () {
				frappe.dom.freeze();
				this.events.reset_summary();

				const search_term = this.search_field.get_value();
				const status = this.status_field.get_value();
				const cashier = this.get_selected_cashier();

				this._refresh_seq = (this._refresh_seq || 0) + 1;
				const req_seq = this._refresh_seq;

				this.$invoices_container.html("");

				return frappe.call({
					method: "erpnext.selling.page.point_of_sale.point_of_sale.get_past_order_list",
					freeze: true,
					args: { search_term, status, cashier },
					callback: (response) => {
						frappe.dom.unfreeze();
						if (req_seq !== this._refresh_seq) return;
						const invoices = (response && response.message) || [];
						this.$invoices_container.html("");
						invoices.forEach((invoice) => {
							const invoice_html = this.get_invoice_html(invoice);
							this.$invoices_container.append(invoice_html);
						});
					},
					error: () => {
						frappe.dom.unfreeze();
					},
				});
			};

			PastOrderList.prototype.toggle_component = function (show) {
				if (show) {
					mountCashierFilterOnInstance(this);
					this.load_cashier_options();
				}
				return original_toggle_component.apply(this, arguments);
			};
		}

		// Retro-mount cleanly if cur_pos.recent_order_list was already instantiated before this script ran
		if (window.cur_pos && window.cur_pos.recent_order_list) {
			mountCashierFilterOnInstance(window.cur_pos.recent_order_list);
		}
	}

	patchPastOrderList();

	if (typeof $ !== "undefined") {
		$(document).on("page-change", function () {
			if (frappe.get_route_str && frappe.get_route_str() === "point-of-sale") {
				patchPastOrderList();
			}
		});
	}
})();
