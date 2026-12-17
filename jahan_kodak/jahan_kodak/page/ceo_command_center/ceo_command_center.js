/* global frappe, __, echarts */

function _guard_dashboard_route_access() {
	const bootCfg = window.frappe && frappe.boot && frappe.boot.ceo_command_center;
	if (bootCfg && bootCfg.can_access === false) {
		frappe.show_alert({
			message: __("You do not have permission to access Dashboards."),
			indicator: "red",
		});
		frappe.set_route("");
		return false;
	}
	return true;
}

frappe.pages["ceo-command-center"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Dashboards"),
		single_column: true,
	});

	// Hide redundant default Frappe page header chrome so our bespoke masthead owns the layout cleanly
	$(wrapper).find(".page-head").hide();

	if (!_guard_dashboard_route_access()) return;

	wrapper.ceo_controller = new CEOCommandCenter(page, wrapper);
	wrapper.ceo_controller.init();
};

frappe.pages["ceo-command-center"].on_page_show = function (wrapper) {
	if (!_guard_dashboard_route_access()) return;
	if (wrapper.ceo_controller && wrapper.ceo_controller.initialized) {
		wrapper.ceo_controller.handle_route_show();
	}
};

class CEOCommandCenter {
	constructor(page, wrapper) {
		this.page = page;
		this.wrapper = wrapper;
		this.initialized = false;
		this.context = null;
		this.active_tab = "executive_overview";
		this.overview_data = null;
		this.pnl_data = null;
		this.inventory_data = null;
		this.sales_pos_data = null;
		this.leaderboard_sort = "net_revenue";
		this.inv_wh_metric = "stock_value";
		this.inv_breakdown_dim = "item_group";
		this.inv_wh_sort = "stock_value";
		this.inv_exc_filter = "all";
		this.sp_traj_overlay = "bills";
		this.sp_heat_metric = "sales";
		this.sp_rank_view = "branch";
		this.sp_rank_sort = "net_sales";
		this.sp_right_view = "customers";
		this.treasury_data = null;
		this.tr_breakdown_dim = "currency";
		this.tr_active_only = false;
		this.pw_data = null;
		this.pw_focus = "all";
		this.pw_po_filter = "all";
		this.pw_mr_filter = "all";
		this.pw_hr_dim = "branch";
		this.echarts_instances = [];
		this.echarts_ready = false;

		this.state = {
			company: "",
			preset: "mtd",
			from_date: "",
			to_date: "",
			compare_mode: "previous_period",
			selected_branches: [], // empty = all authorized branches
			expense_group: "",
			include_cogs: false,
			expense_search: "",
			inv_parent_warehouse: "",
			inv_warehouse_type: "",
			inv_item_group: "",
			inv_pos_scope: "all",
			inv_wh_search: "",
			sp_channel: "all",
			sp_pos_profile: "",
			sp_customer_group: "",
			tr_account_type: "all",
			tr_currency: "",
			tr_account_group: "",
			tr_acc_search: "",
			pw_supplier_group: "",
			pw_department: "",
			pw_po_search: "",
		};
	}

	async init() {
		this.render_shell();
		try {
			await Promise.all([this.load_echarts(), this.load_context()]);
		} catch (err) {
			return;
		}
		this.bind_resize_observer();
		this.initialized = true;
		await this.load_active_tab();
	}

	get_requested_tab() {
		if (frappe.route_options && frappe.route_options.tab) {
			const t = String(frappe.route_options.tab).trim();
			delete frappe.route_options.tab;
			if (t) return t;
		}
		const route = frappe.get_route ? frappe.get_route() : [];
		if (route && route.length >= 2 && route[1]) {
			return String(route[1]).trim();
		}
		const argTab = frappe.utils && frappe.utils.get_url_arg ? frappe.utils.get_url_arg("tab") : "";
		return (argTab || "").trim();
	}

	apply_requested_tab(showDeniedNotice = true) {
		const allowedKeys = (this.context?.allowed_tabs || []).map((t) => t.key);
		if (!allowedKeys.length) return;

		const requested = this.get_requested_tab();
		if (requested) {
			if (allowedKeys.includes(requested)) {
				this.active_tab = requested;
			} else {
				this.active_tab = this.context.default_tab || allowedKeys[0];
				if (showDeniedNotice) {
					frappe.show_alert({
						message: __("You do not have permission to view that dashboard tab."),
						indicator: "orange",
					});
				}
				if (window.history && window.history.replaceState) {
					window.history.replaceState(null, "", `/app/ceo-command-center/${this.active_tab}`);
				}
			}
		} else if (!allowedKeys.includes(this.active_tab)) {
			this.active_tab = this.context.default_tab || allowedKeys[0];
		}
	}

	async handle_route_show() {
		if (!this.context) return;
		this.apply_requested_tab(true);
		this.render_tabs();
		await this.load_active_tab();
	}

	load_echarts() {
		return new Promise((resolve) => {
			if (window.echarts) {
				this.echarts_ready = true;
				resolve();
				return;
			}
			frappe.require("/assets/jahan_kodak/js/vendor/echarts.min.js", () => {
				this.echarts_ready = Boolean(window.echarts);
				resolve();
			});
		});
	}

	render_shell() {
		this.$root = $(`
			<div class="ceo-shell">
				<header class="ceo-masthead">
					<div class="ceo-masthead-top">
						<div>
							<div class="ceo-eyebrow" data-el="eyebrow">${__("ANALYTICS & DASHBOARDS")}</div>
							<h1 class="ceo-title">${__("Business Dashboards")}</h1>
							<p class="ceo-subtitle" data-el="subtitle">${__("Initializing dashboards...")}</p>
						</div>
						<div class="ceo-masthead-actions" data-el="masthead-actions">
							<button type="button" class="ceo-btn" data-action="open-financials">
								${__("Financial Statements")}
							</button>
							<button type="button" class="ceo-btn" data-action="print">
								${__("Print Brief")}
							</button>
							<button type="button" class="ceo-btn ceo-btn-primary" data-action="refresh">
								${__("Refresh")}
							</button>
						</div>
					</div>
					<nav class="ceo-tabs-rail" data-el="tabs-rail" role="tablist"></nav>
				</header>

				<section class="ceo-filter-bar" data-el="filter-bar">
					<div class="ceo-filter-row">
						<div class="ceo-filter-cluster">
							<span class="ceo-field-label">${__("Entity")}</span>
							<select class="ceo-select" data-filter="company"></select>

							<div class="ceo-preset-group" data-el="presets">
								<button type="button" class="ceo-preset-btn" data-preset="today">${__("Today")}</button>
								<button type="button" class="ceo-preset-btn" data-preset="last_7d">${__("7D")}</button>
								<button type="button" class="ceo-preset-btn active" data-preset="mtd">${__("MTD")}</button>
								<button type="button" class="ceo-preset-btn" data-preset="last_month">${__("Last Mo")}</button>
								<button type="button" class="ceo-preset-btn" data-preset="qtd">${__("QTD")}</button>
								<button type="button" class="ceo-preset-btn" data-preset="ytd">${__("YTD")}</button>
							</div>
						</div>

						<div class="ceo-filter-cluster">
							<input type="date" class="ceo-date-input" data-filter="from_date" />
							<span style="color:#94a3b8;font-size:12px;">&rarr;</span>
							<input type="date" class="ceo-date-input" data-filter="to_date" />
							<select class="ceo-select" data-filter="compare_mode">
								<option value="previous_period">${__("vs. Previous Period")}</option>
								<option value="last_year">${__("vs. Last Year (YoY)")}</option>
							</select>
						</div>
					</div>
					<div class="ceo-branch-row" data-el="branch-pills"></div>
				</section>

				<main data-el="workspace"></main>
			</div>
		`);

		$(this.page.body).empty().append(this.$root);
		this.bind_events();
	}

	bind_events() {
		this.$root.on("click", '[data-action="refresh"]', () => this.load_active_tab());
		this.$root.on("click", '[data-action="print"]', () => window.print());
		this.$root.on("click", '[data-action="open-financials"]', () =>
			frappe.set_route("branch-financial-statements")
		);
		this.$root.on("click", '[data-action="open-access-settings"]', () =>
			frappe.set_route("Form", "CEO Dashboard Access")
		);

		this.$root.on("click", ".ceo-tab-btn", (e) => {
			const key = $(e.currentTarget).attr("data-tab");
			if (!key || key === this.active_tab) return;
			this.active_tab = key;
			if (window.history && window.history.replaceState) {
				window.history.replaceState(null, "", `/app/ceo-command-center/${key}`);
			}
			this.render_tabs();
			this.load_active_tab();
		});

		this.$root.find('[data-filter="company"]').on("change", async (e) => {
			this.state.company = $(e.currentTarget).val();
			this.state.selected_branches = [];
			this.state.expense_group = "";
			this.state.expense_search = "";
			this.state.inv_parent_warehouse = "";
			this.state.inv_warehouse_type = "";
			this.state.inv_item_group = "";
			this.state.inv_pos_scope = "all";
			this.state.inv_wh_search = "";
			this.state.sp_channel = "all";
			this.state.sp_pos_profile = "";
			this.state.sp_customer_group = "";
			this.state.tr_account_type = "all";
			this.state.tr_currency = "";
			this.state.tr_account_group = "";
			this.state.tr_acc_search = "";
			this.state.pw_supplier_group = "";
			this.state.pw_department = "";
			this.state.pw_po_search = "";
			await this.load_context(this.state.company);
			this.load_active_tab();
		});

		this.$root.on("click", ".ceo-preset-btn", (e) => {
			const preset = $(e.currentTarget).attr("data-preset");
			this.state.preset = preset;
			this.$root.find(".ceo-preset-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.load_active_tab();
		});

		this.$root.find('[data-filter="from_date"], [data-filter="to_date"]').on("change", () => {
			this.state.preset = "custom";
			this.state.from_date = this.$root.find('[data-filter="from_date"]').val();
			this.state.to_date = this.$root.find('[data-filter="to_date"]').val();
			this.$root.find(".ceo-preset-btn").removeClass("active");
			this.load_active_tab();
		});

		this.$root.find('[data-filter="compare_mode"]').on("change", (e) => {
			this.state.compare_mode = $(e.currentTarget).val();
			this.load_active_tab();
		});

		this.$root.on("click", ".ceo-pill[data-branch]", (e) => {
			const $btn = $(e.currentTarget);
			if ($btn.hasClass("locked")) return;
			const val = $btn.attr("data-branch");
			if (val === "__ALL__") {
				this.state.selected_branches = [];
			} else {
				const idx = this.state.selected_branches.indexOf(val);
				if (idx >= 0) this.state.selected_branches.splice(idx, 1);
				else this.state.selected_branches.push(val);
			}
			this.render_branch_pills();
			this.load_active_tab();
		});

		this.$root.on("click", ".ceo-sort-btn", (e) => {
			const key = $(e.currentTarget).attr("data-sort");
			if (!key) return;
			this.leaderboard_sort = key;
			this.render_branch_leaderboard();
		});

		this.$root.on("click", ".ceo-lb-row[data-branch-key]", (e) => {
			const bk = $(e.currentTarget).attr("data-branch-key");
			if (!bk || this.context?.is_branch_restricted) return;
			if (this.state.selected_branches.length === 1 && this.state.selected_branches[0] === bk) {
				this.state.selected_branches = [];
			} else {
				this.state.selected_branches = [bk];
			}
			this.render_branch_pills();
			this.load_active_tab();
		});

		this.$root.on("click", ".ceo-watch-item[data-route]", (e) => {
			const raw = $(e.currentTarget).attr("data-route");
			if (!raw) return;
			try {
				const route = JSON.parse(raw);
				if (Array.isArray(route) && route.length) {
					frappe.set_route(...route);
				}
			} catch (err) {
				console.error(err);
			}
		});

		// Dashboard 2 (P&L & Expenses) delegated controls
		this.$root.on("change", '[data-pnl-filter="expense_group"]', (e) => {
			this.state.expense_group = $(e.currentTarget).val() || "";
			this.load_pnl_expenses();
		});

		this.$root.on("click", ".ceo-cogs-btn", (e) => {
			const val = $(e.currentTarget).attr("data-include-cogs") === "1";
			if (val === this.state.include_cogs) return;
			this.state.include_cogs = val;
			this.load_pnl_expenses();
		});

		this.$root.on("input", '[data-pnl-action="search-expense"]', (e) => {
			this.state.expense_search = ($(e.currentTarget).val() || "").trim().toLowerCase();
			this.render_pnl_expense_ledger();
		});

		this.$root.on("click", ".ceo-exp-row[data-account]", (e) => {
			const account = $(e.currentTarget).attr("data-account");
			if (!account) return;
			const m = this.pnl_data?.meta || {};
			const routeOpts = {
				company: m.company || this.state.company,
				account: [account],
				from_date: m.from_date || this.state.from_date,
				to_date: m.to_date || this.state.to_date,
			};
			if (
				this.state.selected_branches.length === 1 &&
				this.state.selected_branches[0] !== this.context?.unassigned_key
			) {
				routeOpts.branch = [this.state.selected_branches[0]];
			}
			frappe.route_options = routeOpts;
			frappe.set_route("query-report", "General Ledger");
		});

		// Dashboard 3 (Inventory & Warehouses) delegated controls
		this.$root.on("change", '[data-inv-filter="parent_warehouse"]', (e) => {
			this.state.inv_parent_warehouse = $(e.currentTarget).val() || "";
			this.load_inventory_warehouses();
		});

		this.$root.on("change", '[data-inv-filter="warehouse_type"]', (e) => {
			this.state.inv_warehouse_type = $(e.currentTarget).val() || "";
			this.load_inventory_warehouses();
		});

		this.$root.on("change", '[data-inv-filter="item_group"]', (e) => {
			this.state.inv_item_group = $(e.currentTarget).val() || "";
			this.load_inventory_warehouses();
		});

		this.$root.on("click", ".ceo-pos-scope-btn", (e) => {
			const val = $(e.currentTarget).attr("data-pos-scope") || "all";
			if (val === this.state.inv_pos_scope) return;
			this.state.inv_pos_scope = val;
			this.load_inventory_warehouses();
		});

		this.$root.on("click", ".ceo-inv-metric-btn", (e) => {
			const val = $(e.currentTarget).attr("data-inv-metric");
			if (!val || val === this.inv_wh_metric) return;
			this.inv_wh_metric = val;
			this.$root.find(".ceo-inv-metric-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_inv_warehouse_chart();
		});

		this.$root.on("click", ".ceo-inv-dim-btn", (e) => {
			const val = $(e.currentTarget).attr("data-inv-dim");
			if (!val || val === this.inv_breakdown_dim) return;
			this.inv_breakdown_dim = val;
			this.$root.find(".ceo-inv-dim-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_inv_breakdown_chart();
		});

		this.$root.on("click", ".ceo-inv-sort-btn", (e) => {
			const val = $(e.currentTarget).attr("data-inv-sort");
			if (!val || val === this.inv_wh_sort) return;
			this.inv_wh_sort = val;
			this.$root.find(".ceo-inv-sort-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_inv_warehouse_matrix();
		});

		this.$root.on("input", '[data-inv-action="search-warehouse"]', (e) => {
			this.state.inv_wh_search = ($(e.currentTarget).val() || "").trim().toLowerCase();
			this.render_inv_warehouse_matrix();
		});

		this.$root.on("click", ".ceo-inv-exc-btn", (e) => {
			const val = $(e.currentTarget).attr("data-inv-exc") || "all";
			if (val === this.inv_exc_filter) return;
			this.inv_exc_filter = val;
			this.$root.find(".ceo-inv-exc-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_inv_exceptions();
		});

		this.$root.on("click", ".ceo-wh-row[data-warehouse]", (e) => {
			const wh = $(e.currentTarget).attr("data-warehouse");
			if (!wh) return;
			const m = this.inventory_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				warehouse: [wh],
				from_date: m.from_date || this.state.from_date,
				to_date: m.as_of_date || m.to_date || this.state.to_date,
			};
			frappe.set_route("query-report", "Stock Balance");
		});

		this.$root.on("click", ".ceo-item-row[data-item-code]", (e) => {
			const itemCode = $(e.currentTarget).attr("data-item-code");
			const wh = $(e.currentTarget).attr("data-warehouse") || "";
			if (!itemCode) return;
			const m = this.inventory_data?.meta || {};
			const routeOpts = {
				company: m.company || this.state.company,
				item_code: [itemCode],
				from_date: m.from_date || this.state.from_date,
				to_date: m.as_of_date || m.to_date || this.state.to_date,
			};
			if (wh) routeOpts.warehouse = [wh];
			frappe.route_options = routeOpts;
			frappe.set_route("query-report", "Stock Ledger");
		});

		// Dashboard 4 (Branch Sales & POS) delegated controls
		this.$root.on("click", ".ceo-sp-channel-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-channel") || "all";
			if (val === this.state.sp_channel) return;
			this.state.sp_channel = val;
			this.load_branch_sales_pos();
		});

		this.$root.on("change", '[data-sp-filter="pos_profile"]', (e) => {
			this.state.sp_pos_profile = $(e.currentTarget).val() || "";
			this.load_branch_sales_pos();
		});

		this.$root.on("change", '[data-sp-filter="customer_group"]', (e) => {
			this.state.sp_customer_group = $(e.currentTarget).val() || "";
			this.load_branch_sales_pos();
		});

		this.$root.on("click", ".ceo-sp-overlay-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-overlay");
			if (!val || val === this.sp_traj_overlay) return;
			this.sp_traj_overlay = val;
			this.$root.find(".ceo-sp-overlay-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_sp_trajectory_chart();
		});

		this.$root.on("click", ".ceo-sp-heat-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-heat");
			if (!val || val === this.sp_heat_metric) return;
			this.sp_heat_metric = val;
			this.$root.find(".ceo-sp-heat-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_sp_heatmap_chart();
		});

		this.$root.on("click", ".ceo-sp-rankview-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-rankview");
			if (!val || val === this.sp_rank_view) return;
			this.sp_rank_view = val;
			this.$root.find(".ceo-sp-rankview-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_sp_ranking_table();
		});

		this.$root.on("click", ".ceo-sp-ranksort-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-ranksort");
			if (!val || val === this.sp_rank_sort) return;
			this.sp_rank_sort = val;
			this.$root.find(".ceo-sp-ranksort-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_sp_ranking_table();
		});

		this.$root.on("click", ".ceo-sp-right-btn", (e) => {
			const val = $(e.currentTarget).attr("data-sp-right");
			if (!val || val === this.sp_right_view) return;
			this.sp_right_view = val;
			this.$root.find(".ceo-sp-right-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_sp_right_panel();
		});

		this.$root.on("click", ".ceo-pp-row[data-pos-profile]", (e) => {
			const pp = $(e.currentTarget).attr("data-pos-profile");
			if (!pp || pp === "__DIRECT__") return;
			this.state.sp_pos_profile = this.state.sp_pos_profile === pp ? "" : pp;
			this.load_branch_sales_pos();
		});

		this.$root.on("click", ".ceo-cashier-row[data-user]", (e) => {
			const user = $(e.currentTarget).attr("data-user");
			if (!user) return;
			const m = this.sales_pos_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				owner: user,
				docstatus: 1,
			};
			frappe.set_route("List", "POS Invoice");
		});

		this.$root.on("click", ".ceo-cust-row[data-customer]", (e) => {
			const customer = $(e.currentTarget).attr("data-customer");
			if (!customer) return;
			const m = this.sales_pos_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				customer,
				docstatus: 1,
			};
			frappe.set_route("List", "Sales Invoice");
		});

		this.$root.on("click", ".ceo-ig-row[data-item-group]", (e) => {
			const ig = $(e.currentTarget).attr("data-item-group");
			if (!ig) return;
			const m = this.sales_pos_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				item_group: ig,
				from_date: m.from_date || this.state.from_date,
				to_date: m.to_date || this.state.to_date,
			};
			frappe.set_route("query-report", "Item-wise Sales Register");
		});

		// Dashboard 5 (Cash & Treasury) delegated controls
		this.$root.on("click", ".ceo-tr-type-btn", (e) => {
			const val = $(e.currentTarget).attr("data-tr-type") || "all";
			if (val === this.state.tr_account_type) return;
			this.state.tr_account_type = val;
			this.load_cash_treasury();
		});

		this.$root.on("change", '[data-tr-filter="currency"]', (e) => {
			this.state.tr_currency = $(e.currentTarget).val() || "";
			this.load_cash_treasury();
		});

		this.$root.on("change", '[data-tr-filter="account_group"]', (e) => {
			this.state.tr_account_group = $(e.currentTarget).val() || "";
			this.load_cash_treasury();
		});

		this.$root.on("click", ".ceo-tr-dim-btn", (e) => {
			const val = $(e.currentTarget).attr("data-tr-dim");
			if (!val || val === this.tr_breakdown_dim) return;
			this.tr_breakdown_dim = val;
			this.$root.find(".ceo-tr-dim-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_tr_breakdown_chart();
		});

		this.$root.on("click", ".ceo-tr-active-btn", (e) => {
			const val = $(e.currentTarget).attr("data-tr-active") === "1";
			if (val === this.tr_active_only) return;
			this.tr_active_only = val;
			this.$root.find(".ceo-tr-active-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_tr_account_matrix();
		});

		this.$root.on("input", '[data-tr-action="search-account"]', (e) => {
			this.state.tr_acc_search = ($(e.currentTarget).val() || "").trim().toLowerCase();
			this.render_tr_account_matrix();
		});

		this.$root.on("click", ".ceo-tr-acc-row[data-account]", (e) => {
			const account = $(e.currentTarget).attr("data-account");
			if (!account) return;
			const m = this.treasury_data?.meta || {};
			const routeOpts = {
				company: m.company || this.state.company,
				account: [account],
				from_date: m.from_date || this.state.from_date,
				to_date: m.to_date || this.state.to_date,
			};
			if (
				this.state.selected_branches.length === 1 &&
				this.state.selected_branches[0] !== this.context?.unassigned_key
			) {
				routeOpts.branch = [this.state.selected_branches[0]];
			}
			frappe.route_options = routeOpts;
			frappe.set_route("query-report", "General Ledger");
		});

		this.$root.on("click", ".ceo-ar-row[data-party]", (e) => {
			const party = $(e.currentTarget).attr("data-party");
			if (!party) return;
			const m = this.treasury_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				party_type: "Customer",
				party: [party],
			};
			frappe.set_route("query-report", "Accounts Receivable");
		});

		this.$root.on("click", ".ceo-ap-row[data-party]", (e) => {
			const party = $(e.currentTarget).attr("data-party");
			if (!party) return;
			const m = this.treasury_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				party_type: "Supplier",
				party: [party],
			};
			frappe.set_route("query-report", "Accounts Payable");
		});

		// Dashboard 6 (Procurement & Workforce) delegated controls
		this.$root.on("click", ".ceo-pw-focus-btn", (e) => {
			const val = $(e.currentTarget).attr("data-pw-focus") || "all";
			if (val === this.pw_focus) return;
			this.pw_focus = val;
			this.$root.find(".ceo-pw-focus-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.apply_pw_focus();
		});

		this.$root.on("change", '[data-pw-filter="supplier_group"]', (e) => {
			this.state.pw_supplier_group = $(e.currentTarget).val() || "";
			this.load_procurement_workforce();
		});

		this.$root.on("change", '[data-pw-filter="department"]', (e) => {
			this.state.pw_department = $(e.currentTarget).val() || "";
			this.load_procurement_workforce();
		});

		this.$root.on("click", ".ceo-pw-po-btn", (e) => {
			const val = $(e.currentTarget).attr("data-pw-po") || "all";
			if (val === this.pw_po_filter) return;
			this.pw_po_filter = val;
			this.$root.find(".ceo-pw-po-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_pw_open_pos();
		});

		this.$root.on("input", '[data-pw-action="search-po"]', (e) => {
			this.state.pw_po_search = ($(e.currentTarget).val() || "").trim().toLowerCase();
			this.render_pw_open_pos();
		});

		this.$root.on("click", ".ceo-pw-mr-btn", (e) => {
			const val = $(e.currentTarget).attr("data-pw-mr") || "all";
			if (val === this.pw_mr_filter) return;
			this.pw_mr_filter = val;
			this.$root.find(".ceo-pw-mr-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_pw_pending_mrs();
		});

		this.$root.on("click", ".ceo-pw-hrdim-btn", (e) => {
			const val = $(e.currentTarget).attr("data-pw-hrdim") || "branch";
			if (val === this.pw_hr_dim) return;
			this.pw_hr_dim = val;
			this.$root.find(".ceo-pw-hrdim-btn").removeClass("active");
			$(e.currentTarget).addClass("active");
			this.render_pw_hr_chart();
		});

		this.$root.on("click", ".ceo-po-row[data-po]", (e) => {
			const name = $(e.currentTarget).attr("data-po");
			if (name) frappe.set_route("Form", "Purchase Order", name);
		});

		this.$root.on("click", ".ceo-mr-row[data-mr]", (e) => {
			const name = $(e.currentTarget).attr("data-mr");
			if (name) frappe.set_route("Form", "Material Request", name);
		});

		this.$root.on("click", ".ceo-ec-row[data-ec]", (e) => {
			const name = $(e.currentTarget).attr("data-ec");
			if (name) frappe.set_route("Form", "Expense Claim", name);
		});
	}

	bind_resize_observer() {
		this._on_resize = () => {
			this.echarts_instances.forEach((inst) => {
				try {
					inst && inst.resize();
				} catch (e) {
					// ignore disposed chart
				}
			});
		};
		window.addEventListener("resize", this._on_resize);
	}

	dispose_charts() {
		this.echarts_instances.forEach((inst) => {
			try {
				inst && inst.dispose();
			} catch (e) {
				// ignore
			}
		});
		this.echarts_instances = [];
	}

	async load_context(companyOverride) {
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.common.get_command_center_context",
				args: companyOverride ? { company: companyOverride } : {},
			});
			this.context = res.message || {};
		} catch (err) {
			frappe.show_alert({
				message: __("You do not have permission to view these Dashboards."),
				indicator: "red",
			});
			frappe.set_route("");
			throw err;
		}

		// Admin-only Tab Permissions shortcut button
		const $actions = this.$root.find('[data-el="masthead-actions"]');
		$actions.find('[data-action="open-access-settings"]').remove();
		if (this.context.is_admin) {
			$actions.prepend(
				`<button type="button" class="ceo-btn" data-action="open-access-settings">${__("Tab Permissions")}</button>`
			);
		}

		const $company = this.$root.find('[data-filter="company"]').empty();
		(this.context.companies || []).forEach((c) => {
			$company.append($("<option>").val(c).text(c));
		});
		this.state.company = this.context.company || "";
		$company.val(this.state.company);

		if (!this.state.from_date) this.state.from_date = this.context.default_from_date;
		if (!this.state.to_date) this.state.to_date = this.context.default_to_date;
		this.$root.find('[data-filter="from_date"]').val(this.state.from_date);
		this.$root.find('[data-filter="to_date"]').val(this.state.to_date);

		this.apply_requested_tab(true);

		this.$root
			.find('[data-el="eyebrow"]')
			.text(`${(this.state.company || "JAHAN KODAK").toUpperCase()}  •  ${__("ANALYTICS & DASHBOARDS")}`);

		this.render_tabs();
		this.render_branch_pills();
	}

	render_tabs() {
		const $rail = this.$root.find('[data-el="tabs-rail"]').empty();
		(this.context?.allowed_tabs || []).forEach((tab) => {
			const isActive = tab.key === this.active_tab;
			const badge = tab.ready ? "" : `<span class="ceo-tab-badge">${__("Next")}</span>`;
			$rail.append(`
				<button
					type="button"
					class="ceo-tab-btn ${isActive ? "active" : ""}"
					data-tab="${frappe.utils.escape_html(tab.key)}"
					role="tab"
					aria-selected="${isActive ? "true" : "false"}"
				>
					<span>${frappe.utils.escape_html(tab.short_label || tab.label)}</span>
					${badge}
				</button>
			`);
		});
	}

	render_branch_pills() {
		const $row = this.$root.find('[data-el="branch-pills"]').empty();
		if (!this.context) return;

		$row.append(`<span class="ceo-field-label" style="margin-right:4px;">${__("Branch Scope")}</span>`);
		const opts = this.context.branch_options || [];
		const lockedSingle = this.context.is_branch_restricted && opts.length === 1;

		if (!lockedSingle) {
			const allActive = this.state.selected_branches.length === 0;
			const allLabel = this.context.can_view_all_branches ? __("All Branches") : __("All Permitted");
			$row.append(
				`<button type="button" class="ceo-pill ${allActive ? "active" : ""}" data-branch="__ALL__">${frappe.utils.escape_html(allLabel)}</button>`
			);
		}

		opts.forEach((opt) => {
			const active = lockedSingle || this.state.selected_branches.includes(opt.value);
			const isUnassigned = opt.value === this.context.unassigned_key;
			const cls = [
				"ceo-pill",
				active ? "active" : "",
				isUnassigned ? "unassigned" : "",
				lockedSingle ? "locked" : "",
			]
				.filter(Boolean)
				.join(" ");
			$row.append(
				`<button type="button" class="${cls}" data-branch="${frappe.utils.escape_html(opt.value)}">${frappe.utils.escape_html(opt.label)}</button>`
			);
		});
	}

	async load_active_tab() {
		if (!this.context) return;
		this.dispose_charts();

		const tabObj = (this.context.allowed_tabs || []).find((t) => t.key === this.active_tab);
		if (!tabObj) return;

		if (!tabObj.ready) {
			this.render_coming_soon(tabObj);
			return;
		}

		if (this.active_tab === "executive_overview") {
			await this.load_executive_overview();
		} else if (this.active_tab === "pnl_expenses") {
			await this.load_pnl_expenses();
		} else if (this.active_tab === "inventory_warehouses") {
			await this.load_inventory_warehouses();
		} else if (this.active_tab === "branch_sales_pos") {
			await this.load_branch_sales_pos();
		} else if (this.active_tab === "cash_treasury") {
			await this.load_cash_treasury();
		} else if (this.active_tab === "procurement_workforce") {
			await this.load_procurement_workforce();
		}
	}

	render_coming_soon(tabObj) {
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-coming-card">
				<div class="ceo-eyebrow" style="margin-bottom:8px;">${__("PHASED EXECUTIVE ROLLOUT")}</div>
				<h3>${frappe.utils.escape_html(tabObj.label)}</h3>
				<p>${frappe.utils.escape_html(tabObj.description || "")}</p>
				<button type="button" class="ceo-btn ceo-btn-primary" data-action="back-overview">
					${__("Return to Executive Overview")}
				</button>
			</div>
		`);
		this.$root.find('[data-action="back-overview"]').on("click", () => {
			this.active_tab = "executive_overview";
			this.render_tabs();
			this.load_active_tab();
		});
	}

	render_overview_skeleton() {
		const cardSkel = Array(6)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:45%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
		`);
	}

	async load_executive_overview() {
		this.render_overview_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.overview.get_executive_overview",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					compare_mode: this.state.compare_mode,
					branches: JSON.stringify(this.state.selected_branches),
				},
			});
			this.overview_data = res.message;
			const m = this.overview_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);

			this.render_overview();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(`<div class="ceo-coming-card"><h3>${__("Unable to Load Overview")}</h3><p>${__("Please verify your permissions or refresh.")}</p></div>`);
			console.error(err);
		}
	}

	render_overview() {
		const d = this.overview_data;
		const m = d.meta || {};
		const cur = m.currency || "AFN";

		this.$root.find('[data-el="subtitle"]').html(`
			<span><strong>${frappe.utils.escape_html(m.from_date)}</strong> &rarr; <strong>${frappe.utils.escape_html(m.to_date)}</strong></span>
			<span class="ceo-dot-sep">&bull;</span>
			<span>${frappe.utils.escape_html(m.compare_label)} (${frappe.utils.escape_html(m.compare_from_date)} &rarr; ${frappe.utils.escape_html(m.compare_to_date)})</span>
			<span class="ceo-dot-sep">&bull;</span>
			<span>${__("Currency")}: <strong>${frappe.utils.escape_html(cur)}</strong></span>
		`);

		this.$root.find('[data-el="workspace"]').html(`
			<section class="ceo-kpi-grid" data-el="kpi-grid"></section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Revenue, Total Costs & Net Profit")}</h3>
							<p class="ceo-panel-sub">${frappe.utils.escape_html(d.trajectory?.granularity || "Daily")} ${__("trajectory in")} ${frappe.utils.escape_html(cur)}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="trajectory"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Profit & Loss Bridge")}</h3>
							<p class="ceo-panel-sub">${__("From Gross Sales to bottom-line Net Profit")}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="waterfall"></div>
					</div>
				</div>
			</section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Most Active Branches — Ranked Top to Bottom")}</h3>
							<p class="ceo-panel-sub">${__("Click any branch row to filter the entire command center")}</p>
						</div>
						<div class="ceo-sort-pills" data-el="lb-sort">
							<button type="button" class="ceo-sort-btn active" data-sort="net_revenue">${__("Revenue")}</button>
							<button type="button" class="ceo-sort-btn" data-sort="net_profit">${__("Net Profit")}</button>
							<button type="button" class="ceo-sort-btn" data-sort="total_invoices">${__("Invoices")}</button>
							<button type="button" class="ceo-sort-btn" data-sort="net_margin_pct">${__("Margin %")}</button>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="leaderboard"></div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Executive Attention & Risk Watchlist")}</h3>
							<p class="ceo-panel-sub">${__("Live operational exceptions requiring action")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" data-el="watchlist"></div>
				</div>
			</section>
		`);

		this.render_kpi_cards();
		this.render_trajectory_chart();
		this.render_waterfall_chart();
		this.render_branch_leaderboard();
		this.render_watchlist();
	}

	render_kpi_cards() {
		const $grid = this.$root.find('[data-el="kpi-grid"]').empty();
		const k = this.overview_data.kpis || {};
		const cur = this.overview_data.meta?.currency || "AFN";

		const cards = [
			{
				title: __("Net Revenue"),
				value: k.net_revenue?.current || 0,
				delta_pct: k.net_revenue?.pct || 0,
				delta_dir: k.net_revenue?.direction || "flat",
				invert_polarity: false,
				sparkline: k.net_revenue?.sparkline || [],
				spark_color: "#0f2942",
				foot_l: `${__("Gross Sales")}: <strong>${this.fmt_compact(k.net_revenue?.gross_sales)}</strong>`,
				foot_r: `${__("Returns")}: <strong>${this.fmt_compact(k.net_revenue?.sales_returns)}</strong>`,
			},
			{
				title: __("Gross Profit"),
				value: k.gross_profit?.current || 0,
				delta_pct: k.gross_profit?.pct || 0,
				delta_dir: k.gross_profit?.direction || "flat",
				invert_polarity: false,
				sparkline: k.gross_profit?.sparkline || [],
				spark_color: "#0f766e",
				foot_l: `${__("Gross Margin")}: <strong>${this.fmt_pct(k.gross_profit?.margin_pct)}</strong>`,
				foot_r: `${__("COGS")}: <strong>${this.fmt_compact(k.gross_profit?.cogs)}</strong>`,
			},
			{
				title: __("Operating Expenses"),
				value: k.operating_expenses?.current || 0,
				delta_pct: k.operating_expenses?.pct || 0,
				delta_dir: k.operating_expenses?.direction || "flat",
				invert_polarity: true, // lower expenses is favorable
				sparkline: k.operating_expenses?.sparkline || [],
				spark_color: "#b45309",
				foot_l: `${__("OpEx / Revenue")}: <strong>${this.fmt_pct(k.operating_expenses?.opex_ratio_pct)}</strong>`,
				foot_r: `${__("Total Costs")}: <strong>${this.fmt_compact(k.operating_expenses?.total_expense)}</strong>`,
			},
			{
				title: __("Net Profit / (Loss)"),
				value: k.net_profit?.current || 0,
				delta_pct: k.net_profit?.pct || 0,
				delta_dir: k.net_profit?.direction || "flat",
				invert_polarity: false,
				sparkline: k.net_profit?.sparkline || [],
				spark_color: Number(k.net_profit?.current || 0) < 0 ? "#b91c1c" : "#047857",
				foot_l: `${__("Net Margin")}: <strong>${this.fmt_pct(k.net_profit?.margin_pct)}</strong>`,
				foot_r: `${__("Prior")}: <strong>${this.fmt_compact(k.net_profit?.previous)}</strong>`,
			},
			{
				title: __("Total Cash On Hand"),
				value: k.cash_on_hand?.current || 0,
				delta_pct: k.cash_on_hand?.pct || 0,
				delta_dir: k.cash_on_hand?.direction || "flat",
				invert_polarity: false,
				sparkline: k.cash_on_hand?.sparkline || [],
				spark_color: "#1e3a5f",
				foot_l: `${__("Cash Accounts")}: <strong>${this.fmt_compact(k.cash_on_hand?.cash_safes)}</strong>`,
				foot_r: `${__("Bank Accounts")}: <strong>${this.fmt_compact(k.cash_on_hand?.bank_accounts)}</strong>`,
			},
			{
				title: __("Available Inventory"),
				value: k.available_inventory?.current || 0,
				badge_override: `${this.fmt_qty(k.available_inventory?.available_qty)} ${__("Avail. Units")}`,
				sparkline: null,
				foot_l: `${__("In-Stock SKUs")}: <strong>${this.fmt_qty(k.available_inventory?.stocked_skus)}</strong>`,
				foot_r:
					Number(k.available_inventory?.reserved_qty || 0) > 0
						? `${__("Reserved")}: <strong>${this.fmt_qty(k.available_inventory?.reserved_qty)}</strong>`
						: `${__("Warehouses")}: <strong>${this.fmt_qty(k.available_inventory?.active_warehouses)}</strong>`,
			},
		];

		cards.forEach((c) => {
			let badgeHtml = "";
			if (c.badge_override) {
				badgeHtml = `<span class="ceo-delta-pill neutral">${frappe.utils.escape_html(c.badge_override)}</span>`;
			} else {
				const pct = Number(c.delta_pct || 0);
				let cls = "neutral";
				let arrow = "&mdash;";
				if (c.delta_dir === "up") {
					cls = c.invert_polarity ? "bad" : "good";
					arrow = "&#9650;";
				} else if (c.delta_dir === "down") {
					cls = c.invert_polarity ? "good" : "bad";
					arrow = "&#9660;";
				}
				const label = c.delta_dir === "flat" ? "0.0%" : `${Math.abs(pct).toFixed(1)}%`;
				badgeHtml = `<span class="ceo-delta-pill ${cls}">${arrow} ${label}</span>`;
			}

			const valNum = Number(c.value || 0);
			const negCls = valNum < -0.005 ? "negative" : "";
			const sparkHtml = c.sparkline ? this.build_sparkline_svg(c.sparkline, c.spark_color) : "";

			$grid.append(`
				<article class="ceo-kpi-card">
					<div class="ceo-kpi-head">
						<span class="ceo-kpi-title">${c.title}</span>
						${badgeHtml}
					</div>
					<div class="ceo-kpi-body">
						<div class="ceo-kpi-figure ${negCls}" title="${this.fmt_exact(valNum)} ${frappe.utils.escape_html(cur)}">
							${this.fmt_accounting_short(valNum)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
						</div>
						${sparkHtml}
					</div>
					<div class="ceo-kpi-foot">
						<span>${c.foot_l}</span>
						<span>${c.foot_r}</span>
					</div>
				</article>
			`);
		});
	}

	build_sparkline_svg(values, color) {
		if (!Array.isArray(values) || values.length < 2) return "";
		const nums = values.map((v) => Number(v || 0));
		const min = Math.min(...nums);
		const max = Math.max(...nums);
		const range = max - min || 1;
		const w = 96;
		const h = 34;
		const pad = 3;

		const pts = nums.map((v, idx) => {
			const x = pad + (idx / (nums.length - 1)) * (w - pad * 2);
			const y = h - pad - ((v - min) / range) * (h - pad * 2);
			return [Number(x.toFixed(1)), Number(y.toFixed(1))];
		});
		const poly = pts.map((p) => p.join(",")).join(" ");
		const area = `${pad},${h - pad} ${poly} ${w - pad},${h - pad}`;
		const last = pts[pts.length - 1];

		return `
			<svg class="ceo-sparkline" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
				<polygon points="${area}" fill="${color}" fill-opacity="0.09"></polygon>
				<polyline points="${poly}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"></polyline>
				<circle cx="${last[0]}" cy="${last[1]}" r="2.5" fill="${color}"></circle>
			</svg>
		`;
	}

	render_trajectory_chart() {
		const el = this.$root.find('[data-chart="trajectory"]')[0];
		const traj = this.overview_data?.trajectory || {};
		const cur = this.overview_data?.meta?.currency || "AFN";
		if (!el || !this.echarts_ready || !(traj.labels || []).length) {
			$(el).html(`<div class="ceo-empty-box">${__("No ledger activity in this period.")}</div>`);
			return;
		}
		const anyNonZero =
			(traj.revenue || []).some((v) => Math.abs(v) > 0.005) ||
			(traj.expenses || []).some((v) => Math.abs(v) > 0.005);
		if (!anyNonZero) {
			$(el).html(`<div class="ceo-empty-box">${__("No posted revenue or expenses in the selected date range.")}</div>`);
			return;
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				borderWidth: 1,
				textStyle: { color: "#f8fafc", fontSize: 12, fontFamily: "Inter, sans-serif" },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 10, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: traj.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 11 },
			},
			yAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: {
					color: "#64748b",
					fontSize: 11,
					formatter: (v) => this.fmt_compact(v),
				},
			},
			series: [
				{
					name: __("Net Revenue"),
					type: "bar",
					barMaxWidth: 22,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: traj.revenue,
				},
				{
					name: __("Total Costs"),
					type: "bar",
					barMaxWidth: 22,
					itemStyle: { color: "#cbd5e1", borderRadius: [4, 4, 0, 0] },
					data: traj.expenses,
				},
				{
					name: __("Net Profit"),
					type: "line",
					smooth: 0.28,
					symbol: "circle",
					symbolSize: 6,
					lineStyle: { width: 2.5, color: "#047857" },
					itemStyle: { color: "#047857", borderColor: "#ffffff", borderWidth: 1.5 },
					areaStyle: {
						color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
							{ offset: 0, color: "rgba(4, 120, 87, 0.14)" },
							{ offset: 1, color: "rgba(4, 120, 87, 0.00)" },
						]),
					},
					data: traj.net_profit,
				},
			],
		});
	}

	render_waterfall_chart() {
		const el = this.$root.find('[data-chart="waterfall"]')[0];
		const items = this.overview_data?.waterfall || [];
		const cur = this.overview_data?.meta?.currency || "AFN";
		if (!el || !this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No P&L data available.")}</div>`);
			return;
		}
		const anyNonZero = items.some((x) => Math.abs(Number(x.value || 0)) > 0.005);
		if (!anyNonZero) {
			$(el).html(`<div class="ceo-empty-box">${__("No P&L movements to bridge for this period.")}</div>`);
			return;
		}

		// Compute transparent waterfall base offsets + visible step bars
		const labels = [];
		const baseData = [];
		const barData = [];
		let running = 0;

		items.forEach((step) => {
			labels.push(step.name);
			const v = Number(step.value || 0);

			if (step.kind === "start") {
				running = v;
				baseData.push(0);
				barData.push({
					value: v,
					raw: v,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
				});
			} else if (step.kind === "subtotal") {
				running = v;
				baseData.push(v >= 0 ? 0 : v);
				barData.push({
					value: Math.abs(v),
					raw: v,
					itemStyle: { color: "#0f766e", borderRadius: [4, 4, 0, 0] },
				});
			} else if (step.kind === "total") {
				baseData.push(v >= 0 ? 0 : v);
				barData.push({
					value: Math.abs(v),
					raw: v,
					itemStyle: {
						color: v < 0 ? "#b91c1c" : "#047857",
						borderRadius: [4, 4, 0, 0],
					},
				});
			} else {
				// Step delta (usually negative deduction like Returns, COGS, OpEx)
				const nextRunning = running + v;
				const low = Math.min(running, nextRunning);
				const height = Math.abs(v);
				const color =
					step.name === "Returns"
						? "#dc2626"
						: step.name === "COGS"
							? "#64748b"
							: "#d97706";
				baseData.push(low);
				barData.push({
					value: height,
					raw: v,
					itemStyle: { color, borderRadius: [3, 3, 3, 3] },
				});
				running = nextRunning;
			}
		});

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					const bar = (params || []).find((p) => p.seriesName === "Amount");
					if (!bar) return "";
					const raw = bar.data?.raw ?? bar.value;
					return `<div style="font-weight:700;margin-bottom:3px;color:#cbd5e1;">${frappe.utils.escape_html(bar.axisValue)}</div>
						<div style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(raw)} ${frappe.utils.escape_html(cur)}</div>`;
				},
			},
			grid: { left: 8, right: 8, top: 24, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#475569", fontSize: 10.5, interval: 0 },
			},
			yAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: {
					color: "#64748b",
					fontSize: 11,
					formatter: (v) => this.fmt_compact(v),
				},
			},
			series: [
				{
					name: "Base",
					type: "bar",
					stack: "waterfall",
					silent: true,
					itemStyle: { color: "transparent", borderColor: "transparent" },
					emphasis: { itemStyle: { color: "transparent" } },
					data: baseData,
				},
				{
					name: "Amount",
					type: "bar",
					stack: "waterfall",
					barMaxWidth: 34,
					label: {
						show: true,
						position: "top",
						fontSize: 10.5,
						fontWeight: 600,
						color: "#334155",
						formatter: (p) => {
							const raw = p.data?.raw ?? 0;
							if (Math.abs(raw) < 0.005) return "";
							return this.fmt_compact(raw);
						},
					},
					data: barData,
				},
			],
		});
	}

	render_branch_leaderboard() {
		const $wrap = this.$root.find('[data-el="leaderboard"]').empty();
		const rows = [...(this.overview_data?.branch_leaderboard || [])];
		const cur = this.overview_data?.meta?.currency || "AFN";

		this.$root.find(".ceo-sort-btn").removeClass("active");
		this.$root.find(`.ceo-sort-btn[data-sort="${this.leaderboard_sort}"]`).addClass("active");

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No branch sales or profit data found for this period.")}</div>`);
			return;
		}

		const sortKey = this.leaderboard_sort;
		rows.sort((a, b) => Number(b[sortKey] || 0) - Number(a[sortKey] || 0));

		const bodyHtml = rows
			.map((r, idx) => {
				const rank = idx + 1;
				const rankCls = rank <= 3 ? `rank-${rank}` : "";
				const shareW = Math.min(Math.max(Number(r.revenue_share_pct || 0), 0), 100);
				const npCls = Number(r.net_profit || 0) < -0.005 ? "ceo-neg" : Number(r.net_profit || 0) > 0.005 ? "ceo-pos" : "";
				const deltaCls =
					r.rev_delta_dir === "up" ? "ceo-pos" : r.rev_delta_dir === "down" ? "ceo-neg" : "";
				const deltaText =
					r.rev_delta_dir === "up"
						? `+${Math.abs(r.rev_delta_pct).toFixed(1)}%`
						: r.rev_delta_dir === "down"
							? `-${Math.abs(r.rev_delta_pct).toFixed(1)}%`
							: "0.0%";

				return `
					<tr class="ceo-lb-row" data-branch-key="${frappe.utils.escape_html(r.branch_key)}">
						<td><span class="ceo-rank-badge ${rankCls}">${rank}</span></td>
						<td>
							<span class="ceo-branch-cell-name">${frappe.utils.escape_html(r.branch_label)}</span>
							<div class="ceo-share-bar"><div class="ceo-share-fill" style="width:${shareW}%;"></div></div>
						</td>
						<td>
							<strong>${this.fmt_exact(r.net_revenue)}</strong>
							<span class="ceo-sub-num ${deltaCls}">${deltaText} &bull; ${Number(r.revenue_share_pct || 0).toFixed(1)}% share</span>
						</td>
						<td>
							<strong>${Number(r.total_invoices || 0).toLocaleString("en-US")}</strong>
							<span class="ceo-sub-num">${__("Avg")} ${this.fmt_compact(r.avg_ticket)}</span>
						</td>
						<td>
							<strong class="${npCls}">${this.fmt_exact(r.net_profit)}</strong>
							<span class="ceo-sub-num">${__("GM")} ${Number(r.gross_margin_pct || 0).toFixed(1)}%</span>
						</td>
						<td>
							<strong class="${Number(r.net_margin_pct || 0) < 0 ? "ceo-neg" : ""}">${Number(r.net_margin_pct || 0).toFixed(1)}%</strong>
							<span class="ceo-sub-num">${__("Ret")} ${Number(r.return_rate_pct || 0).toFixed(1)}%</span>
						</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="width:42px;">#</th>
							<th>${__("Branch")}</th>
							<th>${__("Net Sales")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Invoices")}</th>
							<th>${__("Net Profit")}</th>
							<th>${__("Net Margin")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_watchlist() {
		const $el = this.$root.find('[data-el="watchlist"]').empty();
		const items = this.overview_data?.watchlist || [];

		if (!items.length) {
			$el.html(
				`<div class="ceo-watch-clear">&#10003; ${__("All monitored risk indicators are clean — no open exceptions detected.")}</div>`
			);
			return;
		}

		const html = items
			.map((a) => {
				const routeAttr = frappe.utils.escape_html(JSON.stringify(a.route || []));
				return `
					<div class="ceo-watch-item" data-route="${routeAttr}">
						<div class="ceo-watch-left">
							<span class="ceo-watch-dot ${frappe.utils.escape_html(a.severity || "info")}"></span>
							<div>
								<div class="ceo-watch-title">${frappe.utils.escape_html(a.title)}</div>
								<div class="ceo-watch-detail">${frappe.utils.escape_html(a.detail)}</div>
							</div>
						</div>
						<span class="ceo-watch-arrow">&rsaquo;</span>
					</div>
				`;
			})
			.join("");

		$el.html(`<div class="ceo-watchlist">${html}</div>`);
	}

	/* ==========================================================================
	   DASHBOARD 2 — PROFIT, LOSS & EXPENSE INTELLIGENCE
	   ========================================================================== */
	render_pnl_skeleton() {
		const cardSkel = Array(4)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:45%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid-4">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
			<div class="ceo-panel ceo-full-row"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:300px;"></div></div></div>
		`);
	}

	async load_pnl_expenses() {
		this.dispose_charts();
		this.render_pnl_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.pnl_expenses.get_pnl_and_expenses",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					compare_mode: this.state.compare_mode,
					branches: JSON.stringify(this.state.selected_branches),
					expense_group: this.state.expense_group || "",
					include_cogs: this.state.include_cogs ? 1 : 0,
				},
			});
			this.pnl_data = res.message;
			const m = this.pnl_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.state.expense_group = m.expense_group || "";
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);
			this.render_pnl_expenses();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(`<div class="ceo-coming-card"><h3>${__("Unable to Load P&L & Expenses")}</h3><p>${__("Please verify your permissions or refresh.")}</p></div>`);
			console.error(err);
		}
	}

	render_pnl_expenses() {
		const d = this.pnl_data;
		const m = d.meta || {};
		const cur = m.currency || "AFN";

		this.$root.find('[data-el="subtitle"]').html(`
			<span><strong>${frappe.utils.escape_html(m.from_date)}</strong> &rarr; <strong>${frappe.utils.escape_html(m.to_date)}</strong></span>
			<span class="ceo-dot-sep">&bull;</span>
			<span>${frappe.utils.escape_html(m.compare_label)} (${frappe.utils.escape_html(m.compare_from_date)} &rarr; ${frappe.utils.escape_html(m.compare_to_date)})</span>
			<span class="ceo-dot-sep">&bull;</span>
			<span>${__("Currency")}: <strong>${frappe.utils.escape_html(cur)}</strong></span>
		`);

		const groupOptions = [
			`<option value="">${__("All Expense Groups")}</option>`,
			...(d.expense_groups || []).map(
				(g) =>
					`<option value="${frappe.utils.escape_html(g.value)}" ${g.value === m.expense_group ? "selected" : ""}>${frappe.utils.escape_html(g.label)}</option>`
			),
		].join("");

		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-subbar">
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("COA Expense Group")}</span>
					<select class="ceo-select" data-pnl-filter="expense_group">${groupOptions}</select>

					<div class="ceo-preset-group" role="group" aria-label="${__("Expense Scope")}">
						<button type="button" class="ceo-preset-btn ceo-cogs-btn ${!m.include_cogs ? "active" : ""}" data-include-cogs="0">${__("Operating Expenses Only")}</button>
						<button type="button" class="ceo-preset-btn ceo-cogs-btn ${m.include_cogs ? "active" : ""}" data-include-cogs="1">${__("Include COGS")}</button>
					</div>
				</div>
				<div class="ceo-filter-cluster">
					<button type="button" class="ceo-btn" data-action="open-financials">
						${__("Open Full CPA Profit & Loss")} &rarr;
					</button>
				</div>
			</div>

			<section class="ceo-kpi-grid-4" data-el="pnl-kpis"></section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Branch Profitability Comparison")}</h3>
							<p class="ceo-panel-sub">${__("Net Revenue vs. Total Costs vs. Net Profit by Branch")} (${frappe.utils.escape_html(cur)})</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pnl-branch"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Top Expense Accounts")}</h3>
							<p class="ceo-panel-sub">${m.include_cogs ? __("All Expense accounts incl. COGS") : __("Operating Expense accounts excl. COGS")}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pnl-top-expenses"></div>
					</div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Expense Mix & Net Margin % Trajectory")}</h3>
						<p class="ceo-panel-sub">${frappe.utils.escape_html(d.expense_trend?.granularity || "Daily")} ${__("stacked spend across Top 5 Expense Accounts overlaid with Net Margin %")}</p>
					</div>
				</div>
				<div class="ceo-panel-body">
					<div class="ceo-echart-box" data-chart="pnl-expense-trend"></div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Branch Profitability & Overhead Efficiency Matrix")}</h3>
						<p class="ceo-panel-sub">${__("Ranked top-to-bottom by Net Profit — click any branch row to filter the command center")}</p>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="pnl-branch-matrix"></div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Expense Ledger Variance Breakdown")}</h3>
						<p class="ceo-panel-sub">${__("Click any account row to drill down into the General Ledger")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<input
							type="text"
							class="ceo-search-sm"
							data-pnl-action="search-expense"
							placeholder="${__("Filter expense accounts...")}"
							value="${frappe.utils.escape_html(this.state.expense_search || "")}"
						/>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="pnl-expense-ledger"></div>
			</section>
		`);

		this.render_pnl_kpis();
		this.render_pnl_branch_chart();
		this.render_pnl_top_expense_chart();
		this.render_pnl_trend_chart();
		this.render_pnl_branch_matrix();
		this.render_pnl_expense_ledger();
	}

	render_pnl_kpis() {
		const $grid = this.$root.find('[data-el="pnl-kpis"]').empty();
		const k = this.pnl_data?.kpis || {};
		const cur = this.pnl_data?.meta?.currency || "AFN";

		const numericCards = [
			{
				title: __("Gross Profit"),
				value: k.gross_profit?.current || 0,
				delta_pct: k.gross_profit?.pct || 0,
				delta_dir: k.gross_profit?.direction || "flat",
				invert_polarity: false,
				sparkline: k.gross_profit?.sparkline || [],
				spark_color: "#0f766e",
				foot_l: `${__("Gross Margin")}: <strong>${this.fmt_pct(k.gross_profit?.margin_pct)}</strong>`,
				foot_r: `${__("COGS")}: <strong>${this.fmt_compact(k.gross_profit?.cogs)}</strong>`,
			},
			{
				title: __("Operating Expenses"),
				value: k.operating_expenses?.current || 0,
				delta_pct: k.operating_expenses?.pct || 0,
				delta_dir: k.operating_expenses?.direction || "flat",
				invert_polarity: true,
				sparkline: k.operating_expenses?.sparkline || [],
				spark_color: "#b45309",
				foot_l: `${__("OpEx / Rev")}: <strong>${this.fmt_pct(k.operating_expenses?.opex_ratio_pct)}</strong>`,
				foot_r: `${__("Total Costs")}: <strong>${this.fmt_compact(k.operating_expenses?.total_expense)}</strong>`,
			},
			{
				title: __("Net Profit / (Loss)"),
				value: k.net_profit?.current || 0,
				delta_pct: k.net_profit?.pct || 0,
				delta_dir: k.net_profit?.direction || "flat",
				invert_polarity: false,
				sparkline: k.net_profit?.sparkline || [],
				spark_color: Number(k.net_profit?.current || 0) < 0 ? "#b91c1c" : "#047857",
				foot_l: `${__("Net Margin")}: <strong>${this.fmt_pct(k.net_profit?.margin_pct)}</strong>`,
				foot_r: `${__("Prior")}: <strong>${this.fmt_compact(k.net_profit?.previous)}</strong>`,
			},
		];

		numericCards.forEach((c) => {
			const pct = Number(c.delta_pct || 0);
			let cls = "neutral";
			let arrow = "&mdash;";
			if (c.delta_dir === "up") {
				cls = c.invert_polarity ? "bad" : "good";
				arrow = "&#9650;";
			} else if (c.delta_dir === "down") {
				cls = c.invert_polarity ? "good" : "bad";
				arrow = "&#9660;";
			}
			const label = c.delta_dir === "flat" ? "0.0%" : `${Math.abs(pct).toFixed(1)}%`;
			const valNum = Number(c.value || 0);
			const negCls = valNum < -0.005 ? "negative" : "";

			$grid.append(`
				<article class="ceo-kpi-card">
					<div class="ceo-kpi-head">
						<span class="ceo-kpi-title">${c.title}</span>
						<span class="ceo-delta-pill ${cls}">${arrow} ${label}</span>
					</div>
					<div class="ceo-kpi-body">
						<div class="ceo-kpi-figure ${negCls}" title="${this.fmt_exact(valNum)} ${frappe.utils.escape_html(cur)}">
							${this.fmt_accounting_short(valNum)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
						</div>
						${this.build_sparkline_svg(c.sparkline, c.spark_color)}
					</div>
					<div class="ceo-kpi-foot">
						<span>${c.foot_l}</span>
						<span>${c.foot_r}</span>
					</div>
				</article>
			`);
		});

		// Card 4: Largest Cost Driver & Top Profit Branch
		const td = k.top_driver || {};
		const topExp = td.top_expense_account;
		const topBr = td.top_profit_branch;
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Largest Cost Driver")}</span>
					<span class="ceo-delta-pill neutral">${topExp ? `${Number(topExp.share_pct || 0).toFixed(1)}% ${__("Share")}` : `${td.active_expense_accounts || 0} ${__("Accts")}`}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-text-val" title="${frappe.utils.escape_html(topExp ? topExp.display_name : __("No Expenses"))}">
						${frappe.utils.escape_html(topExp ? topExp.display_name : __("No Posted Expenses"))}
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Spend")}: <strong>${topExp ? `${this.fmt_compact(topExp.amount)} ${frappe.utils.escape_html(cur)}` : "—"}</strong></span>
					<span>${__("Top Branch")}: <strong>${frappe.utils.escape_html(topBr ? topBr.branch : "—")}</strong></span>
				</div>
			</article>
		`);
	}

	render_pnl_branch_chart() {
		const el = this.$root.find('[data-chart="pnl-branch"]')[0];
		const rows = this.pnl_data?.branch_matrix || [];
		const cur = this.pnl_data?.meta?.currency || "AFN";
		const active = rows.filter((r) => Math.abs(r.net_revenue) > 0.005 || Math.abs(r.total_expense) > 0.005);
		if (!el || !this.echarts_ready || !active.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No branch P&L activity in the selected period.")}</div>`);
			return;
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 10, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: active.map((r) => r.branch_label),
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#475569", fontSize: 11 },
			},
			yAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
			},
			series: [
				{
					name: __("Net Revenue"),
					type: "bar",
					barMaxWidth: 24,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: active.map((r) => r.net_revenue),
				},
				{
					name: __("Total Costs"),
					type: "bar",
					barMaxWidth: 24,
					itemStyle: { color: "#cbd5e1", borderRadius: [4, 4, 0, 0] },
					data: active.map((r) => r.total_expense),
				},
				{
					name: __("Net Profit"),
					type: "bar",
					barMaxWidth: 24,
					data: active.map((r) => ({
						value: r.net_profit,
						itemStyle: {
							color: Number(r.net_profit) < 0 ? "#b91c1c" : "#047857",
							borderRadius: Number(r.net_profit) < 0 ? [0, 0, 4, 4] : [4, 4, 0, 0],
						},
					})),
				},
			],
		});
	}

	render_pnl_top_expense_chart() {
		const el = this.$root.find('[data-chart="pnl-top-expenses"]')[0];
		const items = [...(this.pnl_data?.top_expense_chart || [])];
		const cur = this.pnl_data?.meta?.currency || "AFN";
		if (!el || !this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No positive expense postings under the current filter.")}</div>`);
			return;
		}

		// Reverse so the highest-spend account sits at the top of the horizontal bar chart
		const ordered = items.reverse();
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					const p = (params || [])[0];
					if (!p) return "";
					const row = ordered[p.dataIndex];
					return `<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(row.display_name)}</div>
						<div>${__("Amount")}: <strong>${this.fmt_exact(row.amount)} ${frappe.utils.escape_html(cur)}</strong></div>
						<div>${__("Share of Expenses")}: <strong>${Number(row.share_pct || 0).toFixed(1)}%</strong></div>`;
				},
			},
			grid: { left: 8, right: 56, top: 8, bottom: 8, containLabel: true },
			xAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 10.5, formatter: (v) => this.fmt_compact(v) },
			},
			yAxis: {
				type: "category",
				data: ordered.map((r) => (r.label.length > 24 ? `${r.label.slice(0, 22)}…` : r.label)),
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#334155", fontSize: 11, fontWeight: 500 },
			},
			series: [
				{
					name: __("Spend"),
					type: "bar",
					barMaxWidth: 18,
					itemStyle: { color: "#1e3a5f", borderRadius: [0, 4, 4, 0] },
					label: {
						show: true,
						position: "right",
						color: "#334155",
						fontSize: 10.5,
						fontWeight: 600,
						formatter: (p) => this.fmt_compact(p.value),
					},
					data: ordered.map((r) => r.amount),
				},
			],
		});
	}

	render_pnl_trend_chart() {
		const el = this.$root.find('[data-chart="pnl-expense-trend"]')[0];
		const trend = this.pnl_data?.expense_trend || {};
		const cur = this.pnl_data?.meta?.currency || "AFN";
		const expSeries = trend.expense_series || [];
		const anyVal = expSeries.some((s) => (s.values || []).some((v) => Math.abs(v) > 0.005));
		if (!el || !this.echarts_ready || !(trend.labels || []).length || !anyVal) {
			$(el).html(`<div class="ceo-empty-box">${__("No expense trend data for the selected date range.")}</div>`);
			return;
		}

		const palette = ["#0f2942", "#1e4e79", "#0f766e", "#b45309", "#64748b", "#cbd5e1"];
		const series = expSeries.map((s, idx) => ({
			name: s.name,
			type: "bar",
			stack: "expenses",
			barMaxWidth: 26,
			itemStyle: {
				color: palette[idx % palette.length],
				borderRadius: idx === expSeries.length - 1 ? [3, 3, 0, 0] : [0, 0, 0, 0],
			},
			data: s.values,
		}));

		series.push({
			name: __("Net Margin %"),
			type: "line",
			yAxisIndex: 1,
			smooth: 0.28,
			symbol: "circle",
			symbolSize: 6,
			lineStyle: { width: 2.5, color: "#047857" },
			itemStyle: { color: "#047857", borderColor: "#ffffff", borderWidth: 1.5 },
			data: trend.net_margin_pct || [],
		});

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						const isPct = p.seriesType === "line";
						const valText = isPct
							? `${Number(p.value || 0).toFixed(1)}%`
							: `${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}`;
						if (!isPct && Math.abs(Number(p.value || 0)) < 0.005) return;
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${valText}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 14, top: 38, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: trend.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 11 },
			},
			yAxis: [
				{
					type: "value",
					splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
					axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
				},
				{
					type: "value",
					splitLine: { show: false },
					axisLabel: { color: "#047857", fontSize: 11, formatter: (v) => `${v}%` },
				},
			],
			series,
		});
	}

	render_pnl_branch_matrix() {
		const $wrap = this.$root.find('[data-el="pnl-branch-matrix"]').empty();
		const rows = this.pnl_data?.branch_matrix || [];
		const cur = this.pnl_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No branch P&L rows available.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const rankCls = r.rank <= 3 ? `rank-${r.rank}` : "";
				const npCls = r.net_profit < -0.005 ? "ceo-neg" : r.net_profit > 0.005 ? "ceo-pos" : "";
				const deltaCls =
					r.profit_delta_dir === "up" ? "ceo-pos" : r.profit_delta_dir === "down" ? "ceo-neg" : "";
				const deltaStr =
					r.profit_delta_dir === "up"
						? `+${Math.abs(r.profit_delta_pct).toFixed(1)}%`
						: r.profit_delta_dir === "down"
							? `-${Math.abs(r.profit_delta_pct).toFixed(1)}%`
							: "0.0%";
				const shareW = Math.min(Math.max(Number(r.profit_share_pct || 0), 0), 100);

				return `
					<tr class="ceo-lb-row" data-branch-key="${frappe.utils.escape_html(r.branch_key)}">
						<td><span class="ceo-rank-badge ${rankCls}">${r.rank}</span></td>
						<td>
							<span class="ceo-branch-cell-name">${frappe.utils.escape_html(r.branch_label)}</span>
							<div class="ceo-share-bar"><div class="ceo-share-fill" style="width:${shareW}%;background:#047857;"></div></div>
						</td>
						<td><strong>${this.fmt_exact(r.net_revenue)}</strong></td>
						<td>${this.fmt_exact(r.cogs)}</td>
						<td>
							<strong>${this.fmt_exact(r.gross_profit)}</strong>
							<span class="ceo-sub-num">${Number(r.gross_margin_pct || 0).toFixed(1)}% GM</span>
						</td>
						<td>${this.fmt_exact(r.opex)}</td>
						<td>
							<strong>${Number(r.opex_per_100_sales || 0).toFixed(1)}</strong>
							<span class="ceo-sub-num">${__("per 100 sales")}</span>
						</td>
						<td>
							<strong class="${npCls}">${this.fmt_exact(r.net_profit)}</strong>
							<span class="ceo-sub-num ${deltaCls}">${deltaStr}</span>
						</td>
						<td>
							<strong class="${r.net_margin_pct < 0 ? "ceo-neg" : ""}">${Number(r.net_margin_pct || 0).toFixed(1)}%</strong>
							<span class="ceo-sub-num">${Number(r.profit_share_pct || 0).toFixed(1)}% ${__("share")}</span>
						</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="width:42px;">#</th>
							<th>${__("Branch")}</th>
							<th>${__("Net Revenue")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("COGS")}</th>
							<th>${__("Gross Profit")}</th>
							<th>${__("Operating Exp.")}</th>
							<th>${__("OpEx / 100")}</th>
							<th>${__("Net Profit")}</th>
							<th>${__("Net Margin")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_pnl_expense_ledger() {
		const $wrap = this.$root.find('[data-el="pnl-expense-ledger"]').empty();
		const allRows = this.pnl_data?.expense_ledger || [];
		const cur = this.pnl_data?.meta?.currency || "AFN";
		const hasBudget = Boolean(this.pnl_data?.meta?.has_any_budget);
		const q = this.state.expense_search || "";

		const rows = q
			? allRows.filter((r) =>
					`${r.display_name} ${r.parent_label} ${r.account}`.toLowerCase().includes(q)
				)
			: allRows;

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No matching expense accounts for the selected filters.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				// For expenses, increase is unfavorable (crimson), decrease is favorable (emerald)
				const varCls = r.diff > 0.005 ? "ceo-neg" : r.diff < -0.005 ? "ceo-pos" : "";
				const varPrefix = r.diff > 0.005 ? "+" : "";
				const pctStr =
					r.delta_dir === "up"
						? `+${Math.abs(r.delta_pct).toFixed(1)}%`
						: r.delta_dir === "down"
							? `-${Math.abs(r.delta_pct).toFixed(1)}%`
							: "0.0%";

				let budgetTd = "";
				if (hasBudget) {
					if (r.annual_budget) {
						const util = Number(r.budget_utilization_pct || 0);
						const w = Math.min(Math.max(util, 0), 100);
						budgetTd = `
							<td>
								<div class="ceo-budget-wrap">
									<span><strong>${this.fmt_compact(r.annual_budget)}</strong> (${util.toFixed(0)}%)</span>
									<div class="ceo-budget-track"><div class="ceo-budget-fill ${util > 100 ? "over" : ""}" style="width:${w}%;"></div></div>
								</div>
							</td>
						`;
					} else {
						budgetTd = `<td style="color:#94a3b8;">&mdash;</td>`;
					}
				}

				return `
					<tr class="ceo-exp-row" data-account="${frappe.utils.escape_html(r.account)}" title="${__("Click to open General Ledger")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.display_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.parent_label)}</span>
						</td>
						<td><strong>${this.fmt_exact(r.current)}</strong></td>
						<td>${this.fmt_exact(r.previous)}</td>
						<td class="${varCls}">
							<strong>${varPrefix}${this.fmt_exact(r.diff)}</strong>
							<span class="ceo-sub-num ${varCls}">${pctStr}</span>
						</td>
						<td>${Number(r.share_pct || 0).toFixed(1)}%</td>
						<td>${Number(r.pct_of_revenue || 0).toFixed(1)}%</td>
						${budgetTd}
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Expense Account")}</th>
							<th>${__("Current Period")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Previous Period")}</th>
							<th>${__("Change")}</th>
							<th>${__("% of Exp.")}</th>
							<th>${__("% of Rev.")}</th>
							${hasBudget ? `<th>${__("Annual Budget")}</th>` : ""}
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	/* ======================================================================
	   DASHBOARD 3 — INVENTORY & WAREHOUSES (100% Schema-Backed)
	   ====================================================================== */
	render_inventory_skeleton() {
		const cardSkel = Array(4)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:48%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid-4">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
			<div class="ceo-panel ceo-full-row"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:240px;"></div></div></div>
		`);
	}

	async load_inventory_warehouses() {
		this.dispose_charts();
		this.render_inventory_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.inventory_warehouses.get_inventory_and_warehouses",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					branches: JSON.stringify(this.state.selected_branches),
					parent_warehouse: this.state.inv_parent_warehouse,
					warehouse_type: this.state.inv_warehouse_type,
					item_group: this.state.inv_item_group,
					pos_scope: this.state.inv_pos_scope,
				},
			});
			this.inventory_data = res.message;
			const m = this.inventory_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.state.inv_parent_warehouse = m.parent_warehouse || "";
			this.state.inv_warehouse_type = m.warehouse_type || "";
			this.state.inv_item_group = m.item_group || "";
			this.state.inv_pos_scope = m.pos_scope || "all";
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);

			this.render_inventory_warehouses();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(
					`<div class="ceo-coming-card"><h3>${__("Unable to Load Inventory & Warehouses")}</h3><p>${__(
						"Please verify your tab permissions or refresh."
					)}</p></div>`
				);
			console.error(err);
		}
	}

	render_inventory_warehouses() {
		const d = this.inventory_data;
		if (!d) return;
		const m = d.meta || {};
		const cur = m.currency || "AFN";
		const f = d.filters || {};

		this.$root
			.find('[data-el="subtitle"]')
			.text(
				`${m.company} · ${__("Live Stock as of")} ${m.as_of_date} · ${__("Velocity Period")}: ${m.from_date} — ${m.to_date} · ${__("Updated")} ${m.generated_at}`
			);

		const parentWhOpts = [
			`<option value="">${__("All Parent Warehouses")}</option>`,
			...(f.parent_warehouses || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.parent_warehouse ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const whTypeOpts = [
			`<option value="">${__("All Warehouse Types")}</option>`,
			...(f.warehouse_types || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.warehouse_type ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const itemGroupOpts = [
			`<option value="">${__("All Item Groups")}</option>`,
			...(f.item_groups || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.item_group ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const posScope = m.pos_scope || "all";

		this.$root.find('[data-el="workspace"]').html(`
			<section class="ceo-subbar">
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("Warehouse Group")}</span>
					<select class="ceo-select" data-inv-filter="parent_warehouse">${parentWhOpts}</select>
					<select class="ceo-select" data-inv-filter="warehouse_type">${whTypeOpts}</select>
					<select class="ceo-select" data-inv-filter="item_group">${itemGroupOpts}</select>
				</div>
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("POS Link")}</span>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-pos-scope-btn ${posScope === "all" ? "active" : ""}" data-pos-scope="all">${__("All")}</button>
						<button type="button" class="ceo-sort-btn ceo-pos-scope-btn ${posScope === "pos_linked" ? "active" : ""}" data-pos-scope="pos_linked">${__("POS-Linked")}</button>
						<button type="button" class="ceo-sort-btn ceo-pos-scope-btn ${posScope === "non_pos" ? "active" : ""}" data-pos-scope="non_pos">${__("Non-POS")}</button>
					</div>
				</div>
			</section>

			<section class="ceo-kpi-grid-4" data-el="inv-kpis"></section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Warehouse Stock Distribution")}</h3>
							<p class="ceo-panel-sub">${__("Top active leaf warehouses — click any bar to open Stock Balance")}</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-inv-metric-btn ${this.inv_wh_metric === "stock_value" ? "active" : ""}" data-inv-metric="stock_value">${__("Valuation")} (${frappe.utils.escape_html(cur)})</button>
							<button type="button" class="ceo-sort-btn ceo-inv-metric-btn ${this.inv_wh_metric === "available_qty" ? "active" : ""}" data-inv-metric="available_qty">${__("Available Qty")}</button>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="inv-warehouses"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Stock Composition & Aging")}</h3>
							<p class="ceo-panel-sub">${__("Live valuation distribution by ERPNext schema dimension")}</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-inv-dim-btn ${this.inv_breakdown_dim === "item_group" ? "active" : ""}" data-inv-dim="item_group">${__("Item Group")}</button>
							<button type="button" class="ceo-sort-btn ceo-inv-dim-btn ${this.inv_breakdown_dim === "aging" ? "active" : ""}" data-inv-dim="aging">${__("Aging")}</button>
							<button type="button" class="ceo-sort-btn ceo-inv-dim-btn ${this.inv_breakdown_dim === "parent_warehouse" ? "active" : ""}" data-inv-dim="parent_warehouse">${__("Group Wh.")}</button>
							<button type="button" class="ceo-sort-btn ceo-inv-dim-btn ${this.inv_breakdown_dim === "warehouse_type" ? "active" : ""}" data-inv-dim="warehouse_type">${__("Wh. Type")}</button>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="inv-breakdown"></div>
					</div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Warehouse-Wise Available Stock & Valuation")}</h3>
						<p class="ceo-panel-sub">${__("Live Bin balances across authorized warehouses — click any row to inspect Stock Balance")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<input
							type="text"
							class="ceo-search-sm"
							data-inv-action="search-warehouse"
							placeholder="${__("Filter warehouses...")}"
							value="${frappe.utils.escape_html(this.state.inv_wh_search || "")}"
						/>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-inv-sort-btn ${this.inv_wh_sort === "stock_value" ? "active" : ""}" data-inv-sort="stock_value">${__("Value")}</button>
							<button type="button" class="ceo-sort-btn ceo-inv-sort-btn ${this.inv_wh_sort === "available_qty" ? "active" : ""}" data-inv-sort="available_qty">${__("Avail. Qty")}</button>
							<button type="button" class="ceo-sort-btn ceo-inv-sort-btn ${this.inv_wh_sort === "stocked_skus" ? "active" : ""}" data-inv-sort="stocked_skus">${__("SKUs")}</button>
						</div>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="inv-wh-matrix"></div>
			</section>

			<section class="ceo-bento-even">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Fast-Moving Stock Items (Top Sellers)")}</h3>
							<p class="ceo-panel-sub">${__("Non-double-counted net sales")} (${m.from_date} — ${m.to_date}) · ${__("click row for Stock Ledger")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="inv-fast-movers"></div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Slow-Moving & Idle Stock")}</h3>
							<p class="ceo-panel-sub">${__("Highest capital tied up with zero or <25% period turnover")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="inv-slow-movers"></div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Stock Health Watchlist")}</h3>
						<p class="ceo-panel-sub">${__("Negative Stock Bins and items below configured ERPNext Item Reorder Levels")}</p>
					</div>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-inv-exc-btn ${this.inv_exc_filter === "all" ? "active" : ""}" data-inv-exc="all">${__("All Exceptions")}</button>
						<button type="button" class="ceo-sort-btn ceo-inv-exc-btn ${this.inv_exc_filter === "negative_stock" ? "active" : ""}" data-inv-exc="negative_stock">${__("Negative Stock")}</button>
						<button type="button" class="ceo-sort-btn ceo-inv-exc-btn ${this.inv_exc_filter === "below_reorder" ? "active" : ""}" data-inv-exc="below_reorder">${__("Below Reorder")}</button>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="inv-exceptions"></div>
			</section>
		`);

		this.render_inv_kpis();
		this.render_inv_warehouse_chart();
		this.render_inv_breakdown_chart();
		this.render_inv_warehouse_matrix();
		this.render_inv_fast_movers();
		this.render_inv_slow_movers();
		this.render_inv_exceptions();
	}

	render_inv_kpis() {
		const $grid = this.$root.find('[data-el="inv-kpis"]').empty();
		const k = this.inventory_data?.kpis || {};
		const cur = this.inventory_data?.meta?.currency || "AFN";

		// Card 1: Total Stock Valuation
		const tv = k.total_valuation || {};
		const tvDir = tv.direction || "flat";
		const tvPillCls = tvDir === "up" ? "good" : tvDir === "down" ? "bad" : "neutral";
		const tvArrow = tvDir === "up" ? "&#9650;" : tvDir === "down" ? "&#9660;" : "&mdash;";
		const tvDeltaLabel = tvDir === "flat" ? "0.0%" : `${Math.abs(Number(tv.pct || 0)).toFixed(1)}%`;

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Total Stock Valuation")}</span>
					<span class="ceo-delta-pill ${tvPillCls}" title="${__("Net valuation change during selected date range")}">${tvArrow} ${tvDeltaLabel}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(tv.current)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(tv.current)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
					${this.build_sparkline_svg(tv.sparkline || [], "#0f2942")}
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Stocked SKUs")}: <strong>${this.fmt_qty(tv.stocked_skus)}</strong></span>
					<span>${__("Warehouses")}: <strong>${this.fmt_qty(tv.active_warehouses)} / ${this.fmt_qty(tv.total_warehouses)}</strong></span>
				</div>
			</article>
		`);

		// Card 2: Available Stock Units
		const av = k.available_stock || {};
		const avQty = Number(av.available_qty || 0);
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Available Stock Units")}</span>
					<span class="ceo-delta-pill neutral">${Number(av.available_ratio_pct || 0).toFixed(1)}% ${__("Free")}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure ${avQty < -0.005 ? "negative" : ""}" title="${this.fmt_exact(avQty)} ${__("Units")}">
						${this.fmt_accounting_short(avQty)}<span class="ceo-kpi-unit">${__("Units")}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("On Hand")}: <strong>${this.fmt_qty(av.actual_qty)}</strong> · ${__("Res")}: <strong>${this.fmt_qty(av.reserved_qty)}</strong></span>
					<span>${__("On Order")}: <strong>${this.fmt_qty(av.ordered_qty)}</strong></span>
				</div>
			</article>
		`);

		// Card 3: Aged / Idle Stock (>90 Days Since Last Movement)
		const ag = k.aged_stock_90d || {};
		const agShare = Number(ag.share_pct || 0);
		const agPillCls = agShare >= 25 ? "bad" : agShare > 0 ? "neutral" : "good";
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Idle Capital (90+ Days)")}</span>
					<span class="ceo-delta-pill ${agPillCls}">${agShare.toFixed(1)}% ${__("of Stock")}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(ag.stock_value)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(ag.stock_value)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Idle Units")}: <strong>${this.fmt_qty(ag.actual_qty)}</strong></span>
					<span>${__("Affected SKUs")}: <strong>${this.fmt_qty(ag.sku_count)}</strong></span>
				</div>
			</article>
		`);

		// Card 4: Stock Health Exceptions
		const hl = k.stock_health || {};
		const excCount = Number(hl.total_exceptions || 0);
		const hlPillCls = excCount === 0 ? "good" : Number(hl.negative_stock_bins || 0) > 0 ? "bad" : "neutral";
		const hlBadge = excCount === 0 ? __("All Clear") : __("Review Needed");
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Stock Health Exceptions")}</span>
					<span class="ceo-delta-pill ${hlPillCls}">${hlBadge}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure ${excCount > 0 && Number(hl.negative_stock_bins || 0) > 0 ? "negative" : ""}">
						${this.fmt_qty(excCount)}<span class="ceo-kpi-unit">${__("Bins")}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Negative")}: <strong>${this.fmt_qty(hl.negative_stock_bins)}</strong></span>
					<span>${__("Below Reorder")}: <strong>${this.fmt_qty(hl.below_reorder_bins)}</strong></span>
				</div>
			</article>
		`);
	}

	render_inv_warehouse_chart() {
		const el = this.$root.find('[data-chart="inv-warehouses"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const cur = this.inventory_data?.meta?.currency || "AFN";
		const metric = this.inv_wh_metric || "stock_value";
		const isVal = metric === "stock_value";

		const rows = [...(this.inventory_data?.warehouse_matrix || [])]
			.filter((r) => Math.abs(Number(r[metric] || 0)) > 0.005)
			.sort((a, b) => Number(b[metric] || 0) - Number(a[metric] || 0))
			.slice(0, 12);

		if (!this.echarts_ready || !rows.length) {
			$(el).html(
				`<div class="ceo-empty-box">${
					isVal
						? __("No warehouses currently hold valued stock under the active filters.")
						: __("No warehouses currently hold available stock units under the active filters.")
				}</div>`
			);
			return;
		}

		const ordered = rows.reverse();
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					const p = (params || [])[0];
					if (!p) return "";
					const r = ordered[p.dataIndex];
					return `<div style="font-weight:700;margin-bottom:5px;color:#cbd5e1;">${frappe.utils.escape_html(r.warehouse_label)}</div>
						<div>${__("Branch")}: <strong>${frappe.utils.escape_html(r.branch_label)}</strong></div>
						<div>${__("Stock Value")}: <strong>${this.fmt_exact(r.stock_value)} ${frappe.utils.escape_html(cur)}</strong> (${Number(r.value_share_pct || 0).toFixed(1)}%)</div>
						<div>${__("Available Qty")}: <strong>${this.fmt_qty(r.available_qty)}</strong> (${__("On Hand")}: ${this.fmt_qty(r.actual_qty)})</div>
						<div>${__("Stocked SKUs")}: <strong>${this.fmt_qty(r.stocked_skus)}</strong></div>`;
				},
			},
			grid: { left: 10, right: 64, top: 8, bottom: 8, containLabel: true },
			xAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 10.5, formatter: (v) => this.fmt_compact(v) },
			},
			yAxis: {
				type: "category",
				data: ordered.map((r) =>
					r.warehouse_label.length > 26 ? `${r.warehouse_label.slice(0, 24)}…` : r.warehouse_label
				),
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#334155", fontSize: 11, fontWeight: 500 },
			},
			series: [
				{
					name: isVal ? __("Stock Value") : __("Available Qty"),
					type: "bar",
					barMaxWidth: 18,
					itemStyle: {
						color: isVal ? "#0f2942" : "#0f766e",
						borderRadius: [0, 4, 4, 0],
					},
					label: {
						show: true,
						position: "right",
						color: "#334155",
						fontSize: 10.5,
						fontWeight: 600,
						formatter: (p) => this.fmt_compact(p.value),
					},
					data: ordered.map((r) => ({
						value: Number(r[metric] || 0),
						warehouse: r.warehouse,
						itemStyle:
							Number(r[metric] || 0) < 0
								? { color: "#b91c1c", borderRadius: [4, 0, 0, 4] }
								: undefined,
					})),
				},
			],
		});

		chart.on("click", (params) => {
			const wh = params?.data?.warehouse;
			if (!wh) return;
			const m = this.inventory_data?.meta || {};
			frappe.route_options = {
				company: m.company || this.state.company,
				warehouse: [wh],
				from_date: m.from_date || this.state.from_date,
				to_date: m.as_of_date || m.to_date || this.state.to_date,
			};
			frappe.set_route("query-report", "Stock Balance");
		});
	}

	render_inv_breakdown_chart() {
		const el = this.$root.find('[data-chart="inv-breakdown"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const cur = this.inventory_data?.meta?.currency || "AFN";
		const dim = this.inv_breakdown_dim || "item_group";
		const rawItems = this.inventory_data?.breakdowns?.[dim] || [];

		// Prefer Stock Value; fall back gracefully to Actual Qty if all bins have 0 valuation rate (e.g., fresh non-valued stock)
		const totalVal = rawItems.reduce((acc, r) => acc + Math.max(Number(r.stock_value || 0), 0), 0);
		const totalQty = rawItems.reduce((acc, r) => acc + Math.max(Number(r.actual_qty || 0), 0), 0);
		const useQtyFallback = totalVal <= 0.005 && totalQty > 0.005;
		const valueKey = useQtyFallback ? "actual_qty" : "stock_value";
		const unitLabel = useQtyFallback ? __("Units") : cur;

		const items = rawItems.filter((r) => Number(r[valueKey] || 0) > 0.005);
		if (!this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No stocked inventory to display in this breakdown.")}</div>`);
			return;
		}

		const palette =
			dim === "aging"
				? ["#047857", "#0f766e", "#b45309", "#b91c1c"]
				: ["#0f2942", "#1e4e79", "#0f766e", "#33658a", "#b45309", "#64748b", "#94a3b8", "#cbd5e1"];

		const sumDisplay = items.reduce((acc, r) => acc + Number(r[valueKey] || 0), 0);
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			color: palette,
			tooltip: {
				trigger: "item",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (p) => {
					const r = items[p.dataIndex];
					const skuLine =
						r.sku_count !== undefined
							? `<div>${__("SKUs")}: <strong>${this.fmt_qty(r.sku_count)}</strong></div>`
							: "";
					return `<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(r.label)}</div>
						<div>${__("Stock Value")}: <strong>${this.fmt_exact(r.stock_value)} ${frappe.utils.escape_html(cur)}</strong></div>
						<div>${__("On Hand Qty")}: <strong>${this.fmt_qty(r.actual_qty)}</strong></div>
						${skuLine}
						<div>${__("Share")}: <strong>${Number(p.percent || 0).toFixed(1)}%</strong></div>`;
				},
			},
			legend: {
				bottom: 0,
				left: "center",
				icon: "circle",
				itemWidth: 8,
				itemHeight: 8,
				textStyle: { color: "#475569", fontSize: 11 },
			},
			title: {
				text: this.fmt_compact(sumDisplay),
				subtext: unitLabel,
				left: "center",
				top: "36%",
				textStyle: { fontSize: 18, fontWeight: 700, color: "#0f172a" },
				subtextStyle: { fontSize: 11, fontWeight: 600, color: "#64748b" },
				itemGap: 2,
			},
			series: [
				{
					type: "pie",
					radius: ["50%", "74%"],
					center: ["50%", "42%"],
					avoidLabelOverlap: true,
					itemStyle: { borderRadius: 4, borderColor: "#ffffff", borderWidth: 2 },
					label: { show: false },
					emphasis: { label: { show: false } },
					data: items.map((r) => ({
						name: r.label,
						value: Number(r[valueKey] || 0),
					})),
				},
			],
		});
	}

	render_inv_warehouse_matrix() {
		const $wrap = this.$root.find('[data-el="inv-wh-matrix"]').empty();
		const allRows = [...(this.inventory_data?.warehouse_matrix || [])];
		const cur = this.inventory_data?.meta?.currency || "AFN";
		const sortKey = this.inv_wh_sort || "stock_value";
		const q = this.state.inv_wh_search || "";

		let rows = q
			? allRows.filter((r) =>
					`${r.warehouse_label} ${r.warehouse} ${r.parent_label} ${r.branch_label} ${r.warehouse_type_label} ${(r.pos_profiles || []).join(" ")}`
						.toLowerCase()
						.includes(q)
				)
			: allRows;

		rows.sort((a, b) => Number(b[sortKey] || 0) - Number(a[sortKey] || 0));

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No warehouses match the active filters.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r, idx) => {
				const rank = idx + 1;
				const rankCls = rank <= 3 ? `rank-${rank}` : "";
				const sharePct = sortKey === "available_qty" ? r.qty_share_pct : r.value_share_pct;
				const shareW = Math.min(Math.max(Number(sharePct || 0), 0), 100);
				const availCls = Number(r.available_qty) < -0.005 ? "ceo-neg" : "";

				const tags = [];
				if (r.warehouse_type) {
					tags.push(
						`<span class="ceo-meta-tag wtype">${frappe.utils.escape_html(r.warehouse_type)}</span>`
					);
				}
				if (r.is_pos_linked) {
					const posTitle = (r.pos_profiles || []).join(", ");
					tags.push(
						`<span class="ceo-meta-tag pos" title="${__("POS Profile")}: ${frappe.utils.escape_html(posTitle)}">${__("POS")}${
							(r.pos_profiles || []).length > 1 ? ` (${r.pos_profiles.length})` : ""
						}</span>`
					);
				}
				const tagsHtml = tags.length
					? `<div class="ceo-meta-tags">${tags.join("")}</div>`
					: `<span style="color:#94a3b8;">&mdash;</span>`;

				return `
					<tr class="ceo-wh-row" data-warehouse="${frappe.utils.escape_html(r.warehouse)}" title="${__("Click to open Stock Balance for this warehouse")}">
						<td><span class="ceo-rank-badge ${rankCls}">${rank}</span></td>
						<td>
							<span class="ceo-branch-cell-name">${frappe.utils.escape_html(r.warehouse_label)}</span>
							<span class="ceo-sub-num" style="margin-bottom:4px;">${frappe.utils.escape_html(r.parent_label)}</span>
							<div class="ceo-share-bar"><div class="ceo-share-fill" style="width:${shareW}%;"></div></div>
						</td>
						<td style="text-align:left;color:#334155;">${frappe.utils.escape_html(r.branch_label)}</td>
						<td>${tagsHtml}</td>
						<td><strong>${this.fmt_qty(r.stocked_skus)}</strong></td>
						<td>${this.fmt_qty(r.actual_qty)}</td>
						<td>${this.fmt_qty(r.reserved_qty)}</td>
						<td class="${availCls}"><strong>${this.fmt_qty(r.available_qty)}</strong></td>
						<td>${this.fmt_qty(r.ordered_qty)}</td>
						<td>
							<strong>${this.fmt_exact(r.stock_value)}</strong>
							<span class="ceo-sub-num">${Number(r.value_share_pct || 0).toFixed(1)}% ${__("share")}</span>
						</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="width:42px;">#</th>
							<th>${__("Warehouse")}</th>
							<th style="text-align:left;">${__("Branch")}</th>
							<th>${__("Type / POS")}</th>
							<th>${__("SKUs")}</th>
							<th>${__("On Hand")}</th>
							<th>${__("Reserved")}</th>
							<th>${__("Available Qty")}</th>
							<th>${__("On Order")}</th>
							<th>${__("Stock Value")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_inv_fast_movers() {
		const $wrap = this.$root.find('[data-el="inv-fast-movers"]').empty();
		const rows = this.inventory_data?.fast_movers || [];
		const cur = this.inventory_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(
				`<div class="ceo-empty-box">${__("No net stock item sales posted in the selected period.")}</div>`
			);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				let coverHtml = `<span class="ceo-status-pill neutral">&mdash;</span>`;
				if (Number(r.available_qty || 0) <= 0.005) {
					coverHtml = `<span class="ceo-status-pill critical">${__("Out of Stock")}</span>`;
				} else if (r.days_of_cover !== null && r.days_of_cover !== undefined) {
					const d = Number(r.days_of_cover);
					const cls = d <= 7 ? "critical" : d <= 21 ? "attention" : "healthy";
					coverHtml = `<span class="ceo-status-pill ${cls}">${d > 365 ? "365+d" : `${Math.round(d)}d`}</span>`;
				}

				return `
					<tr class="ceo-item-row" data-item-code="${frappe.utils.escape_html(r.item_code)}" title="${__("Click to open Stock Ledger")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.item_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.item_code)} · ${frappe.utils.escape_html(r.item_group)}</span>
						</td>
						<td><strong>${this.fmt_qty(r.qty_sold)}</strong><span class="ceo-sub-num">${frappe.utils.escape_html(r.stock_uom)}</span></td>
						<td><strong>${this.fmt_exact(r.net_sales)}</strong></td>
						<td>${this.fmt_qty(r.available_qty)}</td>
						<td>${coverHtml}</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Item")}</th>
							<th>${__("Net Sold")}</th>
							<th>${__("Net Sales")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Avail. Stock")}</th>
							<th>${__("Days Cover")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_inv_slow_movers() {
		const $wrap = this.$root.find('[data-el="inv-slow-movers"]').empty();
		const rows = this.inventory_data?.slow_movers || [];
		const cur = this.inventory_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No slow-moving or idle stock items detected.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const idle = Number(r.days_idle || 0);
				const cls = idle >= 90 ? "critical" : idle >= 60 ? "attention" : "neutral";
				return `
					<tr class="ceo-item-row" data-item-code="${frappe.utils.escape_html(r.item_code)}" title="${__("Click to open Stock Ledger")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.item_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.item_code)} · ${frappe.utils.escape_html(r.item_group)}</span>
						</td>
						<td>${this.fmt_qty(r.available_qty)}<span class="ceo-sub-num">${frappe.utils.escape_html(r.stock_uom)}</span></td>
						<td><strong>${this.fmt_exact(r.stock_value)}</strong></td>
						<td>${this.fmt_qty(r.qty_sold)}</td>
						<td><span class="ceo-status-pill ${cls}">${idle}d</span></td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Item")}</th>
							<th>${__("Avail. Qty")}</th>
							<th>${__("Stock Value")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Sold")}</th>
							<th>${__("Idle")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_inv_exceptions() {
		const $wrap = this.$root.find('[data-el="inv-exceptions"]').empty();
		const allRows = this.inventory_data?.exceptions || [];
		const m = this.inventory_data?.meta || {};
		const cur = m.currency || "AFN";
		const filter = this.inv_exc_filter || "all";

		const rows =
			filter === "all" ? allRows : allRows.filter((r) => r.exception_type === filter);

		if (!rows.length) {
			const extraNote =
				filter !== "negative_stock" && Number(m.reorder_rules_count || 0) === 0
					? `<div style="font-size:11.5px;color:#64748b;font-weight:400;margin-top:6px;">${__(
							"Note: No ERPNext Item Reorder rules are currently configured for the selected warehouses."
						)}</div>`
					: "";
			$wrap.html(
				`<div class="ceo-watch-clear">&#10003; ${__(
					"No stock health exceptions under the active filters."
				)}${extraNote}</div>`
			);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const badgeCls = r.severity === "critical" ? "critical" : "attention";
				const reorderText =
					r.reorder_level !== null && r.reorder_level !== undefined
						? `${this.fmt_qty(r.reorder_level)}${r.reorder_qty ? ` (${__("Order")} ${this.fmt_qty(r.reorder_qty)})` : ""}`
						: "—";

				return `
					<tr class="ceo-item-row" data-item-code="${frappe.utils.escape_html(r.item_code)}" data-warehouse="${frappe.utils.escape_html(r.warehouse)}" title="${__("Click to open Stock Ledger")}">
						<td style="text-align:left;">
							<span class="ceo-status-pill ${badgeCls}">${frappe.utils.escape_html(r.exception_label)}</span>
						</td>
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.item_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.item_code)} · ${frappe.utils.escape_html(r.item_group)}</span>
						</td>
						<td style="text-align:left;">
							<strong style="color:#334155;">${frappe.utils.escape_html(r.warehouse_label)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.branch_label)}</span>
						</td>
						<td class="${Number(r.actual_qty) < 0 ? "ceo-neg" : ""}"><strong>${this.fmt_qty(r.actual_qty)}</strong></td>
						<td>${this.fmt_qty(r.available_qty)}</td>
						<td>${reorderText}</td>
						<td>${this.fmt_exact(r.stock_value)}</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Condition")}</th>
							<th style="text-align:left;">${__("Item")}</th>
							<th style="text-align:left;">${__("Warehouse / Branch")}</th>
							<th>${__("On Hand")}</th>
							<th>${__("Available")}</th>
							<th>${__("Reorder Level")}</th>
							<th>${__("Stock Value")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	/* ======================================================================
	   DASHBOARD 4 — BRANCH SALES & POS (100% Schema-Backed, Non-Double-Counted)
	   ====================================================================== */
	render_sales_pos_skeleton() {
		const cardSkel = Array(4)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:48%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid-4">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
			<div class="ceo-panel ceo-full-row"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:260px;"></div></div></div>
		`);
	}

	async load_branch_sales_pos() {
		this.dispose_charts();
		this.render_sales_pos_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.branch_sales_pos.get_branch_sales_and_pos",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					compare_mode: this.state.compare_mode,
					branches: JSON.stringify(this.state.selected_branches),
					channel: this.state.sp_channel,
					pos_profile: this.state.sp_pos_profile,
					customer_group: this.state.sp_customer_group,
				},
			});
			this.sales_pos_data = res.message;
			const m = this.sales_pos_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.state.sp_channel = m.channel || "all";
			this.state.sp_pos_profile = m.pos_profile || "";
			this.state.sp_customer_group = m.customer_group || "";
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);

			this.render_branch_sales_pos();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(
					`<div class="ceo-coming-card"><h3>${__("Unable to Load Branch Sales & POS")}</h3><p>${__(
						"Please verify your tab permissions or refresh."
					)}</p></div>`
				);
			console.error(err);
		}
	}

	render_branch_sales_pos() {
		const d = this.sales_pos_data;
		if (!d) return;
		const m = d.meta || {};
		const f = d.filters || {};
		const cur = m.currency || "AFN";
		const ch = m.channel || "all";
		const peak = d.heatmap?.peak_slot;

		this.$root
			.find('[data-el="subtitle"]')
			.text(
				`${m.company} · ${m.from_date} — ${m.to_date} (${m.compare_label}: ${m.compare_from_date} — ${m.compare_to_date}) · ${__("Updated")} ${m.generated_at}`
			);

		const ppOpts = [
			`<option value="">${__("All POS Profiles")}</option>`,
			...(f.pos_profiles || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.pos_profile ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const cgOpts = [
			`<option value="">${__("All Customer Groups")}</option>`,
			...(f.customer_groups || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.customer_group ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const peakBadge = peak
			? `<span class="ceo-peak-chip">${__("Peak Slot")}: <strong>${frappe.utils.escape_html(peak.day)} ${frappe.utils.escape_html(peak.hour)}</strong> · ${this.fmt_compact(peak.gross_sales)} ${frappe.utils.escape_html(cur)}</span>`
			: "";

		this.$root.find('[data-el="workspace"]').html(`
			<section class="ceo-subbar">
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("Channel")}</span>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-sp-channel-btn ${ch === "all" ? "active" : ""}" data-sp-channel="all">${__("All Channels")}</button>
						<button type="button" class="ceo-sort-btn ceo-sp-channel-btn ${ch === "pos" ? "active" : ""}" data-sp-channel="pos">${__("POS Counter")}</button>
						<button type="button" class="ceo-sort-btn ceo-sp-channel-btn ${ch === "direct" ? "active" : ""}" data-sp-channel="direct">${__("Direct / B2B")}</button>
					</div>
				</div>
				<div class="ceo-filter-cluster">
					<select class="ceo-select" data-sp-filter="pos_profile">${ppOpts}</select>
					<select class="ceo-select" data-sp-filter="customer_group">${cgOpts}</select>
				</div>
			</section>

			<section class="ceo-kpi-grid-4" data-el="sp-kpis"></section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Sales Trajectory & Channel Mix")}</h3>
							<p class="ceo-panel-sub">${frappe.utils.escape_html(d.trajectory?.granularity || "Daily")} ${__("POS Counter vs. Direct B2B net sales")} (${frappe.utils.escape_html(cur)})</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-sp-overlay-btn ${this.sp_traj_overlay === "bills" ? "active" : ""}" data-sp-overlay="bills">${__("Overlay: Bills")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-overlay-btn ${this.sp_traj_overlay === "return_rates" ? "active" : ""}" data-sp-overlay="return_rates">${__("Return %")}</button>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="sp-trajectory"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Payment Mode Mix")}</h3>
							<p class="ceo-panel-sub">${__("Net collections by ERPNext Mode of Payment & credit billing")}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="sp-payments"></div>
					</div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Peak Trading Hours Heatmap")}</h3>
						<p class="ceo-panel-sub">${__("Day-of-week by hour-of-day sales intensity from exact invoice posting timestamps")}</p>
					</div>
					<div class="ceo-filter-cluster">
						${peakBadge}
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-sp-heat-btn ${this.sp_heat_metric === "sales" ? "active" : ""}" data-sp-heat="sales">${__("Gross Sales")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-heat-btn ${this.sp_heat_metric === "bills" ? "active" : ""}" data-sp-heat="bills">${__("Bills")}</button>
						</div>
					</div>
				</div>
				<div class="ceo-panel-body">
					<div class="ceo-echart-heatmap" data-chart="sp-heatmap"></div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Most Active Branches & POS Counters")}</h3>
						<p class="ceo-panel-sub">${__("Ranked top-to-bottom — click a Branch or POS Profile row to drill down")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-sp-rankview-btn ${this.sp_rank_view === "branch" ? "active" : ""}" data-sp-rankview="branch">${__("By Branch")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-rankview-btn ${this.sp_rank_view === "pos_profile" ? "active" : ""}" data-sp-rankview="pos_profile">${__("By POS Profile")}</button>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-sp-ranksort-btn ${this.sp_rank_sort === "net_sales" ? "active" : ""}" data-sp-ranksort="net_sales">${__("Net Sales")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-ranksort-btn ${this.sp_rank_sort === "sales_bills" ? "active" : ""}" data-sp-ranksort="sales_bills">${__("Bills")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-ranksort-btn ${this.sp_rank_sort === "avg_ticket" ? "active" : ""}" data-sp-ranksort="avg_ticket">${__("Avg Ticket")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-ranksort-btn ${this.sp_rank_sort === "return_rate_pct" ? "active" : ""}" data-sp-ranksort="return_rate_pct">${__("Return %")}</button>
						</div>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="sp-ranking"></div>
			</section>

			<section class="ceo-bento-even">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Cashier & Sales User Activity")}</h3>
							<p class="ceo-panel-sub">${__("Attributed strictly via invoice owner — click row to inspect POS Invoices")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="sp-cashiers"></div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Top Customers & Categories")}</h3>
							<p class="ceo-panel-sub">${__("Non-double-counted net sales ranked top-to-bottom")}</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-sp-right-btn ${this.sp_right_view === "customers" ? "active" : ""}" data-sp-right="customers">${__("Top Customers")}</button>
							<button type="button" class="ceo-sort-btn ceo-sp-right-btn ${this.sp_right_view === "item_groups" ? "active" : ""}" data-sp-right="item_groups">${__("By Item Group")}</button>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="sp-right-panel"></div>
				</div>
			</section>
		`);

		this.render_sp_kpis();
		this.render_sp_trajectory_chart();
		this.render_sp_payment_chart();
		this.render_sp_heatmap_chart();
		this.render_sp_ranking_table();
		this.render_sp_cashiers();
		this.render_sp_right_panel();
	}

	render_sp_kpis() {
		const $grid = this.$root.find('[data-el="sp-kpis"]').empty();
		const k = this.sales_pos_data?.kpis || {};
		const cur = this.sales_pos_data?.meta?.currency || "AFN";

		const cards = [
			{
				title: __("Net Sales Revenue"),
				value: k.net_sales?.current || 0,
				unit: cur,
				delta_pct: k.net_sales?.pct || 0,
				delta_dir: k.net_sales?.direction || "flat",
				invert: false,
				is_qty: false,
				sparkline: k.net_sales?.sparkline || [],
				spark_color: "#0f2942",
				foot_l: `${__("Gross")}: <strong>${this.fmt_compact(k.net_sales?.gross_sales)}</strong>`,
				foot_r: `${__("Discounts")}: <strong>${this.fmt_compact(k.net_sales?.discounts)}</strong>`,
			},
			{
				title: __("Completed Sales Bills"),
				value: k.sales_bills?.current || 0,
				unit: __("Bills"),
				delta_pct: k.sales_bills?.pct || 0,
				delta_dir: k.sales_bills?.direction || "flat",
				invert: false,
				is_qty: true,
				sparkline: k.sales_bills?.sparkline || [],
				spark_color: "#0f766e",
				foot_l: `${__("POS")}: <strong>${this.fmt_qty(k.sales_bills?.pos_bills)}</strong>`,
				foot_r: `${__("Direct B2B")}: <strong>${this.fmt_qty(k.sales_bills?.direct_bills)}</strong>`,
			},
			{
				title: __("Average Ticket Size"),
				value: k.avg_ticket?.current || 0,
				unit: cur,
				delta_pct: k.avg_ticket?.pct || 0,
				delta_dir: k.avg_ticket?.direction || "flat",
				invert: false,
				is_qty: false,
				sparkline: k.avg_ticket?.sparkline || [],
				spark_color: "#1e4e79",
				foot_l: `${__("POS Avg")}: <strong>${this.fmt_compact(k.avg_ticket?.pos_avg_ticket)}</strong>`,
				foot_r: `${__("B2B Avg")}: <strong>${this.fmt_compact(k.avg_ticket?.direct_avg_ticket)}</strong>`,
			},
		];

		cards.forEach((c) => {
			let cls = "neutral";
			let arrow = "&mdash;";
			if (c.delta_dir === "up") {
				cls = c.invert ? "bad" : "good";
				arrow = "&#9650;";
			} else if (c.delta_dir === "down") {
				cls = c.invert ? "good" : "bad";
				arrow = "&#9660;";
			}
			const label = c.delta_dir === "flat" ? "0.0%" : `${Math.abs(Number(c.delta_pct || 0)).toFixed(1)}%`;
			const valNum = Number(c.value || 0);
			const figStr = c.is_qty ? this.fmt_qty(valNum) : this.fmt_accounting_short(valNum);
			const negCls = valNum < -0.005 ? "negative" : "";

			$grid.append(`
				<article class="ceo-kpi-card">
					<div class="ceo-kpi-head">
						<span class="ceo-kpi-title">${c.title}</span>
						<span class="ceo-delta-pill ${cls}">${arrow} ${label}</span>
					</div>
					<div class="ceo-kpi-body">
						<div class="ceo-kpi-figure ${negCls}" title="${this.fmt_exact(valNum)} ${frappe.utils.escape_html(c.unit)}">
							${figStr}<span class="ceo-kpi-unit">${frappe.utils.escape_html(c.unit)}</span>
						</div>
						${this.build_sparkline_svg(c.sparkline, c.spark_color)}
					</div>
					<div class="ceo-kpi-foot">
						<span>${c.foot_l}</span>
						<span>${c.foot_r}</span>
					</div>
				</article>
			`);
		});

		// Card 4: Return & Exchange Rate (inverted polarity: lower is better)
		const rr = k.return_rate || {};
		const rrVal = Number(rr.current || 0);
		const rrDiff = Number(rr.diff_pp || 0);
		const rrCls = rr.direction === "up" ? "bad" : rr.direction === "down" ? "good" : "neutral";
		const rrArrow = rr.direction === "up" ? "&#9650;" : rr.direction === "down" ? "&#9660;" : "&mdash;";
		const rrLabel = rr.direction === "flat" ? "0.0 pp" : `${Math.abs(rrDiff).toFixed(1)} pp`;

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Return & Exchange Rate")}</span>
					<span class="ceo-delta-pill ${rrCls}">${rrArrow} ${rrLabel}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure ${rrVal >= 15 ? "negative" : ""}">
						${rrVal.toFixed(1)}<span class="ceo-kpi-unit">%</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Return Bills")}: <strong>${this.fmt_qty(rr.return_bills)}</strong></span>
					<span>${__("Refunded")}: <strong>${this.fmt_compact(rr.return_value)} ${frappe.utils.escape_html(cur)}</strong></span>
				</div>
			</article>
		`);
	}

	render_sp_trajectory_chart() {
		const el = this.$root.find('[data-chart="sp-trajectory"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const tr = this.sales_pos_data?.trajectory || {};
		const cur = this.sales_pos_data?.meta?.currency || "AFN";
		const hasActivity =
			(tr.pos_sales || []).some((v) => Math.abs(v) > 0.005) ||
			(tr.direct_sales || []).some((v) => Math.abs(v) > 0.005) ||
			(tr.bills || []).some((v) => v > 0);

		if (!this.echarts_ready || !(tr.labels || []).length || !hasActivity) {
			$(el).html(`<div class="ceo-empty-box">${__("No sales activity recorded in the selected date range.")}</div>`);
			return;
		}

		const isBills = this.sp_traj_overlay === "bills";
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						let valTxt;
						if (p.seriesType === "line") {
							valTxt = isBills ? `${this.fmt_qty(p.value)} ${__("Bills")}` : `${Number(p.value || 0).toFixed(1)}%`;
						} else {
							valTxt = `${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}`;
						}
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${valTxt}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 14, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: tr.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 11 },
			},
			yAxis: [
				{
					type: "value",
					splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
					axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
				},
				{
					type: "value",
					splitLine: { show: false },
					axisLabel: {
						color: isBills ? "#b45309" : "#b91c1c",
						fontSize: 11,
						formatter: (v) => (isBills ? this.fmt_qty(v) : `${v}%`),
					},
				},
			],
			series: [
				{
					name: __("POS Counter"),
					type: "bar",
					stack: "sales",
					barMaxWidth: 26,
					itemStyle: { color: "#0f2942", borderRadius: [0, 0, 0, 0] },
					data: tr.pos_sales || [],
				},
				{
					name: __("Direct / B2B"),
					type: "bar",
					stack: "sales",
					barMaxWidth: 26,
					itemStyle: { color: "#0f766e", borderRadius: [3, 3, 0, 0] },
					data: tr.direct_sales || [],
				},
				{
					name: isBills ? __("Completed Bills") : __("Return Rate %"),
					type: "line",
					yAxisIndex: 1,
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 6,
					lineStyle: { width: 2.2, color: isBills ? "#b45309" : "#b91c1c" },
					itemStyle: { color: isBills ? "#b45309" : "#b91c1c", borderColor: "#ffffff", borderWidth: 1.5 },
					data: isBills ? tr.bills || [] : tr.return_rates || [],
				},
			],
		});
	}

	render_sp_payment_chart() {
		const el = this.$root.find('[data-chart="sp-payments"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const cur = this.sales_pos_data?.meta?.currency || "AFN";
		const items = (this.sales_pos_data?.payment_mix || []).filter(
			(r) => Number(r.net_amount || 0) > 0.005 || Number(r.gross_amount || 0) > 0.005
		);
		const useGrossFallback =
			items.every((r) => Number(r.net_amount || 0) <= 0.005) &&
			items.some((r) => Number(r.gross_amount || 0) > 0.005);
		const valKey = useGrossFallback ? "gross_amount" : "net_amount";
		const plotItems = items.filter((r) => Number(r[valKey] || 0) > 0.005);

		if (!this.echarts_ready || !plotItems.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No payment collections recorded in this period.")}</div>`);
			return;
		}

		const totalAmt = plotItems.reduce((acc, r) => acc + Number(r[valKey] || 0), 0);
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			color: ["#0f2942", "#0f766e", "#1e4e79", "#b45309", "#64748b", "#94a3b8"],
			tooltip: {
				trigger: "item",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (p) => {
					const r = plotItems[p.dataIndex];
					return `<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(r.mode_of_payment)}</div>
						<div>${__("Net Collected")}: <strong>${this.fmt_exact(r.net_amount)} ${frappe.utils.escape_html(cur)}</strong></div>
						<div>${__("Gross")}: ${this.fmt_exact(r.gross_amount)} · ${__("Refunds")}: ${this.fmt_exact(r.refund_amount)}</div>
						<div>${__("Invoices")}: <strong>${this.fmt_qty(r.tx_count)}</strong> (${Number(p.percent || 0).toFixed(1)}%)</div>`;
				},
			},
			legend: {
				bottom: 0,
				left: "center",
				icon: "circle",
				itemWidth: 8,
				itemHeight: 8,
				textStyle: { color: "#475569", fontSize: 11 },
			},
			title: {
				text: this.fmt_compact(totalAmt),
				subtext: useGrossFallback ? `${cur} (${__("Gross")})` : cur,
				left: "center",
				top: "36%",
				textStyle: { fontSize: 18, fontWeight: 700, color: "#0f172a" },
				subtextStyle: { fontSize: 11, fontWeight: 600, color: "#64748b" },
				itemGap: 2,
			},
			series: [
				{
					type: "pie",
					radius: ["50%", "74%"],
					center: ["50%", "42%"],
					avoidLabelOverlap: true,
					itemStyle: { borderRadius: 4, borderColor: "#ffffff", borderWidth: 2 },
					label: { show: false },
					data: plotItems.map((r) => ({
						name: r.mode_of_payment,
						value: Number(r[valKey] || 0),
					})),
				},
			],
		});
	}

	render_sp_heatmap_chart() {
		const el = this.$root.find('[data-chart="sp-heatmap"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const hm = this.sales_pos_data?.heatmap || {};
		const cur = this.sales_pos_data?.meta?.currency || "AFN";
		const isSales = this.sp_heat_metric === "sales";
		const rawCells = isSales ? hm.sales_cells || [] : hm.bills_cells || [];
		const maxVal = Number(isSales ? hm.max_sales : hm.max_bills) || 0;

		if (!this.echarts_ready || !rawCells.length || maxVal <= 0.005) {
			$(el).html(`<div class="ceo-empty-box">${__("No invoice timestamp activity in the selected period.")}</div>`);
			return;
		}

		// Populate complete 24 x 7 matrix so quiet hours stay crisp and legible
		const cellMap = {};
		rawCells.forEach(([hr, dayIdx, val]) => {
			cellMap[`${hr}_${dayIdx}`] = Number(val || 0);
		});
		const fullData = [];
		for (let dIdx = 0; dIdx < (hm.days || []).length; dIdx++) {
			for (let hr = 0; hr < 24; hr++) {
				fullData.push([hr, dIdx, cellMap[`${hr}_${dIdx}`] || 0]);
			}
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 350,
			tooltip: {
				position: "top",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (p) => {
					const [hr, dIdx, val] = p.value || [0, 0, 0];
					const dayLbl = (hm.days || [])[dIdx] || "";
					const hrLbl = `${String(hr).padStart(2, "0")}:00 – ${String(hr).padStart(2, "0")}:59`;
					const valStr = isSales
						? `${this.fmt_exact(val)} ${frappe.utils.escape_html(cur)}`
						: `${this.fmt_qty(val)} ${__("Bills")}`;
					return `<div style="font-weight:700;color:#cbd5e1;margin-bottom:3px;">${frappe.utils.escape_html(dayLbl)} · ${hrLbl}</div>
						<div>${isSales ? __("Gross Sales") : __("Completed Bills")}: <strong>${valStr}</strong></div>`;
				},
			},
			grid: { left: 48, right: 16, top: 10, bottom: 48 },
			xAxis: {
				type: "category",
				data: hm.hours || [],
				splitArea: { show: false },
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 10.5 },
			},
			yAxis: {
				type: "category",
				data: hm.days || [],
				inverse: true,
				splitArea: { show: false },
				axisLine: { show: false },
				axisTick: { show: false },
				axisLabel: { color: "#334155", fontSize: 11.5, fontWeight: 600 },
			},
			visualMap: {
				min: 0,
				max: maxVal,
				orient: "horizontal",
				left: "center",
				bottom: 0,
				itemWidth: 12,
				itemHeight: 160,
				text: [__("High"), __("Low")],
				textStyle: { color: "#64748b", fontSize: 10.5 },
				inRange: {
					color: ["#f8fafc", "#dbeafe", "#93c5fd", "#3b82f6", "#1e3a5f", "#0f2942"],
				},
			},
			series: [
				{
					type: "heatmap",
					data: fullData,
					itemStyle: { borderColor: "#ffffff", borderWidth: 2, borderRadius: 3 },
					emphasis: {
						itemStyle: { borderColor: "#0f172a", borderWidth: 1.5 },
					},
				},
			],
		});
	}

	render_sp_ranking_table() {
		const $wrap = this.$root.find('[data-el="sp-ranking"]').empty();
		const isBranch = this.sp_rank_view === "branch";
		const sortKey = this.sp_rank_sort || "net_sales";
		const cur = this.sales_pos_data?.meta?.currency || "AFN";

		const rows = [
			...(isBranch
				? this.sales_pos_data?.branch_ranking || []
				: this.sales_pos_data?.pos_profile_ranking || []),
		];

		if (!rows.length) {
			$wrap.html(
				`<div class="ceo-empty-box">${
					isBranch
						? __("No branch sales records in the selected date range.")
						: __("No POS Profile sales records in the selected date range.")
				}</div>`
			);
			return;
		}

		rows.sort((a, b) => Number(b[sortKey] || 0) - Number(a[sortKey] || 0));

		const bodyHtml = rows
			.map((r, idx) => {
				const rank = idx + 1;
				const rankCls = rank <= 3 ? `rank-${rank}` : "";
				const shareW = Math.min(Math.max(Number(r.share_pct || 0), 0), 100);
				const deltaCls =
					r.delta_dir === "up" ? "ceo-pos" : r.delta_dir === "down" ? "ceo-neg" : "";
				const deltaStr =
					r.delta_dir === "up"
						? `+${Math.abs(r.delta_pct).toFixed(1)}%`
						: r.delta_dir === "down"
							? `-${Math.abs(r.delta_pct).toFixed(1)}%`
							: "0.0%";
				const retRate = Number(r.return_rate_pct || 0);
				const retCls = retRate >= 15 ? "critical" : retRate >= 5 ? "attention" : "healthy";

				const rowAttrs = isBranch
					? `class="ceo-lb-row" data-branch-key="${frappe.utils.escape_html(r.branch_key)}"`
					: `class="ceo-pp-row" data-pos-profile="${frappe.utils.escape_html(r.pos_profile_key)}"`;
				const primaryName = isBranch ? r.branch_label : r.pos_profile_label;
				const subName = isBranch ? "" : `<span class="ceo-sub-num" style="margin-bottom:3px;">${frappe.utils.escape_html(r.branch_label)}</span>`;

				return `
					<tr ${rowAttrs}>
						<td><span class="ceo-rank-badge ${rankCls}">${rank}</span></td>
						<td>
							<span class="ceo-branch-cell-name">${frappe.utils.escape_html(primaryName)}</span>
							${subName}
							<div class="ceo-share-bar"><div class="ceo-share-fill" style="width:${shareW}%;"></div></div>
						</td>
						<td>${this.fmt_exact(r.gross_sales)}</td>
						<td>
							${this.fmt_exact(r.sales_returns)}
							<span class="ceo-sub-num">${this.fmt_qty(r.return_bills)} ${__("ret.")}</span>
						</td>
						<td>
							<strong>${this.fmt_exact(r.net_sales)}</strong>
							<span class="ceo-sub-num ${deltaCls}">${deltaStr}</span>
						</td>
						<td><strong>${this.fmt_qty(r.sales_bills)}</strong></td>
						<td>${this.fmt_exact(r.avg_ticket)}</td>
						<td><span class="ceo-status-pill ${retCls}">${retRate.toFixed(1)}%</span></td>
						<td>${Number(r.share_pct || 0).toFixed(1)}%</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="width:42px;">#</th>
							<th>${isBranch ? __("Branch") : __("POS Profile / Branch")}</th>
							<th>${__("Gross Sales")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Returns")}</th>
							<th>${__("Net Sales")}</th>
							<th>${__("Bills")}</th>
							<th>${__("Avg Ticket")}</th>
							<th>${__("Return %")}</th>
							<th>${__("Share")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_sp_cashiers() {
		const $wrap = this.$root.find('[data-el="sp-cashiers"]').empty();
		const rows = this.sales_pos_data?.cashiers || [];
		const cur = this.sales_pos_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No cashier or user sales activity in this period.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const retRate = Number(r.return_rate_pct || 0);
				const retCls = retRate >= 15 ? "critical" : retRate >= 5 ? "attention" : "neutral";
				return `
					<tr class="ceo-cashier-row" data-user="${frappe.utils.escape_html(r.user)}" title="${__("Click to view POS Invoices by this user")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.full_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.user)}</span>
						</td>
						<td>
							<strong>${this.fmt_qty(r.sales_bills)}</strong>
							<span class="ceo-sub-num">${this.fmt_qty(r.pos_bills)} POS · ${this.fmt_qty(r.direct_bills)} B2B</span>
						</td>
						<td><span class="ceo-status-pill ${retCls}">${retRate.toFixed(1)}% (${this.fmt_qty(r.return_bills)})</span></td>
						<td>${this.fmt_exact(r.avg_ticket)}</td>
						<td><strong>${this.fmt_exact(r.net_sales)}</strong></td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Cashier / User")}</th>
							<th>${__("Bills")}</th>
							<th>${__("Returns")}</th>
							<th>${__("Avg Ticket")}</th>
							<th>${__("Net Sales")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_sp_right_panel() {
		const $wrap = this.$root.find('[data-el="sp-right-panel"]').empty();
		const cur = this.sales_pos_data?.meta?.currency || "AFN";

		if (this.sp_right_view === "item_groups") {
			const rows = this.sales_pos_data?.item_groups || [];
			if (!rows.length) {
				$wrap.html(`<div class="ceo-empty-box">${__("No item category sales in the selected period.")}</div>`);
				return;
			}
			const bodyHtml = rows
				.map((r) => {
					const w = Math.min(Math.max(Number(r.share_pct || 0), 0), 100);
					return `
						<tr class="ceo-ig-row" data-item-group="${frappe.utils.escape_html(r.item_group)}" title="${__("Click to open Item-wise Sales Register")}">
							<td style="text-align:left;">
								<strong style="color:#0f172a;">${frappe.utils.escape_html(r.item_group)}</strong>
								<div class="ceo-share-bar" style="margin-top:4px;"><div class="ceo-share-fill" style="width:${w}%;background:#0f766e;"></div></div>
							</td>
							<td>${this.fmt_qty(r.net_qty)}</td>
							<td><strong>${this.fmt_exact(r.net_sales)}</strong></td>
							<td>${Number(r.share_pct || 0).toFixed(1)}%</td>
						</tr>
					`;
				})
				.join("");

			$wrap.html(`
				<div class="ceo-lb-wrap">
					<table class="ceo-lb-table">
						<thead>
							<tr>
								<th style="text-align:left;">${__("Item Group")}</th>
								<th>${__("Net Qty")}</th>
								<th>${__("Net Sales")} (${frappe.utils.escape_html(cur)})</th>
								<th>${__("Share")}</th>
							</tr>
						</thead>
						<tbody>${bodyHtml}</tbody>
					</table>
				</div>
			`);
			return;
		}

		// Default: Top Customers
		const rows = this.sales_pos_data?.top_customers || [];
		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No customer sales recorded in the selected period.")}</div>`);
			return;
		}
		const bodyHtml = rows
			.map(
				(r) => `
				<tr class="ceo-cust-row" data-customer="${frappe.utils.escape_html(r.customer)}" title="${__("Click to view Sales Invoices for this customer")}">
					<td style="text-align:left;">
						<strong style="color:#0f172a;">${frappe.utils.escape_html(r.customer_name)}</strong>
						<span class="ceo-sub-num">${frappe.utils.escape_html(r.customer_group)}</span>
					</td>
					<td><strong>${this.fmt_qty(r.sales_bills)}</strong></td>
					<td>${this.fmt_exact(r.avg_ticket)}</td>
					<td><strong>${this.fmt_exact(r.net_sales)}</strong></td>
				</tr>
			`
			)
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Customer")}</th>
							<th>${__("Bills")}</th>
							<th>${__("Avg Ticket")}</th>
							<th>${__("Net Sales")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	/* ======================================================================
	   DASHBOARD 5 — CASH & TREASURY (Multi-Currency, 100% Schema-Backed)
	   ====================================================================== */
	render_treasury_skeleton() {
		const cardSkel = Array(4)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:48%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid-4">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
			<div class="ceo-panel ceo-full-row"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:240px;"></div></div></div>
		`);
	}

	async load_cash_treasury() {
		this.dispose_charts();
		this.render_treasury_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.cash_treasury.get_cash_and_treasury",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					compare_mode: this.state.compare_mode,
					branches: JSON.stringify(this.state.selected_branches),
					account_type: this.state.tr_account_type,
					account_currency: this.state.tr_currency,
					account_group: this.state.tr_account_group,
				},
			});
			this.treasury_data = res.message;
			const m = this.treasury_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.state.tr_account_type = m.account_type || "all";
			this.state.tr_currency = m.account_currency || "";
			this.state.tr_account_group = m.account_group || "";
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);

			this.render_cash_treasury();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(
					`<div class="ceo-coming-card"><h3>${__("Unable to Load Cash & Treasury")}</h3><p>${__(
						"Please verify your tab permissions or refresh."
					)}</p></div>`
				);
			console.error(err);
		}
	}

	render_cash_treasury() {
		const d = this.treasury_data;
		if (!d) return;
		const m = d.meta || {};
		const f = d.filters || {};
		const cur = m.currency || "AFN";
		const at = m.account_type || "all";
		const ag = d.aging_chart || {};

		this.$root
			.find('[data-el="subtitle"]')
			.text(
				`${m.company} · ${__("Treasury Position as of")} ${m.to_date} (${__("Flow")}: ${m.from_date} — ${m.to_date}) · ${__("Updated")} ${m.generated_at}`
			);

		const currOpts = [
			`<option value="">${__("All Currencies")}</option>`,
			...(f.currencies || []).map(
				(c) =>
					`<option value="${frappe.utils.escape_html(c)}" ${
						c === m.account_currency ? "selected" : ""
					}>${frappe.utils.escape_html(c)}</option>`
			),
		].join("");

		const grpOpts = [
			`<option value="">${__("All Cash & Bank Groups")}</option>`,
			...(f.account_groups || []).map(
				(g) =>
					`<option value="${frappe.utils.escape_html(g.value)}" ${
						g.value === m.account_group ? "selected" : ""
					}>${frappe.utils.escape_html(g.label)}</option>`
			),
		].join("");

		this.$root.find('[data-el="workspace"]').html(`
			<section class="ceo-subbar">
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("Account Type")}</span>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-tr-type-btn ${at === "all" ? "active" : ""}" data-tr-type="all">${__("All Liquid")}</button>
						<button type="button" class="ceo-sort-btn ceo-tr-type-btn ${at === "Cash" ? "active" : ""}" data-tr-type="Cash">${__("Cash Safes")}</button>
						<button type="button" class="ceo-sort-btn ceo-tr-type-btn ${at === "Bank" ? "active" : ""}" data-tr-type="Bank">${__("Banks")}</button>
					</div>
				</div>
				<div class="ceo-filter-cluster">
					<select class="ceo-select" data-tr-filter="currency">${currOpts}</select>
					<select class="ceo-select" data-tr-filter="account_group">${grpOpts}</select>
				</div>
			</section>

			<section class="ceo-kpi-grid-4" data-el="tr-kpis"></section>

			<section class="ceo-curr-strip" data-el="tr-curr-strip"></section>

			<section class="ceo-bento-row">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Cash Flow & Closing Balance Trajectory")}</h3>
							<p class="ceo-panel-sub">${frappe.utils.escape_html(d.cashflow_trajectory?.granularity || "Daily")} ${__("inflows vs. outflows with running closing cash position")} (${frappe.utils.escape_html(cur)})</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="tr-cashflow"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Liquidity Distribution")}</h3>
							<p class="ceo-panel-sub">${__("Closing Cash & Bank balance breakdown")} (${frappe.utils.escape_html(cur)})</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-tr-dim-btn ${this.tr_breakdown_dim === "currency" ? "active" : ""}" data-tr-dim="currency">${__("Currency")}</button>
							<button type="button" class="ceo-sort-btn ceo-tr-dim-btn ${this.tr_breakdown_dim === "account_group" ? "active" : ""}" data-tr-dim="account_group">${__("Group")}</button>
							<button type="button" class="ceo-sort-btn ceo-tr-dim-btn ${this.tr_breakdown_dim === "branch" ? "active" : ""}" data-tr-dim="branch">${__("Branch")}</button>
							<button type="button" class="ceo-sort-btn ceo-tr-dim-btn ${this.tr_breakdown_dim === "account_type" ? "active" : ""}" data-tr-dim="account_type">${__("Cash/Bank")}</button>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="tr-breakdown"></div>
					</div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Cash Safes & Bank Accounts Ledger")}</h3>
						<p class="ceo-panel-sub">${__("Live native currency and base currency closing balances — click any account for General Ledger")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<input
							type="text"
							class="ceo-search-sm"
							data-tr-action="search-account"
							placeholder="${__("Filter cash / bank accounts...")}"
							value="${frappe.utils.escape_html(this.state.tr_acc_search || "")}"
						/>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-tr-active-btn ${!this.tr_active_only ? "active" : ""}" data-tr-active="0">${__("All Accounts")}</button>
							<button type="button" class="ceo-sort-btn ceo-tr-active-btn ${this.tr_active_only ? "active" : ""}" data-tr-active="1">${__("Active Only")}</button>
						</div>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="tr-account-matrix"></div>
			</section>

			<section class="ceo-panel ceo-full-row">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Receivables vs. Payables Overdue Aging")}</h3>
						<p class="ceo-panel-sub">${__("Open invoice balances grouped strictly by due date as of")} ${frappe.utils.escape_html(m.as_of_date || "")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<span class="ceo-peak-chip">${__("Open AR")}: <strong>${this.fmt_compact(ag.ar_total)} ${frappe.utils.escape_html(cur)}</strong></span>
						<span class="ceo-peak-chip">${__("Open AP")}: <strong>${this.fmt_compact(ag.ap_total)} ${frappe.utils.escape_html(cur)}</strong></span>
					</div>
				</div>
				<div class="ceo-panel-body">
					<div class="ceo-echart-box" data-chart="tr-aging"></div>
				</div>
			</section>

			<section class="ceo-bento-even">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Top Outstanding Customers (AR)")}</h3>
							<p class="ceo-panel-sub">${__("Ranked by live unpaid Sales Invoices — click row for Accounts Receivable")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="tr-top-ar"></div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Top Outstanding Suppliers (AP)")}</h3>
							<p class="ceo-panel-sub">${__("Ranked by live unpaid Purchase Invoices — click row for Accounts Payable")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="tr-top-ap"></div>
				</div>
			</section>
		`);

		this.render_tr_kpis();
		this.render_tr_currency_strip();
		this.render_tr_cashflow_chart();
		this.render_tr_breakdown_chart();
		this.render_tr_account_matrix();
		this.render_tr_aging_chart();
		this.render_tr_party_table('[data-el="tr-top-ar"]', d.top_receivables || [], true);
		this.render_tr_party_table('[data-el="tr-top-ap"]', d.top_payables || [], false);
	}

	render_tr_kpis() {
		const $grid = this.$root.find('[data-el="tr-kpis"]').empty();
		const k = this.treasury_data?.kpis || {};
		const cur = this.treasury_data?.meta?.currency || "AFN";

		// Card 1: Total Cash & Bank Liquidity
		const tl = k.total_liquidity || {};
		const tlCls = tl.direction === "up" ? "good" : tl.direction === "down" ? "bad" : "neutral";
		const tlArrow = tl.direction === "up" ? "&#9650;" : tl.direction === "down" ? "&#9660;" : "&mdash;";
		const tlLbl = tl.direction === "flat" ? "0.0%" : `${Math.abs(Number(tl.pct || 0)).toFixed(1)}%`;
		const tlVal = Number(tl.current || 0);

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Cash & Bank Position")}</span>
					<span class="ceo-delta-pill ${tlCls}" title="${__("Change vs. period opening balance")}">${tlArrow} ${tlLbl}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure ${tlVal < -0.005 ? "negative" : ""}" title="${this.fmt_exact(tlVal)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(tlVal)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
					${this.build_sparkline_svg(tl.sparkline || [], "#0f2942")}
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Safes")}: <strong>${this.fmt_compact(tl.cash_total)}</strong></span>
					<span>${__("Banks")}: <strong>${this.fmt_compact(tl.bank_total)}</strong></span>
				</div>
			</article>
		`);

		// Card 2: Period Net Cash Flow
		const nf = k.net_cash_flow || {};
		const nfCls = nf.direction === "up" ? "good" : nf.direction === "down" ? "bad" : "neutral";
		const nfArrow = nf.direction === "up" ? "&#9650;" : nf.direction === "down" ? "&#9660;" : "&mdash;";
		const nfLbl = nf.direction === "flat" ? "0.0%" : `${Math.abs(Number(nf.pct || 0)).toFixed(1)}%`;
		const nfVal = Number(nf.current || 0);

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Period Net Cash Flow")}</span>
					<span class="ceo-delta-pill ${nfCls}">${nfArrow} ${nfLbl}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure ${nfVal < -0.005 ? "negative" : ""}" title="${this.fmt_exact(nfVal)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(nfVal)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
					${this.build_sparkline_svg(nf.sparkline || [], nfVal < 0 ? "#b91c1c" : "#047857")}
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Inflows")}: <strong class="ceo-pos">+${this.fmt_compact(nf.inflows)}</strong></span>
					<span>${__("Outflows")}: <strong class="ceo-neg">-${this.fmt_compact(nf.outflows)}</strong></span>
				</div>
			</article>
		`);

		// Card 3: Accounts Receivable (AR)
		const ar = k.accounts_receivable || {};
		const arOdPct = Number(ar.overdue_pct || 0);
		const arPillCls = arOdPct >= 30 ? "bad" : arOdPct > 0 ? "neutral" : "good";
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Accounts Receivable (AR)")}</span>
					<span class="ceo-delta-pill ${arPillCls}">${arOdPct > 0 ? `${arOdPct.toFixed(1)}% ${__("Overdue")}` : __("Current")}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(ar.gl_balance)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(ar.gl_balance)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Overdue")}: <strong>${this.fmt_compact(ar.overdue_amount)}</strong></span>
					<span>${__("Open Inv.")}: <strong>${this.fmt_qty(ar.open_count)}</strong></span>
				</div>
			</article>
		`);

		// Card 4: Accounts Payable (AP)
		const ap = k.accounts_payable || {};
		const apOdPct = Number(ap.overdue_pct || 0);
		const apPillCls = apOdPct >= 30 ? "bad" : apOdPct > 0 ? "neutral" : "good";
		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Accounts Payable (AP)")}</span>
					<span class="ceo-delta-pill ${apPillCls}">${apOdPct > 0 ? `${apOdPct.toFixed(1)}% ${__("Overdue")}` : __("Current")}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(ap.gl_balance)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(ap.gl_balance)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Overdue")}: <strong>${this.fmt_compact(ap.overdue_amount)}</strong></span>
					<span>${__("Open Bills")}: <strong>${this.fmt_qty(ap.open_count)}</strong></span>
				</div>
			</article>
		`);
	}

	render_tr_currency_strip() {
		const $strip = this.$root.find('[data-el="tr-curr-strip"]').empty();
		const holdings = this.treasury_data?.currency_holdings || [];
		const baseCur = this.treasury_data?.meta?.currency || "AFN";

		if (!holdings.length) {
			$strip.hide();
			return;
		}
		$strip.show();

		holdings.forEach((h) => {
			const isBase = h.currency === baseCur;
			const subLine = isBase
				? `${this.fmt_qty(h.account_count)} ${__("accounts")} · ${Number(h.share_pct || 0).toFixed(1)}% ${__("of liquidity")}`
				: `${__("Base eq.")}: ${this.fmt_exact(h.base_balance)} ${frappe.utils.escape_html(baseCur)} · ${this.fmt_qty(h.account_count)} ${__("accts")}`;

			$strip.append(`
				<div class="ceo-curr-chip">
					<div>
						<span class="ceo-curr-code">${frappe.utils.escape_html(h.currency)}</span>
						<div class="ceo-curr-sub" style="margin-top:4px;">${__("Native Safe / Bank Holding")}</div>
					</div>
					<div class="ceo-curr-vals">
						<div class="ceo-curr-native ${Number(h.native_balance) < -0.005 ? "ceo-neg" : ""}">
							${this.fmt_exact(h.native_balance)} <span style="font-size:11.5px;color:#64748b;font-weight:600;">${frappe.utils.escape_html(h.currency)}</span>
						</div>
						<div class="ceo-curr-sub">${subLine}</div>
					</div>
				</div>
			`);
		});
	}

	render_tr_cashflow_chart() {
		const el = this.$root.find('[data-chart="tr-cashflow"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const cf = this.treasury_data?.cashflow_trajectory || {};
		const cur = this.treasury_data?.meta?.currency || "AFN";
		const hasAny =
			(cf.inflows || []).some((v) => Math.abs(v) > 0.005) ||
			(cf.outflows || []).some((v) => Math.abs(v) > 0.005) ||
			(cf.closing_balances || []).some((v) => Math.abs(v) > 0.005);

		if (!this.echarts_ready || !(cf.labels || []).length || !hasAny) {
			$(el).html(`<div class="ceo-empty-box">${__("No Cash or Bank GL entries posted for the selected scope.")}</div>`);
			return;
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 14, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: cf.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 11 },
			},
			yAxis: [
				{
					type: "value",
					splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
					axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
				},
				{
					type: "value",
					splitLine: { show: false },
					axisLabel: { color: "#0f2942", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
				},
			],
			series: [
				{
					name: __("Cash Inflows"),
					type: "bar",
					barMaxWidth: 22,
					itemStyle: { color: "#047857", borderRadius: [3, 3, 0, 0] },
					data: cf.inflows || [],
				},
				{
					name: __("Cash Outflows"),
					type: "bar",
					barMaxWidth: 22,
					itemStyle: { color: "#dc2626", borderRadius: [3, 3, 0, 0] },
					data: cf.outflows || [],
				},
				{
					name: __("Closing Balance"),
					type: "line",
					yAxisIndex: 1,
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 6,
					lineStyle: { width: 2.5, color: "#0f2942" },
					itemStyle: { color: "#0f2942", borderColor: "#ffffff", borderWidth: 1.5 },
					data: cf.closing_balances || [],
				},
			],
		});
	}

	render_tr_breakdown_chart() {
		const el = this.$root.find('[data-chart="tr-breakdown"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const cur = this.treasury_data?.meta?.currency || "AFN";
		const dim = this.tr_breakdown_dim || "currency";
		const items = (this.treasury_data?.breakdowns?.[dim] || []).filter(
			(r) => Number(r.value || 0) > 0.005
		);

		if (!this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No positive Cash or Bank balances to break down.")}</div>`);
			return;
		}

		const total = items.reduce((acc, r) => acc + Number(r.value || 0), 0);
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			color: ["#0f2942", "#0f766e", "#1e4e79", "#b45309", "#33658a", "#64748b", "#94a3b8"],
			tooltip: {
				trigger: "item",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (p) => {
					const r = items[p.dataIndex];
					const nativeLine =
						r.native !== undefined && r.label !== cur
							? `<div>${__("Native")}: <strong>${this.fmt_exact(r.native)} ${frappe.utils.escape_html(r.label)}</strong></div>`
							: "";
					return `<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(r.label)}</div>
						${nativeLine}
						<div>${__("Balance")}: <strong>${this.fmt_exact(r.value)} ${frappe.utils.escape_html(cur)}</strong></div>
						<div>${__("Share")}: <strong>${Number(p.percent || 0).toFixed(1)}%</strong></div>`;
				},
			},
			legend: {
				bottom: 0,
				left: "center",
				icon: "circle",
				itemWidth: 8,
				itemHeight: 8,
				textStyle: { color: "#475569", fontSize: 11 },
			},
			title: {
				text: this.fmt_compact(total),
				subtext: cur,
				left: "center",
				top: "36%",
				textStyle: { fontSize: 18, fontWeight: 700, color: "#0f172a" },
				subtextStyle: { fontSize: 11, fontWeight: 600, color: "#64748b" },
				itemGap: 2,
			},
			series: [
				{
					type: "pie",
					radius: ["50%", "74%"],
					center: ["50%", "42%"],
					avoidLabelOverlap: true,
					itemStyle: { borderRadius: 4, borderColor: "#ffffff", borderWidth: 2 },
					label: { show: false },
					data: items.map((r) => ({ name: r.label, value: Number(r.value || 0) })),
				},
			],
		});
	}

	render_tr_account_matrix() {
		const $wrap = this.$root.find('[data-el="tr-account-matrix"]').empty();
		const allRows = this.treasury_data?.account_matrix || [];
		const baseCur = this.treasury_data?.meta?.currency || "AFN";
		const q = this.state.tr_acc_search || "";

		let rows = this.tr_active_only ? allRows.filter((r) => r.is_active) : allRows;
		if (q) {
			rows = rows.filter((r) =>
				`${r.label} ${r.account} ${r.parent_label} ${r.account_type} ${r.account_currency}`
					.toLowerCase()
					.includes(q)
			);
		}

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No Cash or Bank accounts match the active filters.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const typeCls = r.account_type === "Bank" ? "pos" : "wtype";
				const shareW = Math.min(Math.max(Number(r.share_pct || 0), 0), 100);
				const closeCls = Number(r.closing_base) < -0.005 ? "ceo-neg" : "";
				const nativeCls = Number(r.closing_native) < -0.005 ? "ceo-neg" : "";

				return `
					<tr class="ceo-tr-acc-row" data-account="${frappe.utils.escape_html(r.account)}" title="${__("Click to open General Ledger")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.label)}</strong>
							<span class="ceo-sub-num" style="margin-bottom:4px;">${frappe.utils.escape_html(r.parent_label)}</span>
							<div class="ceo-share-bar"><div class="ceo-share-fill" style="width:${shareW}%;"></div></div>
						</td>
						<td style="text-align:left;">
							<span class="ceo-meta-tag ${typeCls}">${frappe.utils.escape_html(r.account_type)}</span>
							<span class="ceo-meta-tag">${frappe.utils.escape_html(r.account_currency)}</span>
						</td>
						<td>${this.fmt_exact(r.opening_base)}</td>
						<td class="${Number(r.inflow_base) > 0.005 ? "ceo-pos" : ""}">${this.fmt_exact(r.inflow_base)}</td>
						<td class="${Number(r.outflow_base) > 0.005 ? "ceo-neg" : ""}">${this.fmt_exact(r.outflow_base)}</td>
						<td class="${nativeCls}">
							<strong>${this.fmt_exact(r.closing_native)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.account_currency)}</span>
						</td>
						<td class="${closeCls}">
							<strong>${this.fmt_exact(r.closing_base)}</strong>
							<span class="ceo-sub-num">${Number(r.share_pct || 0).toFixed(1)}% ${__("share")}</span>
						</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Account")}</th>
							<th style="text-align:left;">${__("Type / Currency")}</th>
							<th>${__("Opening")} (${frappe.utils.escape_html(baseCur)})</th>
							<th>${__("Inflows")}</th>
							<th>${__("Outflows")}</th>
							<th>${__("Native Balance")}</th>
							<th>${__("Closing")} (${frappe.utils.escape_html(baseCur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_tr_aging_chart() {
		const el = this.$root.find('[data-chart="tr-aging"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const ag = this.treasury_data?.aging_chart || {};
		const cur = this.treasury_data?.meta?.currency || "AFN";
		const hasAny =
			Number(ag.ar_total || 0) > 0.005 || Number(ag.ap_total || 0) > 0.005;

		if (!this.echarts_ready || !hasAny) {
			$(el).html(`<div class="ceo-empty-box">${__("No open unpaid Sales or Purchase Invoices to age.")}</div>`);
			return;
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 10, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: ag.labels || [],
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#475569", fontSize: 11 },
			},
			yAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
			},
			series: [
				{
					name: __("Receivables (AR)"),
					type: "bar",
					barMaxWidth: 32,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: ag.ar_values || [],
				},
				{
					name: __("Payables (AP)"),
					type: "bar",
					barMaxWidth: 32,
					itemStyle: { color: "#b45309", borderRadius: [4, 4, 0, 0] },
					data: ag.ap_values || [],
				},
			],
		});
	}

	render_tr_party_table(selector, rows, isAR) {
		const $wrap = this.$root.find(selector).empty();
		const cur = this.treasury_data?.meta?.currency || "AFN";

		if (!rows || !rows.length) {
			$wrap.html(
				`<div class="ceo-watch-clear">&#10003; ${
					isAR ? __("No unpaid customer receivables.") : __("No unpaid supplier payables.")
				}</div>`
			);
			return;
		}

		const rowCls = isAR ? "ceo-ar-row" : "ceo-ap-row";
		const bodyHtml = rows
			.map((r) => {
				const od = Number(r.max_overdue_days || 0);
				const pillCls = od >= 60 ? "critical" : od > 0 ? "attention" : "healthy";
				const pillTxt = od > 0 ? `${od}d ${__("Overdue")}` : __("Current");
				return `
					<tr class="${rowCls}" data-party="${frappe.utils.escape_html(r.party)}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.party_name)}</strong>
							<span class="ceo-sub-num">${this.fmt_qty(r.open_invoices)} ${__("open")} · ${this.fmt_qty(r.overdue_invoices)} ${__("overdue")}</span>
						</td>
						<td><span class="ceo-status-pill ${pillCls}">${pillTxt}</span></td>
						<td>${this.fmt_exact(r.overdue_amount)}</td>
						<td><strong>${this.fmt_exact(r.outstanding_amount)}</strong></td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${isAR ? __("Customer") : __("Supplier")}</th>
							<th>${__("Status")}</th>
							<th>${__("Overdue")}</th>
							<th>${__("Outstanding")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	/* ======================================================================
	   DASHBOARD 6 — PROCUREMENT & WORKFORCE (100% Schema-Backed)
	   ====================================================================== */
	render_pw_skeleton() {
		const cardSkel = Array(4)
			.fill(
				`<div class="ceo-kpi-card">
					<div class="ceo-skeleton" style="height:12px;width:48%;"></div>
					<div class="ceo-skeleton" style="height:28px;width:72%;"></div>
					<div class="ceo-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="workspace"]').html(`
			<div class="ceo-kpi-grid-4">${cardSkel}</div>
			<div class="ceo-bento-row">
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
				<div class="ceo-panel"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:310px;"></div></div></div>
			</div>
			<div class="ceo-panel ceo-full-row"><div class="ceo-panel-body"><div class="ceo-skeleton" style="height:220px;"></div></div></div>
		`);
	}

	async load_procurement_workforce() {
		this.dispose_charts();
		this.render_pw_skeleton();
		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.ceo_dashboard.procurement_workforce.get_procurement_and_workforce",
				args: {
					company: this.state.company,
					from_date: this.state.preset === "custom" ? this.state.from_date : "",
					to_date: this.state.preset === "custom" ? this.state.to_date : "",
					preset: this.state.preset === "custom" ? "" : this.state.preset,
					compare_mode: this.state.compare_mode,
					branches: JSON.stringify(this.state.selected_branches),
					supplier_group: this.state.pw_supplier_group,
					department: this.state.pw_department,
				},
			});
			this.pw_data = res.message;
			const m = this.pw_data.meta || {};
			this.state.from_date = m.from_date;
			this.state.to_date = m.to_date;
			this.state.pw_supplier_group = m.supplier_group || "";
			this.state.pw_department = m.department || "";
			this.$root.find('[data-filter="from_date"]').val(m.from_date);
			this.$root.find('[data-filter="to_date"]').val(m.to_date);

			this.render_procurement_workforce();
		} catch (err) {
			this.$root
				.find('[data-el="workspace"]')
				.html(
					`<div class="ceo-coming-card"><h3>${__("Unable to Load Procurement & Workforce")}</h3><p>${__(
						"Please verify your tab permissions or refresh."
					)}</p></div>`
				);
			console.error(err);
		}
	}

	apply_pw_focus() {
		const f = this.pw_focus || "all";
		const showProc = f === "all" || f === "procurement";
		const showHr = f === "all" || f === "workforce";
		this.$root.find(".ceo-pw-proc-section").toggle(showProc);
		this.$root.find(".ceo-pw-hr-section").toggle(showHr);
		setTimeout(() => {
			if (this._on_resize) this._on_resize();
		}, 30);
	}

	render_procurement_workforce() {
		const d = this.pw_data;
		if (!d) return;
		const m = d.meta || {};
		const fl = d.filters || {};
		const cur = m.currency || "AFN";
		const sync = d.sync_health;

		this.$root
			.find('[data-el="subtitle"]')
			.text(
				`${m.company} · ${m.from_date} — ${m.to_date} (${m.compare_label}: ${m.compare_from_date} — ${m.compare_to_date}) · ${__("Updated")} ${m.generated_at}`
			);

		const sgOpts = [
			`<option value="">${__("All Supplier Groups")}</option>`,
			...(fl.supplier_groups || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.supplier_group ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		const deptOpts = [
			`<option value="">${__("All Departments")}</option>`,
			...(fl.departments || []).map(
				(o) =>
					`<option value="${frappe.utils.escape_html(o.value)}" ${
						o.value === m.department ? "selected" : ""
					}>${frappe.utils.escape_html(o.label)}</option>`
			),
		].join("");

		let syncPill = "";
		if (sync && sync.available) {
			const hasErr = Number(sync.failed || 0) > 0;
			const hasPend = Number(sync.pending || 0) > 0;
			const sCls = hasErr ? "critical" : hasPend ? "attention" : "healthy";
			const sTxt = hasErr
				? `${__("Sync Outbox")}: ${sync.failed} ${__("Failed")} · ${sync.pending} ${__("Pending")}`
				: hasPend
					? `${__("Sync Outbox")}: ${sync.pending} ${__("Pending")}`
					: `${__("Sync Outbox")}: ${__("Healthy")}`;
			syncPill = `<span class="ceo-status-pill ${sCls}" title="${__("Read-only Branch Sync Outbox status")}">${sTxt}</span>`;
		}

		this.$root.find('[data-el="workspace"]').html(`
			<section class="ceo-subbar">
				<div class="ceo-filter-cluster">
					<span class="ceo-field-label">${__("View")}</span>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-pw-focus-btn ${this.pw_focus === "all" ? "active" : ""}" data-pw-focus="all">${__("All Operations")}</button>
						<button type="button" class="ceo-sort-btn ceo-pw-focus-btn ${this.pw_focus === "procurement" ? "active" : ""}" data-pw-focus="procurement">${__("Procurement")}</button>
						<button type="button" class="ceo-sort-btn ceo-pw-focus-btn ${this.pw_focus === "workforce" ? "active" : ""}" data-pw-focus="workforce">${__("Workforce & HR")}</button>
					</div>
				</div>
				<div class="ceo-filter-cluster">
					${syncPill}
					<select class="ceo-select" data-pw-filter="supplier_group">${sgOpts}</select>
					<select class="ceo-select" data-pw-filter="department">${deptOpts}</select>
				</div>
			</section>

			<section class="ceo-kpi-grid-4" data-el="pw-kpis"></section>

			<section class="ceo-bento-row ceo-pw-proc-section">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Procurement Spend vs. PO Commitments")}</h3>
							<p class="ceo-panel-sub">${frappe.utils.escape_html(d.procurement_trajectory?.granularity || "Daily")} ${__("invoiced purchases vs. new Purchase Orders raised")} (${frappe.utils.escape_html(cur)})</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pw-spend"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Top Suppliers by Spend")}</h3>
							<p class="ceo-panel-sub">${__("Net Purchase Invoice spend in period — click any bar for invoices")}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pw-suppliers"></div>
					</div>
				</div>
			</section>

			<section class="ceo-panel ceo-full-row ceo-pw-proc-section">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Open Purchase Orders & Incoming Cargo Shipments")}</h3>
						<p class="ceo-panel-sub">${__("Live unreceived orders with Cargo Company, Tracking #, and Expected Arrival Date — click row to open PO")}</p>
					</div>
					<div class="ceo-filter-cluster">
						<input
							type="text"
							class="ceo-search-sm"
							data-pw-action="search-po"
							placeholder="${__("Search PO, supplier, cargo...")}"
							value="${frappe.utils.escape_html(this.state.pw_po_search || "")}"
						/>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-pw-po-btn ${this.pw_po_filter === "all" ? "active" : ""}" data-pw-po="all">${__("All Open")}</button>
							<button type="button" class="ceo-sort-btn ceo-pw-po-btn ${this.pw_po_filter === "delayed" ? "active" : ""}" data-pw-po="delayed">${__("Delayed")}</button>
							<button type="button" class="ceo-sort-btn ceo-pw-po-btn ${this.pw_po_filter === "cargo" ? "active" : ""}" data-pw-po="cargo">${__("Cargo Tracked")}</button>
						</div>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="pw-open-pos"></div>
			</section>

			<section class="ceo-panel ceo-full-row ceo-pw-proc-section">
				<div class="ceo-panel-head">
					<div>
						<h3 class="ceo-panel-title">${__("Pending Material & Branch Transfer Requests")}</h3>
						<p class="ceo-panel-sub">${__("Open submitted Material Requests awaiting transfer or purchase — click row to open")}</p>
					</div>
					<div class="ceo-sort-pills">
						<button type="button" class="ceo-sort-btn ceo-pw-mr-btn ${this.pw_mr_filter === "all" ? "active" : ""}" data-pw-mr="all">${__("All")}</button>
						<button type="button" class="ceo-sort-btn ceo-pw-mr-btn ${this.pw_mr_filter === "Material Transfer" ? "active" : ""}" data-pw-mr="Material Transfer">${__("Transfers")}</button>
						<button type="button" class="ceo-sort-btn ceo-pw-mr-btn ${this.pw_mr_filter === "Purchase" ? "active" : ""}" data-pw-mr="Purchase">${__("Purchases")}</button>
					</div>
				</div>
				<div class="ceo-panel-body" style="padding:0;" data-el="pw-pending-mrs"></div>
			</section>

			<section class="ceo-bento-row ceo-pw-hr-section">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Workforce Headcount & Payroll Distribution")}</h3>
							<p class="ceo-panel-sub">${__("Active employees alongside period net payroll")} (${frappe.utils.escape_html(cur)})</p>
						</div>
						<div class="ceo-sort-pills">
							<button type="button" class="ceo-sort-btn ceo-pw-hrdim-btn ${this.pw_hr_dim === "branch" ? "active" : ""}" data-pw-hrdim="branch">${__("By Branch")}</button>
							<button type="button" class="ceo-sort-btn ceo-pw-hrdim-btn ${this.pw_hr_dim === "department" ? "active" : ""}" data-pw-hrdim="department">${__("By Department")}</button>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pw-hr-dist"></div>
					</div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Attendance Status Breakdown")}</h3>
							<p class="ceo-panel-sub">${__("Submitted HRMS Attendance records for selected date range")}</p>
						</div>
					</div>
					<div class="ceo-panel-body">
						<div class="ceo-echart-box" data-chart="pw-attendance"></div>
					</div>
				</div>
			</section>

			<section class="ceo-bento-even ceo-pw-hr-section">
				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Branch Workforce & Payroll Matrix")}</h3>
							<p class="ceo-panel-sub">${__("Click any branch row to filter the command center")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="pw-hr-matrix"></div>
				</div>

				<div class="ceo-panel">
					<div class="ceo-panel-head">
						<div>
							<h3 class="ceo-panel-title">${__("Employee Expense Claims")}</h3>
							<p class="ceo-panel-sub">${__("Pending approvals and period claims — click row to open Expense Claim")}</p>
						</div>
					</div>
					<div class="ceo-panel-body" style="padding:0;" data-el="pw-expense-claims"></div>
				</div>
			</section>
		`);

		this.render_pw_kpis();
		this.render_pw_spend_chart();
		this.render_pw_suppliers_chart();
		this.render_pw_open_pos();
		this.render_pw_pending_mrs();
		this.render_pw_hr_chart();
		this.render_pw_attendance_chart();
		this.render_pw_hr_branch_matrix();
		this.render_pw_expense_claims();
		this.apply_pw_focus();
	}

	render_pw_kpis() {
		const $grid = this.$root.find('[data-el="pw-kpis"]').empty();
		const k = this.pw_data?.kpis || {};
		const cur = this.pw_data?.meta?.currency || "AFN";

		// Card 1: Purchase Spend
		const ps = k.purchase_spend || {};
		const psCls = ps.direction === "up" ? "neutral" : ps.direction === "down" ? "good" : "neutral";
		const psArrow = ps.direction === "up" ? "&#9650;" : ps.direction === "down" ? "&#9660;" : "&mdash;";
		const psLbl = ps.direction === "flat" ? "0.0%" : `${Math.abs(Number(ps.pct || 0)).toFixed(1)}%`;

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Purchase Spend (Period)")}</span>
					<span class="ceo-delta-pill ${psCls}">${psArrow} ${psLbl}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(ps.current)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(ps.current)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
					${this.build_sparkline_svg(ps.sparkline || [], "#0f2942")}
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Purchase Bills")}: <strong>${this.fmt_qty(ps.bill_count)}</strong></span>
					<span>${__("Suppliers")}: <strong>${this.fmt_qty(ps.active_suppliers)}</strong></span>
				</div>
			</article>
		`);

		// Card 2: Open PO Pipeline & Cargo
		const po = k.open_po_pipeline || {};
		const delayed = Number(po.delayed_count || 0);
		const poPillCls = delayed > 0 ? "bad" : Number(po.open_po_count || 0) > 0 ? "good" : "neutral";
		const poBadge = delayed > 0 ? `${delayed} ${__("Delayed")}` : __("On Track");

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Open PO / Incoming Value")}</span>
					<span class="ceo-delta-pill ${poPillCls}">${poBadge}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(po.pending_value)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(po.pending_value)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Open POs")}: <strong>${this.fmt_qty(po.open_po_count)}</strong> (${this.fmt_qty(po.cargo_tracked_count)} ${__("cargo")})</span>
					<span>${__("Open MRs")}: <strong>${this.fmt_qty(po.pending_mr_count)}</strong></span>
				</div>
			</article>
		`);

		// Card 3: Active Workforce & Attendance
		const wf = k.active_workforce || {};
		const attRate = Number(wf.attendance_rate_pct || 0);
		const wfPillCls = Number(wf.attendance_marks || 0) === 0 ? "neutral" : attRate >= 90 ? "good" : attRate >= 75 ? "neutral" : "bad";
		const wfBadge = Number(wf.attendance_marks || 0) > 0 ? `${attRate.toFixed(1)}% ${__("Attend.")}` : __("No Logs");

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Active Workforce")}</span>
					<span class="ceo-delta-pill ${wfPillCls}">${wfBadge}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure">
						${this.fmt_qty(wf.active_employees)}<span class="ceo-kpi-unit">${__("Staff")}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Branches")}: <strong>${this.fmt_qty(wf.active_branches)}</strong></span>
					<span>${__("Departments")}: <strong>${this.fmt_qty(wf.active_departments)}</strong></span>
				</div>
			</article>
		`);

		// Card 4: Period Payroll & Expense Claims
		const pr = k.payroll_and_claims || {};
		const prCls = pr.direction === "up" ? "neutral" : pr.direction === "down" ? "good" : "neutral";
		const prArrow = pr.direction === "up" ? "&#9650;" : pr.direction === "down" ? "&#9660;" : "&mdash;";
		const prLbl = pr.direction === "flat" ? "0.0%" : `${Math.abs(Number(pr.pct || 0)).toFixed(1)}%`;

		$grid.append(`
			<article class="ceo-kpi-card">
				<div class="ceo-kpi-head">
					<span class="ceo-kpi-title">${__("Period Net Payroll")}</span>
					<span class="ceo-delta-pill ${prCls}">${prArrow} ${prLbl}</span>
				</div>
				<div class="ceo-kpi-body">
					<div class="ceo-kpi-figure" title="${this.fmt_exact(pr.current)} ${frappe.utils.escape_html(cur)}">
						${this.fmt_accounting_short(pr.current)}<span class="ceo-kpi-unit">${frappe.utils.escape_html(cur)}</span>
					</div>
				</div>
				<div class="ceo-kpi-foot">
					<span>${__("Gross Pay")}: <strong>${this.fmt_compact(pr.gross_pay)}</strong></span>
					<span>${__("Pending Claims")}: <strong>${this.fmt_qty(pr.pending_claims_count)}</strong></span>
				</div>
			</article>
		`);
	}

	render_pw_spend_chart() {
		const el = this.$root.find('[data-chart="pw-spend"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const tr = this.pw_data?.procurement_trajectory || {};
		const cur = this.pw_data?.meta?.currency || "AFN";
		const hasAny =
			(tr.invoiced_spend || []).some((v) => Math.abs(v) > 0.005) ||
			(tr.po_committed || []).some((v) => Math.abs(v) > 0.005);

		if (!this.echarts_ready || !(tr.labels || []).length || !hasAny) {
			$(el).html(`<div class="ceo-empty-box">${__("No purchase invoices or orders posted in the selected period.")}</div>`);
			return;
		}

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 10, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: tr.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#64748b", fontSize: 11 },
			},
			yAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
			},
			series: [
				{
					name: __("Invoiced Spend"),
					type: "bar",
					barMaxWidth: 24,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: tr.invoiced_spend || [],
				},
				{
					name: __("PO Commitments"),
					type: "bar",
					barMaxWidth: 24,
					itemStyle: { color: "#0f766e", borderRadius: [4, 4, 0, 0] },
					data: tr.po_committed || [],
				},
			],
		});
	}

	render_pw_suppliers_chart() {
		const el = this.$root.find('[data-chart="pw-suppliers"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const items = [...(this.pw_data?.top_suppliers || [])];
		const cur = this.pw_data?.meta?.currency || "AFN";
		if (!this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No supplier spend posted in the selected period.")}</div>`);
			return;
		}

		const ordered = items.reverse();
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					const p = (params || [])[0];
					if (!p) return "";
					const r = ordered[p.dataIndex];
					return `<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(r.label)}</div>
						<div>${__("Net Spend")}: <strong>${this.fmt_exact(r.net_spend)} ${frappe.utils.escape_html(cur)}</strong></div>
						<div>${__("Share")}: <strong>${Number(r.share_pct || 0).toFixed(1)}%</strong></div>`;
				},
			},
			grid: { left: 8, right: 56, top: 8, bottom: 8, containLabel: true },
			xAxis: {
				type: "value",
				splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
				axisLabel: { color: "#64748b", fontSize: 10.5, formatter: (v) => this.fmt_compact(v) },
			},
			yAxis: {
				type: "category",
				data: ordered.map((r) => (r.label.length > 24 ? `${r.label.slice(0, 22)}…` : r.label)),
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#334155", fontSize: 11, fontWeight: 500 },
			},
			series: [
				{
					type: "bar",
					barMaxWidth: 18,
					itemStyle: { color: "#1e3a5f", borderRadius: [0, 4, 4, 0] },
					label: {
						show: true,
						position: "right",
						color: "#334155",
						fontSize: 10.5,
						fontWeight: 600,
						formatter: (p) => this.fmt_compact(p.value),
					},
					data: ordered.map((r) => ({ value: r.net_spend, supplier: r.supplier })),
				},
			],
		});

		chart.on("click", (params) => {
			const supp = params?.data?.supplier;
			if (!supp) return;
			const m = this.pw_data?.meta || {};
			frappe.route_options = { company: m.company || this.state.company, supplier: supp, docstatus: 1 };
			frappe.set_route("List", "Purchase Invoice");
		});
	}

	render_pw_open_pos() {
		const $wrap = this.$root.find('[data-el="pw-open-pos"]').empty();
		const allRows = this.pw_data?.open_pos || [];
		const cur = this.pw_data?.meta?.currency || "AFN";
		const filter = this.pw_po_filter || "all";
		const q = this.state.pw_po_search || "";

		let rows = allRows;
		if (filter === "delayed") rows = rows.filter((r) => r.is_delayed);
		else if (filter === "cargo") rows = rows.filter((r) => r.has_cargo);
		if (q) {
			rows = rows.filter((r) =>
				`${r.name} ${r.supplier_name} ${r.branch_label} ${r.cargo_company} ${r.cargo_tracking_number}`
					.toLowerCase()
					.includes(q)
			);
		}

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No open Purchase Orders match the active filters.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				let etaPill;
				if (r.is_delayed) {
					etaPill = `<span class="ceo-status-pill critical">${__("Delayed")} ${Math.abs(r.days_to_eta)}d</span>`;
				} else if (r.days_to_eta <= 5) {
					etaPill = `<span class="ceo-status-pill attention">${__("Due in")} ${r.days_to_eta}d</span>`;
				} else {
					etaPill = `<span class="ceo-status-pill healthy">${__("On Track")}</span>`;
				}
				const cargoTxt = r.has_cargo
					? `<strong style="color:#0f172a;">${frappe.utils.escape_html(r.cargo_company || "—")}</strong>
					   <span class="ceo-sub-num">${frappe.utils.escape_html(r.cargo_tracking_number || __("No Tracking #"))}</span>`
					: `<span style="color:#94a3b8;">&mdash;</span>`;
				const recW = Math.min(Math.max(Number(r.per_received || 0), 0), 100);

				return `
					<tr class="ceo-po-row" data-po="${frappe.utils.escape_html(r.name)}" title="${__("Click to open Purchase Order")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.transaction_date)} · ${frappe.utils.escape_html(r.status)}</span>
						</td>
						<td style="text-align:left;">
							<strong style="color:#334155;">${frappe.utils.escape_html(r.supplier_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.branch_label)}</span>
						</td>
						<td style="text-align:left;">${cargoTxt}</td>
						<td>
							<div>${frappe.utils.escape_html(r.eta_date)}</div>
							<div style="margin-top:3px;">${etaPill}</div>
						</td>
						<td>
							<div class="ceo-budget-wrap">
								<span><strong>${Number(r.per_received || 0).toFixed(0)}%</strong></span>
								<div class="ceo-budget-track"><div class="ceo-budget-fill" style="width:${recW}%;background:#0f766e;"></div></div>
							</div>
						</td>
						<td>${Number(r.per_billed || 0).toFixed(0)}%</td>
						<td>
							<strong>${this.fmt_exact(r.pending_receipt_value)}</strong>
							<span class="ceo-sub-num">${__("Total")}: ${this.fmt_compact(r.order_total)}</span>
						</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Purchase Order")}</th>
							<th style="text-align:left;">${__("Supplier / Branch")}</th>
							<th style="text-align:left;">${__("Cargo & Tracking")}</th>
							<th>${__("Expected Arrival")}</th>
							<th>${__("Received")}</th>
							<th>${__("Billed")}</th>
							<th>${__("Pending Value")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_pw_pending_mrs() {
		const $wrap = this.$root.find('[data-el="pw-pending-mrs"]').empty();
		const allRows = this.pw_data?.pending_mrs || [];
		const filter = this.pw_mr_filter || "all";

		const rows =
			filter === "all" ? allRows : allRows.filter((r) => r.request_type === filter);

		if (!rows.length) {
			$wrap.html(`<div class="ceo-watch-clear">&#10003; ${__("No pending Material Requests under the active filters.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const typeCls = r.request_type === "Material Transfer" ? "pos" : "wtype";
				const duePill = r.is_overdue
					? `<span class="ceo-status-pill critical">${__("Overdue")} ${Math.abs(r.days_diff)}d</span>`
					: `<span class="ceo-status-pill neutral">${frappe.utils.escape_html(r.schedule_date)}</span>`;
				const w = Math.min(Math.max(Number(r.progress_pct || 0), 0), 100);
				return `
					<tr class="ceo-mr-row" data-mr="${frappe.utils.escape_html(r.name)}" title="${__("Click to open Material Request")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.transaction_date)}</span>
						</td>
						<td style="text-align:left;"><span class="ceo-meta-tag ${typeCls}">${frappe.utils.escape_html(r.request_type)}</span></td>
						<td style="text-align:left;">
							<strong style="color:#334155;">${frappe.utils.escape_html(r.warehouse)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.branch_label)}</span>
						</td>
						<td>${duePill}</td>
						<td>
							<div class="ceo-budget-wrap">
								<span><strong>${Number(r.progress_pct || 0).toFixed(0)}%</strong></span>
								<div class="ceo-budget-track"><div class="ceo-budget-fill" style="width:${w}%;"></div></div>
							</div>
						</td>
						<td><span class="ceo-status-pill neutral">${frappe.utils.escape_html(r.status)}</span></td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Request #")}</th>
							<th style="text-align:left;">${__("Type")}</th>
							<th style="text-align:left;">${__("Target Warehouse / Branch")}</th>
							<th>${__("Required By")}</th>
							<th>${__("Progress")}</th>
							<th>${__("Status")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_pw_hr_chart() {
		const el = this.$root.find('[data-chart="pw-hr-dist"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const wf = this.pw_data?.workforce || {};
		const cur = this.pw_data?.meta?.currency || "AFN";
		const isBranch = this.pw_hr_dim === "branch";
		const rows = isBranch ? wf.branch_summary || [] : wf.dept_summary || [];

		if (!this.echarts_ready || !rows.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No active employee or payroll records for the selected scope.")}</div>`);
			return;
		}

		const labels = rows.map((r) => (isBranch ? r.branch_label : r.department));
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow", shadowStyle: { color: "rgba(15, 23, 42, 0.04)" } },
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (params) => {
					if (!params || !params.length) return "";
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						const valTxt =
							p.seriesType === "line"
								? `${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}`
								: `${this.fmt_qty(p.value)} ${__("Staff")}`;
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${valTxt}</span>
						</div>`;
					});
					return html;
				},
			},
			legend: {
				top: 0,
				right: 4,
				icon: "roundRect",
				itemWidth: 10,
				itemHeight: 10,
				textStyle: { color: "#475569", fontSize: 11.5 },
			},
			grid: { left: 10, right: 14, top: 36, bottom: 8, containLabel: true },
			xAxis: {
				type: "category",
				data: labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: { color: "#475569", fontSize: 11 },
			},
			yAxis: [
				{
					type: "value",
					minInterval: 1,
					splitLine: { lineStyle: { color: "#f1f5f9", type: "dashed" } },
					axisLabel: { color: "#64748b", fontSize: 11 },
				},
				{
					type: "value",
					splitLine: { show: false },
					axisLabel: { color: "#047857", fontSize: 11, formatter: (v) => this.fmt_compact(v) },
				},
			],
			series: [
				{
					name: __("Active Headcount"),
					type: "bar",
					barMaxWidth: 28,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: rows.map((r) => r.headcount),
				},
				{
					name: __("Period Net Payroll"),
					type: "line",
					yAxisIndex: 1,
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 6,
					lineStyle: { width: 2.4, color: "#047857" },
					itemStyle: { color: "#047857", borderColor: "#ffffff", borderWidth: 1.5 },
					data: rows.map((r) => r.net_pay),
				},
			],
		});
	}

	render_pw_attendance_chart() {
		const el = this.$root.find('[data-chart="pw-attendance"]')[0];
		if (!el) return;
		const existing = this.echarts_ready ? echarts.getInstanceByDom(el) : null;
		if (existing) existing.dispose();

		const wf = this.pw_data?.workforce || {};
		const items = wf.attendance_breakdown || [];
		if (!this.echarts_ready || !items.length) {
			$(el).html(`<div class="ceo-empty-box">${__("No submitted Attendance records in the selected date range.")}</div>`);
			return;
		}

		const colorMap = {
			Present: "#047857",
			"Work From Home": "#0f766e",
			"Half Day": "#b45309",
			"On Leave": "#64748b",
			Absent: "#b91c1c",
		};
		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 400,
			tooltip: {
				trigger: "item",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				textStyle: { color: "#f8fafc", fontSize: 12 },
				formatter: (p) =>
					`<div style="font-weight:700;color:#cbd5e1;margin-bottom:3px;">${frappe.utils.escape_html(p.name)}</div>
					<div>${__("Records")}: <strong>${this.fmt_qty(p.value)}</strong> (${Number(p.percent || 0).toFixed(1)}%)</div>`,
			},
			legend: {
				bottom: 0,
				left: "center",
				icon: "circle",
				itemWidth: 8,
				itemHeight: 8,
				textStyle: { color: "#475569", fontSize: 11 },
			},
			title: {
				text: `${Number(wf.attendance_rate_pct || 0).toFixed(1)}%`,
				subtext: __("Attendance"),
				left: "center",
				top: "36%",
				textStyle: { fontSize: 18, fontWeight: 700, color: "#0f172a" },
				subtextStyle: { fontSize: 11, fontWeight: 600, color: "#64748b" },
				itemGap: 2,
			},
			series: [
				{
					type: "pie",
					radius: ["50%", "74%"],
					center: ["50%", "42%"],
					itemStyle: { borderRadius: 4, borderColor: "#ffffff", borderWidth: 2 },
					label: { show: false },
					data: items.map((r) => ({
						name: r.label,
						value: r.value,
						itemStyle: { color: colorMap[r.label] || "#1e3a5f" },
					})),
				},
			],
		});
	}

	render_pw_hr_branch_matrix() {
		const $wrap = this.$root.find('[data-el="pw-hr-matrix"]').empty();
		const rows = this.pw_data?.workforce?.branch_summary || [];
		const cur = this.pw_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(`<div class="ceo-empty-box">${__("No active employees or payroll entries in the selected scope.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const attTxt =
					Number(r.attendance_marks || 0) > 0
						? `${Number(r.attendance_rate_pct || 0).toFixed(1)}%`
						: "—";
				return `
					<tr class="ceo-lb-row" data-branch-key="${frappe.utils.escape_html(r.branch_key)}">
						<td style="text-align:left;"><strong style="color:#0f172a;">${frappe.utils.escape_html(r.branch_label)}</strong></td>
						<td><strong>${this.fmt_qty(r.headcount)}</strong></td>
						<td>${attTxt}</td>
						<td>${this.fmt_exact(r.gross_pay)}</td>
						<td><strong>${this.fmt_exact(r.net_pay)}</strong></td>
						<td>${this.fmt_exact(r.expense_claims)}</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Branch")}</th>
							<th>${__("Active Staff")}</th>
							<th>${__("Attend. %")}</th>
							<th>${__("Gross Pay")}</th>
							<th>${__("Net Pay")} (${frappe.utils.escape_html(cur)})</th>
							<th>${__("Claims")}</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	render_pw_expense_claims() {
		const $wrap = this.$root.find('[data-el="pw-expense-claims"]').empty();
		const rows = this.pw_data?.workforce?.expense_claims || [];
		const cur = this.pw_data?.meta?.currency || "AFN";

		if (!rows.length) {
			$wrap.html(`<div class="ceo-watch-clear">&#10003; ${__("No pending or period employee expense claims.")}</div>`);
			return;
		}

		const bodyHtml = rows
			.map((r) => {
				const pillCls = r.is_pending ? "attention" : "healthy";
				return `
					<tr class="ceo-ec-row" data-ec="${frappe.utils.escape_html(r.name)}" title="${__("Click to open Expense Claim")}">
						<td style="text-align:left;">
							<strong style="color:#0f172a;">${frappe.utils.escape_html(r.employee_name)}</strong>
							<span class="ceo-sub-num">${frappe.utils.escape_html(r.branch_label)} · ${frappe.utils.escape_html(r.posting_date)}</span>
						</td>
						<td><span class="ceo-status-pill ${pillCls}">${frappe.utils.escape_html(r.status)}</span></td>
						<td>${this.fmt_exact(r.claimed_amount)}</td>
						<td><strong>${this.fmt_exact(r.sanctioned_amount || r.claimed_amount)}</strong></td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="ceo-lb-wrap">
				<table class="ceo-lb-table">
					<thead>
						<tr>
							<th style="text-align:left;">${__("Employee")}</th>
							<th>${__("Status")}</th>
							<th>${__("Claimed")}</th>
							<th>${__("Sanctioned")} (${frappe.utils.escape_html(cur)})</th>
						</tr>
					</thead>
					<tbody>${bodyHtml}</tbody>
				</table>
			</div>
		`);
	}

	fmt_accounting_short(value) {
		const n = Number(value || 0);
		const abs = Math.abs(n);
		let str;
		if (abs >= 1_000_000_000) str = `${(abs / 1_000_000_000).toFixed(2)}B`;
		else if (abs >= 1_000_000) str = `${(abs / 1_000_000).toFixed(2)}M`;
		else if (abs >= 100_000) str = `${(abs / 1_000).toFixed(1)}K`;
		else str = abs.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 0 });
		return n < -0.005 ? `(${str})` : str;
	}

	fmt_exact(value) {
		const n = Number(value || 0);
		const abs = Math.abs(n).toLocaleString("en-US", {
			minimumFractionDigits: 2,
			maximumFractionDigits: 2,
		});
		return n < -0.005 ? `(${abs})` : abs;
	}

	fmt_compact(value) {
		const n = Number(value || 0);
		const abs = Math.abs(n);
		let s;
		if (abs >= 1_000_000) s = `${(abs / 1_000_000).toFixed(2)}M`;
		else if (abs >= 1_000) s = `${(abs / 1_000).toFixed(1)}K`;
		else s = abs.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 0 });
		return n < -0.005 ? `(${s})` : s;
	}

	fmt_qty(value) {
		return Number(value || 0).toLocaleString("en-US", {
			minimumFractionDigits: 0,
			maximumFractionDigits: 0,
		});
	}

	fmt_pct(value) {
		return `${Number(value || 0).toFixed(1)}%`;
	}
}
