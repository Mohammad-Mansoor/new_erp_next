/* global frappe, __, echarts */

frappe.pages["branch-financial-statements"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Branch Financial Statements"),
		single_column: true,
	});

	// Hide redundant default Frappe page chrome so our executive masthead owns the layout cleanly
	$(wrapper).find(".page-head").hide();

	wrapper.bfs_controller = new BranchFinancialStatementsController(page, wrapper);
	wrapper.bfs_controller.init();
};

frappe.pages["branch-financial-statements"].on_page_show = function (wrapper) {
	if (wrapper.bfs_controller && wrapper.bfs_controller.initialized) {
		wrapper.bfs_controller.refresh();
	}
};

class BranchFinancialStatementsController {
	constructor(page, wrapper) {
		this.page = page;
		this.wrapper = wrapper;
		this.initialized = false;
		this.context = null;
		this.data = null;
		this.echarts_instances = [];
		this.echarts_ready = false;
		this.collapsed_groups = new Set();

		this.state = {
			statement: "profit_and_loss",
			company: "",
			preset: "ytd",
			from_date: "",
			to_date: "",
			view_mode: "comparative",
			periodicity: "Monthly",
			selected_branches: [], // empty = all authorized branches
			show_zero_values: false,
			show_visuals: true,
			search_term: "",
		};
	}

	async init() {
		this.render_shell();
		await Promise.all([this.load_echarts(), this.load_context()]);
		this.bind_resize_observer();
		this.initialized = true;
		await this.refresh();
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

	render_shell() {
		const canOpenDashboards = Boolean(frappe.boot && frappe.boot.ceo_command_center && frappe.boot.ceo_command_center.can_access);
		const dashboardsBtnHtml = canOpenDashboards
			? `<button type="button" class="bfs-btn" data-action="open-dashboards">${__("Dashboards")}</button>`
			: "";

		this.$root = $(`
			<div class="bfs-root">
				<header class="bfs-masthead">
					<div class="bfs-masthead-top">
						<div>
							<div class="bfs-eyebrow" data-el="eyebrow">${__("CPA FINANCIAL STATEMENTS")}</div>
							<h1 class="bfs-title" data-el="hero-title">${__("Branch Financial Statements")}</h1>
							<p class="bfs-subtitle" data-el="hero-sub">${__("Loading accounting context...")}</p>
						</div>
						<div class="bfs-masthead-actions">
							${dashboardsBtnHtml}
							<button type="button" class="bfs-btn" data-action="print">${__("Print")}</button>
							<button type="button" class="bfs-btn" data-action="refresh">${__("Refresh")}</button>
							<button type="button" class="bfs-btn" data-action="export-single">${__("Export Excel")}</button>
							<button type="button" class="bfs-btn bfs-btn-primary" data-action="export-package">${__("Export CFO Package")}</button>
						</div>
					</div>
					<nav class="bfs-tabs-rail" role="tablist" aria-label="${__("Statement Type")}">
						<div class="bfs-tabs-left">
							<button type="button" class="bfs-tab-btn active" data-statement="profit_and_loss" role="tab" aria-selected="true">
								${__("Profit & Loss Statement")}
							</button>
							<button type="button" class="bfs-tab-btn" data-statement="balance_sheet" role="tab" aria-selected="false">
								${__("Balance Sheet")}
							</button>
						</div>
						<div class="bfs-tabs-right">
							<span class="bfs-schema-badge" title="${__("100% derived from GL Entry, Account master, and Branch Accounting Dimension")}">
								${__("GL & Schema Verified")}
							</span>
						</div>
					</nav>
				</header>

				<section class="bfs-filter-bar">
					<div class="bfs-filter-row">
						<div class="bfs-filter-cluster">
							<span class="bfs-field-label">${__("Entity")}</span>
							<select class="bfs-select" data-filter="company"></select>

							<div class="bfs-preset-group" data-el="presets" role="group" aria-label="${__("Date Presets")}">
								<button type="button" class="bfs-preset-btn" data-preset="mtd">${__("MTD")}</button>
								<button type="button" class="bfs-preset-btn" data-preset="last_month">${__("Last Mo")}</button>
								<button type="button" class="bfs-preset-btn" data-preset="qtd">${__("QTD")}</button>
								<button type="button" class="bfs-preset-btn active" data-preset="ytd">${__("YTD")}</button>
								<button type="button" class="bfs-preset-btn" data-preset="full_fy">${__("Full FY")}</button>
							</div>
						</div>

						<div class="bfs-filter-cluster">
							<span class="bfs-field-label" data-el="from-date-label">${__("From")}</span>
							<input type="date" class="bfs-date-input" data-filter="from_date" />
							<span style="color:#94a3b8;font-size:12px;">&rarr;</span>
							<span class="bfs-field-label" data-el="to-date-label" style="display:none;">${__("As of")}</span>
							<input type="date" class="bfs-date-input" data-filter="to_date" />

							<select class="bfs-select" data-filter="view_mode" title="${__("Comparison Mode")}">
								<option value="comparative">${__("Comparative (By Branch)")}</option>
								<option value="period">${__("Period Trend")}</option>
							</select>

							<select class="bfs-select" data-filter="periodicity" data-el="periodicity-wrap" style="display:none;" title="${__("Periodicity")}">
								<option value="Monthly">${__("Monthly")}</option>
								<option value="Quarterly">${__("Quarterly")}</option>
								<option value="Half-Yearly">${__("Half-Yearly")}</option>
								<option value="Yearly">${__("Yearly")}</option>
								<option value="Total">${__("Full Period Total")}</option>
							</select>
						</div>
					</div>

					<div class="bfs-branch-strip">
						<div class="bfs-branch-pills" data-el="branch-pills"></div>
						<div class="bfs-filter-toggles">
							<label>
								<input type="checkbox" data-filter="show_zero_values" />
								${__("Show Zero Accounts")}
							</label>
							<label>
								<input type="checkbox" data-filter="show_visuals" checked />
								${__("Show Analytics & Charts")}
							</label>
						</div>
					</div>
				</section>

				<div data-el="diagnostics"></div>
				<section class="bfs-kpi-grid" data-el="kpi-grid"></section>
				<section class="bfs-charts-grid" data-el="charts-grid"></section>
				<section class="bfs-statement-card" data-el="statement-card"></section>
			</div>
		`);

		$(this.page.body).empty().append(this.$root);
		this.bind_events();
	}

	bind_events() {
		// Masthead actions
		this.$root.on("click", '[data-action="open-dashboards"]', () =>
			frappe.set_route("ceo-command-center")
		);
		this.$root.on("click", '[data-action="print"]', () => window.print());
		this.$root.on("click", '[data-action="refresh"]', () => this.refresh());
		this.$root.on("click", '[data-action="export-single"]', () => this.export_excel(false));
		this.$root.on("click", '[data-action="export-package"]', () => this.export_excel(true));

		// Statement Tabs
		this.$root.on("click", ".bfs-tab-btn", (e) => {
			const stmt = $(e.currentTarget).data("statement");
			if (!stmt || stmt === this.state.statement) return;
			this.state.statement = stmt;
			this.$root.find(".bfs-tab-btn").removeClass("active").attr("aria-selected", "false");
			$(e.currentTarget).addClass("active").attr("aria-selected", "true");
			this.update_date_labels();
			this.collapsed_groups.clear();
			this.refresh();
		});

		// Date Presets
		this.$root.on("click", ".bfs-preset-btn", (e) => {
			const preset = $(e.currentTarget).attr("data-preset");
			if (!preset) return;
			this.apply_date_preset(preset);
			this.refresh();
		});

		// Entity / Dates / Modes
		this.$root.find('[data-filter="company"]').on("change", async (e) => {
			this.state.company = $(e.currentTarget).val();
			this.state.selected_branches = [];
			await this.load_context(this.state.company);
			this.refresh();
		});

		this.$root.find('[data-filter="from_date"]').on("change", (e) => {
			this.state.from_date = $(e.currentTarget).val();
			this.set_preset_ui("custom");
			this.refresh();
		});

		this.$root.find('[data-filter="to_date"]').on("change", (e) => {
			this.state.to_date = $(e.currentTarget).val();
			this.set_preset_ui("custom");
			this.refresh();
		});

		this.$root.find('[data-filter="view_mode"]').on("change", (e) => {
			this.state.view_mode = $(e.currentTarget).val();
			this.update_periodicity_visibility();
			this.update_date_labels();
			this.refresh();
		});

		this.$root.find('[data-filter="periodicity"]').on("change", (e) => {
			this.state.periodicity = $(e.currentTarget).val();
			this.refresh();
		});

		this.$root.find('[data-filter="show_zero_values"]').on("change", (e) => {
			this.state.show_zero_values = $(e.currentTarget).is(":checked");
			this.refresh();
		});

		this.$root.find('[data-filter="show_visuals"]').on("change", (e) => {
			this.state.show_visuals = $(e.currentTarget).is(":checked");
			this.$root.find('[data-el="charts-grid"]').toggle(this.state.show_visuals);
			if (this.state.show_visuals && this.data) {
				this.render_charts();
			} else {
				this.dispose_charts();
			}
		});

		// Branch pill toggles
		this.$root.on("click", ".bfs-pill[data-branch]", (e) => {
			const $btn = $(e.currentTarget);
			if ($btn.hasClass("locked")) return;

			const val = $btn.attr("data-branch");
			if (val === "__ALL__") {
				this.state.selected_branches = [];
			} else {
				const idx = this.state.selected_branches.indexOf(val);
				if (idx >= 0) {
					this.state.selected_branches.splice(idx, 1);
				} else {
					this.state.selected_branches.push(val);
				}
			}
			this.render_branch_pills();
			this.refresh();
		});

		// Statement table interactions (collapse/expand, live search without focus loss, GL drilldown)
		this.$root.on("click", ".bfs-tree-toggle", (e) => {
			e.stopPropagation();
			const acc = $(e.currentTarget).attr("data-account");
			if (!acc) return;
			if (this.collapsed_groups.has(acc)) {
				this.collapsed_groups.delete(acc);
			} else {
				this.collapsed_groups.add(acc);
			}
			this.render_statement_body();
		});

		this.$root.on("click", '[data-action="expand-all"]', () => {
			this.collapsed_groups.clear();
			this.render_statement_body();
		});

		this.$root.on("click", '[data-action="collapse-all"]', () => {
			this.collapsed_groups.clear();
			(this.data?.rows || []).forEach((r) => {
				if (r.row_type === "group" && r.account) {
					this.collapsed_groups.add(r.account);
				}
			});
			this.render_statement_body();
		});

		this.$root.on("input", '[data-action="search-account"]', (e) => {
			this.state.search_term = ($(e.currentTarget).val() || "").trim().toLowerCase();
			this.render_statement_body();
		});

		this.$root.on("click", ".bfs-drilldown", (e) => {
			const $el = $(e.currentTarget);
			const account = $el.attr("data-account");
			const branch = $el.attr("data-branch") || "";
			const fromDate = $el.attr("data-from") || this.state.from_date;
			const toDate = $el.attr("data-to") || this.state.to_date;
			if (!account) return;

			const routeOpts = {
				company: this.state.company,
				account: [account],
				from_date:
					this.state.statement === "balance_sheet"
						? this.context?.default_from_date || fromDate
						: fromDate,
				to_date: toDate,
			};
			if (branch && branch !== "__CONSOLIDATED__" && branch !== this.context?.unassigned_key) {
				routeOpts.branch = [branch];
			}
			frappe.route_options = routeOpts;
			frappe.set_route("query-report", "General Ledger");
		});
	}

	set_preset_ui(preset) {
		this.state.preset = preset;
		this.$root.find(".bfs-preset-btn").removeClass("active");
		if (preset && preset !== "custom") {
			this.$root.find(`.bfs-preset-btn[data-preset="${preset}"]`).addClass("active");
		}
	}

	apply_date_preset(preset) {
		const refStr = this.context?.default_to_date || frappe.datetime.get_today();
		const parts = String(refStr).split("-").map((x) => parseInt(x, 10));
		const y = parts[0] || new Date().getFullYear();
		const m = (parts[1] || 1) - 1; // 0-indexed month
		const d = parts[2] || 1;
		const pad = (n) => String(n).padStart(2, "0");
		const fmt = (yr, mo, dy) => `${yr}-${pad(mo + 1)}-${pad(dy)}`;

		let fromStr = this.context?.default_from_date || fmt(y, 0, 1);
		let toStr = fmt(y, m, d);

		if (preset === "mtd") {
			fromStr = fmt(y, m, 1);
			toStr = fmt(y, m, d);
		} else if (preset === "last_month") {
			const prevEnd = new Date(y, m, 0); // last day of previous month
			fromStr = fmt(prevEnd.getFullYear(), prevEnd.getMonth(), 1);
			toStr = fmt(prevEnd.getFullYear(), prevEnd.getMonth(), prevEnd.getDate());
		} else if (preset === "qtd") {
			const qStartMonth = Math.floor(m / 3) * 3;
			fromStr = fmt(y, qStartMonth, 1);
			toStr = fmt(y, m, d);
		} else if (preset === "ytd") {
			fromStr = this.context?.default_from_date || fmt(y, 0, 1);
			toStr = fmt(y, m, d);
		} else if (preset === "full_fy") {
			fromStr = this.context?.default_from_date || fmt(y, 0, 1);
			toStr = this.context?.fy_end_date || fmt(y, 11, 31);
		}

		this.state.from_date = fromStr;
		this.state.to_date = toStr;
		this.$root.find('[data-filter="from_date"]').val(fromStr);
		this.$root.find('[data-filter="to_date"]').val(toStr);
		this.set_preset_ui(preset);
	}

	async load_context(companyOverride) {
		const res = await frappe.call({
			method: "jahan_kodak.api.branch_financial_statements.get_filter_context",
			args: companyOverride ? { company: companyOverride } : {},
		});
		this.context = res.message || {};

		const $company = this.$root.find('[data-filter="company"]').empty();
		(this.context.companies || []).forEach((c) => {
			$company.append($("<option>").val(c).text(c));
		});
		this.state.company = this.context.company || "";
		$company.val(this.state.company);

		if (!this.state.from_date) {
			this.state.from_date = this.context.default_from_date;
		}
		if (!this.state.to_date) {
			this.state.to_date = this.context.default_to_date;
		}
		this.$root.find('[data-filter="from_date"]').val(this.state.from_date);
		this.$root.find('[data-filter="to_date"]').val(this.state.to_date);

		if (!this.initialized && this.context.default_view_mode) {
			this.state.view_mode = this.context.default_view_mode;
			this.$root.find('[data-filter="view_mode"]').val(this.state.view_mode);
		}
		if (this.context.is_restricted && (this.context.permitted_branches || []).length === 1) {
			this.state.selected_branches = [this.context.permitted_branches[0]];
		}

		this.$root
			.find('[data-el="eyebrow"]')
			.text(`${(this.state.company || "JAHAN KODAK").toUpperCase()}  •  ${__("CPA FINANCIAL STATEMENTS")}`);

		this.update_periodicity_visibility();
		this.update_date_labels();
		this.render_branch_pills();
	}

	update_periodicity_visibility() {
		const show = this.state.view_mode === "period";
		this.$root.find('[data-el="periodicity-wrap"]').toggle(show);
	}

	update_date_labels() {
		const isBs = this.state.statement === "balance_sheet";
		const isBsComp = isBs && this.state.view_mode === "comparative";
		this.$root
			.find('[data-el="from-date-label"]')
			.text(isBsComp ? __("FY Start") : __("Period"));
		this.$root.find('[data-el="to-date-label"]').toggle(isBs);
	}

	render_branch_pills() {
		const $wrap = this.$root.find('[data-el="branch-pills"]').empty();
		if (!this.context) return;

		$wrap.append(`<span class="bfs-field-label" style="margin-right:4px;">${__("Branch Scope")}</span>`);

		const options = this.context.branch_options || [];
		const lockedSingle = this.context.is_restricted && options.length === 1;

		if (!lockedSingle) {
			const allActive = this.state.selected_branches.length === 0;
			const allLabel = this.context.can_view_all
				? __("All Branches")
				: __("All Permitted");
			$wrap.append(
				`<button type="button" class="bfs-pill ${allActive ? "active" : ""}" data-branch="__ALL__">${frappe.utils.escape_html(allLabel)}</button>`
			);
		}

		options.forEach((opt) => {
			const isActive = lockedSingle || this.state.selected_branches.includes(opt.value);
			const isUnassigned = opt.value === this.context.unassigned_key;
			const classes = [
				"bfs-pill",
				isActive ? "active" : "",
				isUnassigned ? "unassigned-pill" : "",
				lockedSingle ? "locked" : "",
			]
				.filter(Boolean)
				.join(" ");
			$wrap.append(
				`<button type="button" class="${classes}" data-branch="${frappe.utils.escape_html(opt.value)}">${frappe.utils.escape_html(opt.label)}</button>`
			);
		});
	}

	render_loading_skeleton() {
		const kpiSkel = Array(4)
			.fill(
				`<div class="bfs-kpi-card">
					<div class="bfs-skeleton" style="height:12px;width:48%;"></div>
					<div class="bfs-skeleton" style="height:28px;width:74%;"></div>
					<div class="bfs-skeleton" style="height:11px;width:85%;"></div>
				</div>`
			)
			.join("");
		this.$root.find('[data-el="kpi-grid"]').html(kpiSkel);
		if (this.state.show_visuals) {
			this.$root.find('[data-el="charts-grid"]').html(`
				<div class="bfs-chart-card"><div class="bfs-chart-body"><div class="bfs-skeleton" style="height:310px;"></div></div></div>
				<div class="bfs-chart-card"><div class="bfs-chart-body"><div class="bfs-skeleton" style="height:310px;"></div></div></div>
			`);
		}
		this.$root
			.find('[data-el="statement-card"]')
			.html(`<div class="bfs-empty-state">${__("Computing financial statement from General Ledger...")}</div>`);
	}

	async refresh() {
		if (!this.state.company) return;

		this.dispose_charts();
		this.render_loading_skeleton();

		try {
			const res = await frappe.call({
				method: "jahan_kodak.api.branch_financial_statements.get_financial_statement",
				args: {
					statement: this.state.statement,
					company: this.state.company,
					from_date: this.state.from_date,
					to_date: this.state.to_date,
					view_mode: this.state.view_mode,
					periodicity: this.state.periodicity,
					branches: JSON.stringify(this.state.selected_branches),
					show_zero_values: this.state.show_zero_values ? 1 : 0,
				},
			});
			this.data = res.message;
			this.render_all();
		} catch (err) {
			this.$root
				.find('[data-el="statement-card"]')
				.html(
					`<div class="bfs-empty-state">${__("Unable to load financial statement. Please verify your date range or permissions.")}</div>`
				);
			console.error(err);
		}
	}

	render_all() {
		if (!this.data) return;
		this.render_hero_meta();
		this.render_diagnostics();
		this.render_kpis();
		this.$root.find('[data-el="charts-grid"]').toggle(this.state.show_visuals);
		if (this.state.show_visuals) {
			this.render_charts();
		}
		this.render_statement_table();
	}

	render_hero_meta() {
		const m = this.data.meta || {};
		const cleanTitle =
			m.statement === "balance_sheet"
				? __("Branch-Wise Balance Sheet")
				: __("Branch-Wise Profit & Loss");

		this.$root
			.find('[data-el="eyebrow"]')
			.text(`${(m.company || "JAHAN KODAK").toUpperCase()}  •  ${__("CPA FINANCIAL STATEMENTS")}`);
		this.$root.find('[data-el="hero-title"]').text(cleanTitle);

		const periodText =
			m.statement === "balance_sheet" && m.view_mode === "comparative"
				? `${__("As of")} <strong>${frappe.utils.escape_html(m.to_date)}</strong>`
				: `<strong>${frappe.utils.escape_html(m.from_date)}</strong> &rarr; <strong>${frappe.utils.escape_html(m.to_date)}</strong>`;

		const lockBadge = m.is_restricted
			? `<span class="bfs-lock-badge">&#128274; ${__("Branch Restricted")}: ${frappe.utils.escape_html(m.branch_scope_label)}</span>`
			: "";

		this.$root.find('[data-el="hero-sub"]').html(`
			<span>${frappe.utils.escape_html(m.branch_scope_label)}</span>
			<span class="bfs-dot-sep">&bull;</span>
			<span>${periodText}</span>
			<span class="bfs-dot-sep">&bull;</span>
			<span>${__("Currency")}: <strong>${frappe.utils.escape_html(m.currency)}</strong></span>
			${lockBadge}
		`);
	}

	render_diagnostics() {
		const $el = this.$root.find('[data-el="diagnostics"]').empty();
		const d = this.data.diagnostics || {};
		const m = this.data.meta || {};

		if (!d.dimension_active) {
			$el.append(`
				<div class="bfs-alert bfs-alert-warn">
					<span><strong>${__("Branch Accounting Dimension Not Active:")}</strong> ${__(
						"New transactions will not populate GL Entry.branch until the Branch Accounting Dimension setup is run."
					)}</span>
				</div>
			`);
		}

		if (d.has_unassigned_activity && m.can_view_all) {
			const detail =
				m.statement === "profit_and_loss"
					? __("Unassigned Branch has {0} revenue and {1} expenses across {2} ledger group(s).", [
							this.fmt_money(d.unassigned_revenue),
							this.fmt_money(d.unassigned_expense),
							d.unassigned_gl_rows,
						])
					: __("Unassigned Branch holds {0} in assets across {1} ledger group(s).", [
							this.fmt_money(d.unassigned_assets),
							d.unassigned_gl_rows,
						]);
			$el.append(`
				<div class="bfs-alert bfs-alert-warn">
					<span><strong>${__("Unassigned Branch Activity:")}</strong> ${detail}</span>
					<a class="bfs-alert-link" data-action="inspect-unassigned">${__("Open General Ledger")}</a>
				</div>
			`);
			$el.find('[data-action="inspect-unassigned"]').on("click", () => {
				frappe.route_options = {
					company: m.company,
					from_date: m.from_date,
					to_date: m.to_date,
				};
				frappe.set_route("query-report", "General Ledger");
			});
		}

		if (m.statement === "balance_sheet" && d.has_variance && (d.imbalanced_branches || []).length) {
			const items = d.imbalanced_branches
				.map((x) => `${frappe.utils.escape_html(x.label)} (${this.fmt_accounting(x.variance)})`)
				.join(", ");
			$el.append(`
				<div class="bfs-alert bfs-alert-danger">
					<span><strong>${__("Inter-Branch Equation Variance Detected:")}</strong> ${__(
						"Historical un-offset entries exist on: {0}. Run the dry-run backfill or verify Inter-Branch Clearing entries.",
						[items]
					)}</span>
				</div>
			`);
		}
	}

	render_kpis() {
		const $grid = this.$root.find('[data-el="kpi-grid"]').empty();
		const k = this.data.kpis || {};
		const cur = this.data.meta?.currency || "AFN";
		const isPnl = this.data.meta?.statement === "profit_and_loss";

		let cards = [];
		if (isPnl) {
			const np = Number(k.net_profit || 0);
			const topStr = k.top_branch
				? `${__("Leader")}: <strong>${frappe.utils.escape_html(k.top_branch.branch)}</strong>`
				: `${__("Active Branches")}: <strong>${k.active_branch_count || 0}</strong>`;
			cards = [
				{
					label: __("Net Revenue"),
					raw: Number(k.net_revenue || 0),
					show_unit: true,
					badge: `${k.active_branch_count || 0} ${__("Branch(es)")}`,
					badge_cls: "neutral",
					foot_l: `${__("Gross Sales")}: <strong>${this.fmt_compact(k.gross_sales)}</strong>`,
					foot_r: `${__("Returns")}: <strong>${this.fmt_compact(k.sales_returns)}</strong>`,
				},
				{
					label: __("Gross Profit"),
					raw: Number(k.gross_profit || 0),
					show_unit: true,
					val_cls: Number(k.gross_profit || 0) < -0.005 ? "negative" : "",
					badge: `${this.fmt_pct(k.gross_margin_pct)} ${__("Margin")}`,
					badge_cls: Number(k.gross_margin_pct || 0) >= 0 ? "pos" : "neg",
					foot_l: `${__("COGS")}: <strong>${this.fmt_compact(k.cogs)}</strong>`,
					foot_r: `${__("Net Rev")}: <strong>${this.fmt_compact(k.net_revenue)}</strong>`,
				},
				{
					label: __("Operating Expenses"),
					raw: Number(k.operating_expenses || 0),
					show_unit: true,
					badge: `${this.fmt_pct(k.expense_ratio_pct)} ${__("Exp / Rev")}`,
					badge_cls: "neutral",
					foot_l: `${__("Total Exp.")}: <strong>${this.fmt_compact(k.total_expenses)}</strong>`,
					foot_r: `${__("Indirect Ops")}`,
				},
				{
					label: __("Net Profit / (Loss)"),
					raw: np,
					show_unit: true,
					val_cls: np < -0.005 ? "negative" : np > 0.005 ? "positive" : "",
					badge: `${this.fmt_pct(k.net_margin_pct)} ${__("Net Margin")}`,
					badge_cls: np < -0.005 ? "neg" : "pos",
					foot_l: topStr,
					foot_r:
						this.data.meta?.view_mode === "comparative"
							? __("Displayed Scope")
							: __("Period Total"),
				},
			];
		} else {
			const balanced = Boolean(k.is_balanced);
			const eqPlusPl = Number(k.total_equity || 0) + Number(k.provisional_pl || 0);
			cards = [
				{
					label: __("Total Assets"),
					raw: Number(k.total_assets || 0),
					show_unit: true,
					badge: __("Debit Balance"),
					badge_cls: "neutral",
					foot_l: `${__("Cash")}: <strong>${this.fmt_compact(k.cash_and_bank)}</strong>`,
					foot_r: `${__("Stock")}: <strong>${this.fmt_compact(k.inventory_assets)}</strong>`,
				},
				{
					label: __("Total Liabilities"),
					raw: Number(k.total_liabilities || 0),
					show_unit: true,
					badge: `${this.fmt_pct(k.debt_to_asset_pct)} ${__("Debt / Assets")}`,
					badge_cls: "neutral",
					foot_l: `${__("Receivables")}: <strong>${this.fmt_compact(k.receivables)}</strong>`,
					foot_r: `${__("Fixed Assets")}: <strong>${this.fmt_compact(k.fixed_assets)}</strong>`,
				},
				{
					label: __("Equity & Provisional P&L"),
					raw: eqPlusPl,
					show_unit: true,
					val_cls: eqPlusPl < -0.005 ? "negative" : "",
					badge: __("Net Worth"),
					badge_cls: eqPlusPl >= 0 ? "pos" : "neg",
					foot_l: `${__("Equity")}: <strong>${this.fmt_compact(k.total_equity)}</strong>`,
					foot_r: `${__("Prov. P&L")}: <strong>${this.fmt_compact(k.provisional_pl)}</strong>`,
				},
				{
					label: __("Equation Check"),
					text_override: balanced ? __("Balanced") : null,
					raw: Number(k.balance_variance || 0),
					show_unit: !balanced,
					val_cls: balanced ? "positive" : "negative",
					badge: balanced ? __("0.00 Variance") : __("Variance Found"),
					badge_cls: balanced ? "pos" : "neg",
					foot_l: `${__("Clearing")}: <strong>${this.fmt_compact(k.inter_branch_clearing)}</strong>`,
					foot_r: `${__("As of")}: <strong>${frappe.utils.escape_html(this.data.meta?.to_date || "")}</strong>`,
				},
			];
		}

		cards.forEach((c) => {
			const exactTitle = c.text_override
				? `${c.text_override} (${this.fmt_exact(c.raw)} ${cur})`
				: `${this.fmt_exact(c.raw)} ${cur}`;
			const mainHtml = c.text_override
				? frappe.utils.escape_html(c.text_override)
				: `${this.fmt_accounting_short(c.raw)}${c.show_unit ? `<span class="bfs-kpi-unit">${frappe.utils.escape_html(cur)}</span>` : ""}`;

			$grid.append(`
				<article class="bfs-kpi-card">
					<div class="bfs-kpi-top">
						<span class="bfs-kpi-label">${c.label}</span>
						<span class="bfs-kpi-badge ${c.badge_cls}">${c.badge}</span>
					</div>
					<div class="bfs-kpi-value ${c.val_cls || ""}" title="${frappe.utils.escape_html(exactTitle)}">
						${mainHtml}
					</div>
					<div class="bfs-kpi-foot">
						<span>${c.foot_l}</span>
						<span>${c.foot_r}</span>
					</div>
				</article>
			`);
		});
	}

	render_charts() {
		this.dispose_charts();
		const $grid = this.$root.find('[data-el="charts-grid"]').empty();
		const ch = this.data.charts || {};
		const m = this.data.meta || {};
		const k = this.data.kpis || {};
		const isPnl = m.statement === "profit_and_loss";

		if (isPnl) {
			const leftTitle =
				m.view_mode === "comparative"
					? __("Branch Financial Performance")
					: __("Revenue, Expenses & Net Profit Trajectory");
			const leftSub = __("Net Revenue vs. Total Expenses vs. Net Profit ({0})", [m.currency]);

			$grid.append(`
				<div class="bfs-chart-card">
					<div class="bfs-chart-head">
						<h4 class="bfs-chart-title">${leftTitle}</h4>
						<span class="bfs-chart-sub">${leftSub}</span>
					</div>
					<div class="bfs-chart-body">
						<div class="bfs-echart-primary" data-chart="primary"></div>
					</div>
				</div>
				<div class="bfs-chart-card">
					<div class="bfs-chart-head">
						<h4 class="bfs-chart-title">${__("Expense Mix & Margin Ranking")}</h4>
						<span class="bfs-chart-sub">${__("Top Cost Accounts ({0})", [m.currency])}</span>
					</div>
					<div class="bfs-chart-body">
						<div class="bfs-echart-donut" data-chart="secondary"></div>
						<div class="bfs-micro-section" data-el="micro-bars"></div>
					</div>
				</div>
			`);

			this.mount_primary_echart($grid.find('[data-chart="primary"]')[0], ch.performance, {
				statement: "profit_and_loss",
				view_mode: m.view_mode,
				currency: m.currency,
			});

			this.mount_donut_echart($grid.find('[data-chart="secondary"]')[0], ch.expense_mix, {
				centerLabel: __("Total Exp."),
				centerTotal: Number(k.total_expenses || 0),
				currency: m.currency,
				palette: ["#0f2942", "#0f766e", "#b45309", "#475569", "#0369a1", "#cbd5e1"],
			});

			this.render_margin_micro_bars($grid.find('[data-el="micro-bars"]'), ch.margin_ranking || []);
		} else {
			const leftTitle =
				m.view_mode === "comparative"
					? __("Financial Position by Branch")
					: __("Balance Sheet Progression");

			$grid.append(`
				<div class="bfs-chart-card">
					<div class="bfs-chart-head">
						<h4 class="bfs-chart-title">${leftTitle}</h4>
						<span class="bfs-chart-sub">${__("Assets vs. Liabilities vs. Equity & Profit ({0})", [m.currency])}</span>
					</div>
					<div class="bfs-chart-body">
						<div class="bfs-echart-primary" data-chart="primary"></div>
					</div>
				</div>
				<div class="bfs-chart-card">
					<div class="bfs-chart-head">
						<h4 class="bfs-chart-title">${__("Asset Composition & Liquidity")}</h4>
						<span class="bfs-chart-sub">${__("As of {0} ({1})", [m.to_date, m.currency])}</span>
					</div>
					<div class="bfs-chart-body">
						<div class="bfs-echart-donut" data-chart="secondary"></div>
						<div class="bfs-micro-section" data-el="micro-bars"></div>
					</div>
				</div>
			`);

			this.mount_primary_echart($grid.find('[data-chart="primary"]')[0], ch.position, {
				statement: "balance_sheet",
				view_mode: m.view_mode,
				currency: m.currency,
			});

			this.mount_donut_echart($grid.find('[data-chart="secondary"]')[0], ch.asset_mix, {
				centerLabel: __("Total Assets"),
				centerTotal: Number(k.total_assets || 0),
				currency: m.currency,
				palette: ["#0f766e", "#0f2942", "#0369a1", "#b45309", "#64748b", "#cbd5e1"],
			});

			this.render_liquidity_micro_bars($grid.find('[data-el="micro-bars"]'), ch.branch_liquidity || []);
		}
	}

	mount_primary_echart(el, chartData, opts) {
		if (!el || !this.echarts_ready || !chartData || !(chartData.labels || []).length) {
			$(el).html(`<div class="bfs-chart-empty">${__("No ledger activity in this period to chart.")}</div>`);
			return;
		}
		const datasets = chartData.datasets || [];
		const hasAnyNonZero = datasets.some((ds) =>
			(ds.values || []).some((v) => Math.abs(Number(v || 0)) >= 0.005)
		);
		if (!hasAnyNonZero) {
			$(el).html(`<div class="bfs-chart-empty">${__("No non-zero values for the selected filters.")}</div>`);
			return;
		}

		const isPeriodTrend = opts.view_mode === "period" && chartData.labels.length > 2;
		const cur = opts.currency || "AFN";
		const isPnl = opts.statement === "profit_and_loss";

		const revVals = (datasets[0]?.values || []).map((v) => Number(v || 0));
		const secVals = (datasets[1]?.values || []).map((v) => Number(v || 0));
		const trdVals = (datasets[2]?.values || []).map((v) => Number(v || 0));

		let series = [];
		if (isPnl) {
			series = [
				{
					name: datasets[0]?.name || __("Net Revenue"),
					type: "bar",
					barMaxWidth: 26,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: revVals,
				},
				{
					name: datasets[1]?.name || __("Total Expenses"),
					type: "bar",
					barMaxWidth: 26,
					itemStyle: { color: "#cbd5e1", borderRadius: [4, 4, 0, 0] },
					data: secVals,
				},
				isPeriodTrend
					? {
							name: datasets[2]?.name || __("Net Profit"),
							type: "line",
							smooth: 0.28,
							symbol: "circle",
							symbolSize: 6,
							lineStyle: { width: 2.5, color: "#047857" },
							itemStyle: { color: "#047857", borderColor: "#ffffff", borderWidth: 1.5 },
							data: trdVals,
						}
					: {
							name: datasets[2]?.name || __("Net Profit"),
							type: "bar",
							barMaxWidth: 26,
							data: trdVals.map((v) => ({
								value: v,
								itemStyle: {
									color: v < -0.005 ? "#b91c1c" : "#047857",
									borderRadius: v < 0 ? [0, 0, 4, 4] : [4, 4, 0, 0],
								},
							})),
						},
			];
		} else if (isPeriodTrend) {
			series = [
				{
					name: datasets[0]?.name || __("Total Assets"),
					type: "line",
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 6,
					lineStyle: { width: 2.5, color: "#0f2942" },
					itemStyle: { color: "#0f2942", borderColor: "#ffffff", borderWidth: 1.5 },
					areaStyle: { color: "rgba(15, 41, 66, 0.06)" },
					data: revVals,
				},
				{
					name: datasets[1]?.name || __("Total Liabilities"),
					type: "line",
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 5,
					lineStyle: { width: 2, color: "#b45309" },
					itemStyle: { color: "#b45309", borderColor: "#ffffff", borderWidth: 1.5 },
					data: secVals,
				},
				{
					name: datasets[2]?.name || __("Equity & Profit"),
					type: "line",
					smooth: 0.25,
					symbol: "circle",
					symbolSize: 5,
					lineStyle: { width: 2.2, color: "#0f766e" },
					itemStyle: { color: "#0f766e", borderColor: "#ffffff", borderWidth: 1.5 },
					data: trdVals,
				},
			];
		} else {
			series = [
				{
					name: datasets[0]?.name || __("Total Assets"),
					type: "bar",
					barMaxWidth: 26,
					itemStyle: { color: "#0f2942", borderRadius: [4, 4, 0, 0] },
					data: revVals,
				},
				{
					name: datasets[1]?.name || __("Total Liabilities"),
					type: "bar",
					barMaxWidth: 26,
					itemStyle: { color: "#b45309", borderRadius: [4, 4, 0, 0] },
					data: secVals,
				},
				{
					name: datasets[2]?.name || __("Equity & Profit"),
					type: "bar",
					barMaxWidth: 26,
					data: trdVals.map((v) => ({
						value: v,
						itemStyle: {
							color: v < -0.005 ? "#b91c1c" : "#0f766e",
							borderRadius: v < 0 ? [0, 0, 4, 4] : [4, 4, 0, 0],
						},
					})),
				},
			];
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
					const idx = params[0].dataIndex;
					let html = `<div style="font-weight:700;margin-bottom:6px;color:#cbd5e1;">${frappe.utils.escape_html(params[0].axisValue)}</div>`;
					params.forEach((p) => {
						const rawVal = typeof p.value === "object" && p.value !== null ? p.value.value : p.value;
						html += `<div style="display:flex;justify-content:space-between;gap:18px;margin:2px 0;">
							<span>${p.marker} ${frappe.utils.escape_html(p.seriesName)}</span>
							<span style="font-weight:600;font-variant-numeric:tabular-nums;">${this.fmt_exact(rawVal)} ${frappe.utils.escape_html(cur)}</span>
						</div>`;
					});
					if (isPnl && Math.abs(revVals[idx] || 0) >= 0.005) {
						const margin = ((trdVals[idx] || 0) / revVals[idx]) * 100;
						html += `<div style="border-top:1px solid #334155;margin-top:6px;padding-top:5px;display:flex;justify-content:space-between;gap:18px;font-size:11px;color:#94a3b8;">
							<span>${__("Net Margin")}</span>
							<span style="font-weight:700;color:${margin < 0 ? "#fca5a5" : "#6ee7b7"};font-variant-numeric:tabular-nums;">${margin.toFixed(1)}%</span>
						</div>`;
					}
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
			grid: { left: 8, right: 10, top: 38, bottom: 10, containLabel: true },
			xAxis: {
				type: "category",
				data: chartData.labels,
				axisLine: { lineStyle: { color: "#e2e8f0" } },
				axisTick: { show: false },
				axisLabel: {
					color: "#475569",
					fontSize: 11,
					interval: 0,
					rotate: chartData.labels.length > 6 ? 24 : 0,
					formatter: (v) => (String(v).length > 16 ? `${String(v).slice(0, 14)}…` : v),
				},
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
			series,
		});
	}

	mount_donut_echart(el, mixData, opts) {
		if (!el || !this.echarts_ready || !mixData || !(mixData.labels || []).length) {
			$(el).html(`<div class="bfs-chart-empty">${__("No positive composition breakdown available.")}</div>`);
			return;
		}
		const pairs = (mixData.labels || [])
			.map((lbl, i) => ({ name: lbl, value: Number((mixData.values || [])[i] || 0) }))
			.filter((d) => d.value >= 0.005);

		if (!pairs.length) {
			$(el).html(`<div class="bfs-chart-empty">${__("No positive composition breakdown available.")}</div>`);
			return;
		}

		const cur = opts.currency || "AFN";
		const sumVal = pairs.reduce((acc, item) => acc + item.value, 0);
		const centerNum = opts.centerTotal && Math.abs(opts.centerTotal) >= 0.005 ? opts.centerTotal : sumVal;
		const palette = opts.palette || ["#0f2942", "#0f766e", "#b45309", "#475569", "#0369a1", "#cbd5e1"];

		const chart = echarts.init(el);
		this.echarts_instances.push(chart);

		chart.setOption({
			animationDuration: 420,
			color: palette,
			tooltip: {
				trigger: "item",
				backgroundColor: "#0f172a",
				borderColor: "#1e293b",
				borderWidth: 1,
				textStyle: { color: "#f8fafc", fontSize: 12, fontFamily: "Inter, sans-serif" },
				formatter: (p) => `
					<div style="font-weight:700;margin-bottom:4px;color:#cbd5e1;">${frappe.utils.escape_html(p.name)}</div>
					<div style="font-variant-numeric:tabular-nums;">
						<strong>${this.fmt_exact(p.value)} ${frappe.utils.escape_html(cur)}</strong>
						<span style="color:#94a3b8;margin-left:6px;">(${Number(p.percent || 0).toFixed(1)}%)</span>
					</div>
				`,
			},
			legend: {
				orient: "vertical",
				right: 4,
				top: "middle",
				icon: "circle",
				itemWidth: 8,
				itemHeight: 8,
				itemGap: 8,
				textStyle: { color: "#334155", fontSize: 11.5 },
				formatter: (name) => (name.length > 22 ? `${name.slice(0, 20)}…` : name),
			},
			title: {
				text: this.fmt_compact(centerNum),
				subtext: opts.centerLabel || "",
				left: "27%",
				top: "40%",
				textAlign: "center",
				itemGap: 2,
				textStyle: {
					fontSize: 16,
					fontWeight: 700,
					color: "#0f172a",
					fontFamily: "Inter, sans-serif",
				},
				subtextStyle: {
					fontSize: 10.5,
					fontWeight: 600,
					color: "#64748b",
					fontFamily: "Inter, sans-serif",
				},
			},
			series: [
				{
					type: "pie",
					radius: ["56%", "78%"],
					center: ["28%", "50%"],
					avoidLabelOverlap: false,
					itemStyle: {
						borderColor: "#ffffff",
						borderWidth: 2,
						borderRadius: 3,
					},
					label: { show: false },
					emphasis: {
						scale: true,
						scaleSize: 4,
					},
					data: pairs,
				},
			],
		});
	}

	render_margin_micro_bars($wrap, items) {
		$wrap.empty();
		if (!items.length) return;
		$wrap.append(`<div class="bfs-micro-heading">${__("Net Profit Margin by Scope")}</div>`);
		items.slice(0, 6).forEach((item) => {
			const pct = Number(item.net_margin_pct || 0);
			const width = Math.min(Math.max(Math.abs(pct), 2), 100);
			const color = pct < 0 ? "#b91c1c" : "#047857";
			$wrap.append(`
				<div class="bfs-micro-row">
					<span class="bfs-micro-label" title="${frappe.utils.escape_html(item.label)}">${frappe.utils.escape_html(item.label)}</span>
					<div class="bfs-micro-track">
						<div class="bfs-micro-fill" style="width:${width}%; background:${color};"></div>
					</div>
					<span class="bfs-micro-val ${pct < 0 ? "bfs-val-neg" : ""}">
						${this.fmt_pct(pct)}<span class="bfs-micro-sub">${this.fmt_compact(item.net_profit)}</span>
					</span>
				</div>
			`);
		});
	}

	render_liquidity_micro_bars($wrap, items) {
		$wrap.empty();
		if (!items.length) return;
		const maxAsset = Math.max(...items.map((x) => Math.abs(Number(x.total_assets || 0))), 1);
		$wrap.append(`<div class="bfs-micro-heading">${__("Cash & Stock Liquidity by Scope")}</div>`);
		items.slice(0, 6).forEach((item) => {
			const liquid = Math.max(Number(item.cash || 0) + Number(item.stock || 0), 0);
			const totalA = Math.abs(Number(item.total_assets || 0));
			const pctOfAssets = totalA >= 0.005 ? (liquid / totalA) * 100 : 0;
			const width = Math.min(Math.max((liquid / maxAsset) * 100, 2), 100);
			$wrap.append(`
				<div class="bfs-micro-row">
					<span class="bfs-micro-label" title="${frappe.utils.escape_html(item.label)}">${frappe.utils.escape_html(item.label)}</span>
					<div class="bfs-micro-track">
						<div class="bfs-micro-fill" style="width:${width}%; background:#0f2942;"></div>
					</div>
					<span class="bfs-micro-val">
						${this.fmt_compact(liquid)}<span class="bfs-micro-sub">${pctOfAssets.toFixed(0)}%</span>
					</span>
				</div>
			`);
		});
	}

	render_statement_table() {
		const $card = this.$root.find('[data-el="statement-card"]').empty();
		const m = this.data.meta || {};
		const periodSubtitle =
			m.statement === "profit_and_loss"
				? __("For the period {0} to {1} — Amounts in {2}", [m.from_date, m.to_date, m.currency])
				: __("Statement of Financial Position as of {0} — Amounts in {1}", [m.to_date, m.currency]);

		$card.html(`
			<div class="bfs-statement-toolbar">
				<div class="bfs-stmt-letterhead">
					<h3>${frappe.utils.escape_html(m.statement_title || "")}</h3>
					<p>${frappe.utils.escape_html(periodSubtitle)}</p>
				</div>
				<div class="bfs-stmt-tools">
					<input
						type="text"
						class="bfs-search-input"
						data-action="search-account"
						placeholder="${__("Filter accounts...")}"
						value="${frappe.utils.escape_html(this.state.search_term)}"
					/>
					<button type="button" class="bfs-tool-btn" data-action="expand-all">${__("Expand All")}</button>
					<button type="button" class="bfs-tool-btn" data-action="collapse-all">${__("Collapse All")}</button>
				</div>
			</div>
			<div data-el="statement-table-wrap"></div>
			<div class="bfs-statement-footer">
				<span>${__("Click any leaf account balance to drill down into the General Ledger.")}</span>
				<span>${__("Generated by {0} on {1}", [frappe.utils.escape_html(m.generated_by_name || m.generated_by), frappe.utils.escape_html(m.generated_at)])}</span>
			</div>
		`);

		this.render_statement_body();
	}

	render_statement_body() {
		const $wrap = this.$root.find('[data-el="statement-table-wrap"]');
		if (!$wrap.length || !this.data) return;

		const m = this.data.meta || {};
		const k = this.data.kpis || {};
		const columns = this.data.columns || [];
		const rows = this.data.rows || [];

		if (!columns.length || !rows.length) {
			$wrap.html(`<div class="bfs-empty-state">${__("No financial entries found for the selected filters.")}</div>`);
			return;
		}

		// Vertical analysis base: Net Revenue (P&L) or Total Assets (Balance Sheet)
		const isPnl = m.statement === "profit_and_loss";
		const pctColLabel = isPnl ? __("% of Rev.") : __("% of Assets");
		const aggCol = columns.find((c) => c.is_total) || columns[columns.length - 1];
		const aggColKey = aggCol ? aggCol.key : null;
		const pctBase = isPnl ? Number(k.net_revenue || 0) : Number(k.total_assets || 0);

		const parentMap = {};
		rows.forEach((r) => {
			if (r.account) parentMap[r.account] = r.parent_account || null;
		});

		const isHiddenByCollapse = (row) => {
			if (this.state.search_term) return false;
			let p = row.parent_account;
			while (p) {
				if (this.collapsed_groups.has(p)) return true;
				p = parentMap[p];
			}
			return false;
		};

		const matchesSearch = (row) => {
			if (!this.state.search_term) return true;
			if (["section", "subtotal", "metric", "grand_total", "check"].includes(row.row_type)) {
				return true;
			}
			const haystack = `${row.display_name || ""} ${row.account || ""}`.toLowerCase();
			return haystack.includes(this.state.search_term);
		};

		const headerColsHtml =
			columns
				.map(
					(c) =>
						`<th class="${c.is_total ? "col-total" : ""}">${frappe.utils.escape_html(c.label)}</th>`
				)
				.join("") + `<th class="col-pct">${pctColLabel}</th>`;

		const totalColSpan = 2 + columns.length;

		const bodyRowsHtml = rows
			.filter((r) => !isHiddenByCollapse(r) && matchesSearch(r))
			.map((row) => {
				const rtype = row.row_type || "account";
				if (rtype === "section") {
					return `<tr class="bfs-row-section"><td colspan="${totalColSpan}">${frappe.utils.escape_html(row.display_name)}</td></tr>`;
				}

				const indentLevel = Number(row.indent || 0);
				const indentPx = 14 + indentLevel * 18;
				let rowClass = "bfs-row-account";
				if (rtype === "group") rowClass = "bfs-row-group";
				else if (rtype === "subtotal") rowClass = "bfs-row-subtotal";
				else if (rtype === "metric") rowClass = "bfs-row-metric";
				else if (rtype === "grand_total") rowClass = "bfs-row-grand";
				else if (rtype === "check") {
					const anyVar = columns.some((c) => Math.abs(Number(row.values?.[c.key] || 0)) >= 0.005);
					rowClass = anyVar ? "bfs-row-check-warn" : "bfs-row-check-ok";
				}

				let prefixHtml = "";
				if (rtype === "group" && row.account) {
					const collapsed = this.collapsed_groups.has(row.account);
					prefixHtml = `<button type="button" class="bfs-tree-toggle" data-account="${frappe.utils.escape_html(row.account)}" title="${collapsed ? __("Expand") : __("Collapse")}">${collapsed ? "&#9656;" : "&#9662;"}</button>`;
				} else if (rtype === "account" && indentLevel > 0) {
					prefixHtml = `<span class="bfs-indent-guide" aria-hidden="true"></span>`;
				}

				const cellsHtml = columns
					.map((c) => {
						const val = Number(row.values?.[c.key] || 0);
						const formatted = this.fmt_accounting(val);
						const valClasses = [
							c.is_total ? "col-total" : "",
							val < -0.005 ? "bfs-val-neg" : Math.abs(val) < 0.005 ? "bfs-val-zero" : "",
						]
							.filter(Boolean)
							.join(" ");

						let marginHtml = "";
						if (row.margins && row.margins[c.key] !== undefined && Math.abs(val) >= 0.005) {
							marginHtml = `<span class="bfs-margin-sub">${this.fmt_pct(row.margins[c.key])}</span>`;
						}

						if (rtype === "account" && row.account && Math.abs(val) >= 0.005) {
							const branchAttr =
								c.branch ||
								(this.state.selected_branches.length === 1
									? this.state.selected_branches[0]
									: "");
							const fromAttr = c.from_date || m.from_date || "";
							const toAttr = c.to_date || m.to_date || "";
							return `
								<td class="${valClasses}">
									<span
										class="bfs-drilldown"
										data-account="${frappe.utils.escape_html(row.account)}"
										data-branch="${frappe.utils.escape_html(branchAttr)}"
										data-from="${frappe.utils.escape_html(fromAttr)}"
										data-to="${frappe.utils.escape_html(toAttr)}"
										title="${__("View General Ledger entries")}"
									>${formatted}</span>
								</td>
							`;
						}

						return `<td class="${valClasses}">${formatted}${marginHtml}</td>`;
					})
					.join("");

				// Vertical analysis percentage cell
				let pctText = "—";
				if (rtype !== "check" && aggColKey && Math.abs(pctBase) >= 0.005) {
					const aggVal = Number(row.values?.[aggColKey] || 0);
					if (Math.abs(aggVal) >= 0.005) {
						pctText = `${((aggVal / pctBase) * 100).toFixed(1)}%`;
					}
				}

				return `
					<tr class="${rowClass}">
						<td style="padding-left:${indentPx}px;">
							<span class="bfs-acc-cell-inner">${prefixHtml}<span>${frappe.utils.escape_html(row.display_name)}</span></span>
						</td>
						${cellsHtml}
						<td class="col-pct">${pctText}</td>
					</tr>
				`;
			})
			.join("");

		$wrap.html(`
			<div class="bfs-table-scroll">
				<table class="bfs-table">
					<thead>
						<tr>
							<th>${__("Account / Line Item")}</th>
							${headerColsHtml}
						</tr>
					</thead>
					<tbody>${bodyRowsHtml}</tbody>
				</table>
			</div>
		`);
	}

	export_excel(asPackage) {
		const params = new URLSearchParams({
			statement: this.state.statement,
			company: this.state.company || "",
			from_date: this.state.from_date || "",
			to_date: this.state.to_date || "",
			view_mode: this.state.view_mode || "comparative",
			periodicity: this.state.periodicity || "Monthly",
			branches: JSON.stringify(this.state.selected_branches || []),
			show_zero_values: this.state.show_zero_values ? "1" : "0",
			package: asPackage ? "1" : "0",
		});
		const url = `/api/method/jahan_kodak.api.branch_financial_statements.export_financial_statement_excel?${params.toString()}`;
		window.open(url, "_blank");
	}

	fmt_accounting(value) {
		const n = Number(value || 0);
		if (Math.abs(n) < 0.005) return "—";
		const absStr = Math.abs(n).toLocaleString("en-US", {
			minimumFractionDigits: 2,
			maximumFractionDigits: 2,
		});
		return n < 0 ? `(${absStr})` : absStr;
	}

	fmt_exact(value) {
		const n = Number(value || 0);
		const absStr = Math.abs(n).toLocaleString("en-US", {
			minimumFractionDigits: 2,
			maximumFractionDigits: 2,
		});
		return n < -0.005 ? `(${absStr})` : absStr;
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

	fmt_money(value, currency) {
		const cur = currency || this.data?.meta?.currency || "AFN";
		return `${this.fmt_exact(value)} ${cur}`;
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

	fmt_pct(value) {
		const n = Number(value || 0);
		return `${n.toFixed(1)}%`;
	}
}
