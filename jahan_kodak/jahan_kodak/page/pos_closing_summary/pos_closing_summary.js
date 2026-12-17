frappe.pages["pos-closing-summary"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("POS Closing Summary"),
		single_column: true,
	});

	wrapper.pos_closing_summary = new JahanKodakPOSClosingSummary(page);
};

frappe.pages["pos-closing-summary"].refresh = function (wrapper) {
	if (wrapper.pos_closing_summary && wrapper.pos_closing_summary.initialized) {
		wrapper.pos_closing_summary.load_data();
	}
};

class JahanKodakPOSClosingSummary {
	constructor(page) {
		this.page = page;
		this.initialized = false;
		this.loading = false;
		this.exporting = false;
		this._request_seq = 0;

		this.context = null;
		this.last_data = null;

		this.state = {
			from_date: frappe.datetime.get_today(),
			to_date: frappe.datetime.get_today(),
			branch_id: "",
			shift_status: "All",
		};

		this.setup_actions();
		this.render_shell();
		this.load_filter_context();
	}

	setup_actions() {
		this.$export_btn = this.page.set_primary_action(__("Export Excel"), () => {
			this.export_excel();
		});
		this.page.set_secondary_action(__("Refresh"), () => {
			if (this.initialized) {
				this.load_data();
			} else {
				this.load_filter_context();
			}
		});
	}

	render_shell() {
		this.$root = $(`
			<div class="jk-pcs-root">
				<div class="jk-pcs-toolbar" role="region" aria-label="${__("Report Filters")}">
					<div class="jk-pcs-filters">
						<div class="jk-pcs-filter-item jk-pcs-from-date"></div>
						<div class="jk-pcs-filter-item jk-pcs-to-date"></div>
						<div class="jk-pcs-filter-item jk-pcs-branch"></div>
						<div class="jk-pcs-filter-item jk-pcs-status"></div>
					</div>
					<div class="jk-pcs-quick-dates" role="group" aria-label="${__("Quick Date Navigation")}">
						<div class="btn-group">
							<button type="button" class="btn btn-default btn-xs" data-action="prev-day" title="${__("Previous Day")}" aria-label="${__("Previous Day")}">&lsaquo;</button>
							<button type="button" class="btn btn-default btn-xs" data-action="yesterday">${__("Yesterday")}</button>
							<button type="button" class="btn btn-default btn-xs" data-action="today">${__("Today")}</button>
							<button type="button" class="btn btn-default btn-xs" data-action="next-day" title="${__("Next Day")}" aria-label="${__("Next Day")}">&rsaquo;</button>
						</div>
					</div>
				</div>
				<div class="jk-pcs-content"></div>
			</div>
		`);

		this.page.main.empty().append(this.$root);
		this.$content = this.$root.find(".jk-pcs-content");
		this.$toolbar = this.$root.find(".jk-pcs-toolbar");

		this.$root.on("click", ".jk-pcs-quick-dates button", (e) => {
			const action = $(e.currentTarget).attr("data-action");
			this.handle_quick_date(action);
		});

		this.$content.on("click", ".jk-pcs-retry-btn", () => {
			if (this.initialized) {
				this.load_data();
			} else {
				this.load_filter_context();
			}
		});

		this.$content.on("click", ".jk-pcs-prev-day-btn", () => {
			this.handle_quick_date("prev-day");
		});
	}

	load_filter_context() {
		this.render_loading(__("Loading POS Closing Summary..."));
		this.set_export_enabled(false);

		frappe.call({
			method: "jahan_kodak.api.pos_closing_summary.get_filter_context",
			callback: (r) => {
				const ctx = r && r.message;
				if (!ctx) {
					this.render_error(__("Unable to initialize report filters."));
					return;
				}
				this.context = ctx;
				this.state.from_date = ctx.today || frappe.datetime.get_today();
				this.state.to_date = this.state.from_date;
				this.state.branch_id = ctx.locked_branch || ctx.default_branch || "";
				this.state.shift_status = "All";

				this.build_filter_controls();
				this.initialized = true;
				this.load_data();
			},
			error: (err) => {
				if (err && err.status === 403) {
					this.$toolbar.hide();
					this.render_permission_denied();
				} else {
					this.render_error(__("Failed to load POS Closing Summary permissions and filters."));
				}
			},
		});
	}

	build_filter_controls() {
		const me = this;
		this.$root.find(".jk-pcs-from-date, .jk-pcs-to-date, .jk-pcs-branch, .jk-pcs-status").empty();

		this.from_date_ctrl = frappe.ui.form.make_control({
			df: {
				label: __("From Date"),
				fieldtype: "Date",
				fieldname: "from_date",
				default: this.state.from_date,
				onchange: function () {
					const val = me.from_date_ctrl.get_value();
					if (!val || val === me.state.from_date) return;
					me.state.from_date = val;
					if (me.state.to_date && me.state.to_date < val) {
						me.state.to_date = val;
						me.to_date_ctrl.set_input(val);
					}
					me.load_data();
				},
			},
			parent: this.$root.find(".jk-pcs-from-date"),
			render_input: true,
		});
		this.from_date_ctrl.set_input(this.state.from_date);

		this.to_date_ctrl = frappe.ui.form.make_control({
			df: {
				label: __("To Date"),
				fieldtype: "Date",
				fieldname: "to_date",
				default: this.state.to_date,
				onchange: function () {
					const val = me.to_date_ctrl.get_value();
					if (!val || val === me.state.to_date) return;
					me.state.to_date = val;
					if (me.state.from_date && me.state.from_date > val) {
						me.state.from_date = val;
						me.from_date_ctrl.set_input(val);
					}
					me.load_data();
				},
			},
			parent: this.$root.find(".jk-pcs-to-date"),
			render_input: true,
		});
		this.to_date_ctrl.set_input(this.state.to_date);

		const $branch_wrap = this.$root.find(".jk-pcs-branch");
		if (this.context.can_select_branch) {
			const branch_options = [{ label: __("All Branches"), value: "" }].concat(
				(this.context.available_branches || []).map((b) => ({
					label: frappe.utils.escape_html(b),
					value: b,
				}))
			);
			this.branch_ctrl = frappe.ui.form.make_control({
				df: {
					label: __("Branch"),
					fieldtype: "Select",
					fieldname: "branch_id",
					options: branch_options,
					onchange: function () {
						const val = me.branch_ctrl.get_value() || "";
						if (val === me.state.branch_id) return;
						me.state.branch_id = val;
						me.load_data();
					},
				},
				parent: $branch_wrap,
				render_input: true,
			});
			this.branch_ctrl.set_input(this.state.branch_id);
		} else {
			this.branch_ctrl = null;
			const locked = frappe.utils.escape_html(this.context.locked_branch || "");
			$branch_wrap.html(`
				<div class="jk-pcs-locked-branch-wrap">
					<span class="jk-pcs-locked-branch-label">${__("Branch")}</span>
					<div class="jk-pcs-locked-branch-value" title="${__("Restricted to your assigned branch")}">
						<span>${locked}</span>
						<span class="jk-pcs-locked-tag">${__("Assigned")}</span>
					</div>
				</div>
			`);
		}

		this.status_ctrl = frappe.ui.form.make_control({
			df: {
				label: __("Shift Status"),
				fieldtype: "Select",
				fieldname: "shift_status",
				options: [
					{ label: __("All Shifts"), value: "All" },
					{ label: __("Closed Only"), value: "Closed" },
					{ label: __("Open Only"), value: "Open" },
				],
				onchange: function () {
					const val = me.status_ctrl.get_value() || "All";
					if (val === me.state.shift_status) return;
					me.state.shift_status = val;
					me.load_data();
				},
			},
			parent: this.$root.find(".jk-pcs-status"),
			render_input: true,
		});
		this.status_ctrl.set_input(this.state.shift_status);
	}

	handle_quick_date(action) {
		if (!this.initialized) return;
		const today_str = (this.context && this.context.today) || frappe.datetime.get_today();
		let target_from = this.state.from_date || today_str;
		let target_to = this.state.to_date || target_from;

		if (action === "today") {
			target_from = today_str;
			target_to = today_str;
		} else if (action === "yesterday") {
			const y = frappe.datetime.add_days(today_str, -1);
			target_from = y;
			target_to = y;
		} else if (action === "prev-day") {
			const prev = frappe.datetime.add_days(target_from, -1);
			target_from = prev;
			target_to = prev;
		} else if (action === "next-day") {
			const next = frappe.datetime.add_days(target_to, 1);
			if (next > today_str) {
				frappe.show_alert({ message: __("Already viewing today's report."), indicator: "blue" });
				return;
			}
			target_from = next;
			target_to = next;
		}

		this.state.from_date = target_from;
		this.state.to_date = target_to;
		this.from_date_ctrl.set_input(target_from);
		this.to_date_ctrl.set_input(target_to);
		this.load_data();
	}

	get_query_params() {
		return {
			from_date: this.state.from_date,
			to_date: this.state.to_date,
			branch_id: this.context && this.context.locked_branch ? this.context.locked_branch : this.state.branch_id,
			shift_status: this.state.shift_status || "All",
		};
	}

	set_export_enabled(enabled) {
		if (this.$export_btn) {
			this.$export_btn.prop("disabled", !enabled);
		}
	}

	load_data() {
		const req_seq = ++this._request_seq;
		this.loading = true;
		this.set_export_enabled(false);
		this.render_loading(__("Fetching POS closings and shift totals..."));

		frappe.call({
			method: "jahan_kodak.api.pos_closing_summary.get_closing_summary",
			args: this.get_query_params(),
			callback: (r) => {
				if (req_seq !== this._request_seq) return;
				this.loading = false;
				const data = r && r.message;
				if (!data || !data.meta) {
					this.render_error(__("Unexpected response while loading POS Closing Summary."));
					return;
				}
				this.last_data = data;
				this.set_export_enabled(true);
				this.render_report(data);
			},
			error: (err) => {
				if (req_seq !== this._request_seq) return;
				this.loading = false;
				this.set_export_enabled(false);
				if (err && err.status === 403) {
					this.render_permission_denied();
				} else {
					this.render_error(__("Could not load POS Closing Summary. Please check your filters and try again."));
				}
			},
		});
	}

	export_excel() {
		if (!this.initialized || this.loading || this.exporting) return;

		this.exporting = true;
		this.set_export_enabled(false);
		frappe.show_alert({ message: __("Generating Excel report..."), indicator: "blue" });

		open_url_post(
			"/api/method/jahan_kodak.api.pos_closing_summary.export_closing_summary_excel",
			this.get_query_params()
		);

		setTimeout(() => {
			this.exporting = false;
			if (!this.loading && this.last_data) {
				this.set_export_enabled(true);
			}
		}, 1200);
	}

	render_loading(message) {
		this.$content.html(`
			<div class="jk-pcs-sheet">
				<div class="jk-pcs-state">
					<div class="jk-pcs-state-title">${frappe.utils.escape_html(message)}</div>
				</div>
			</div>
		`);
	}

	render_error(message) {
		this.$content.html(`
			<div class="jk-pcs-sheet">
				<div class="jk-pcs-state is-error">
					<div class="jk-pcs-state-title">${__("Unable to Load Report")}</div>
					<div class="jk-pcs-state-desc">${frappe.utils.escape_html(message)}</div>
					<button type="button" class="btn btn-default btn-sm jk-pcs-retry-btn">${__("Retry")}</button>
				</div>
			</div>
		`);
	}

	render_permission_denied() {
		this.$content.html(`
			<div class="jk-pcs-sheet">
				<div class="jk-pcs-state is-error">
					<div class="jk-pcs-state-title">${__("Access Restricted")}</div>
					<div class="jk-pcs-state-desc">${__("You do not have permission to view or export this report. Contact your System Manager to grant page access.")}</div>
				</div>
			</div>
		`);
	}

	update_quick_date_active_state() {
		const today_str = (this.context && this.context.today) || frappe.datetime.get_today();
		const yesterday_str = frappe.datetime.add_days(today_str, -1);
		const is_single_day = this.state.from_date === this.state.to_date;

		this.$root.find(".jk-pcs-quick-dates button").removeClass("is-active");
		if (is_single_day && this.state.from_date === today_str) {
			this.$root.find('.jk-pcs-quick-dates button[data-action="today"]').addClass("is-active");
		} else if (is_single_day && this.state.from_date === yesterday_str) {
			this.$root.find('.jk-pcs-quick-dates button[data-action="yesterday"]').addClass("is-active");
		}
	}

	format_money(value, currency) {
		const num = flt(value);
		const curr = currency || "AFN";
		if (num < 0) {
			return `(${format_currency(Math.abs(num), curr)})`;
		}
		return format_currency(num, curr);
	}

	render_report(data) {
		this.update_quick_date_active_state();

		const meta = data.meta || {};
		const summary = data.summary || {};
		const rows = data.rows || [];
		const currency = meta.currency || "AFN";
		const show_branch_col = !meta.branch_id;

		const date_display =
			meta.from_date === meta.to_date
				? meta.from_date
				: `${meta.from_date} ${__("to")} ${meta.to_date}`;

		const return_val = flt(summary.total_return_exchange);
		const net_val = flt(summary.net_total);

		const letterhead_html = `
			<header class="jk-pcs-letterhead">
				<div>
					<div class="jk-pcs-eyebrow">${__("Daily POS Closing Reconciliation")}</div>
					<h2 class="jk-pcs-title">${frappe.utils.escape_html(meta.report_title || "")}</h2>
				</div>
				<div class="jk-pcs-meta-grid">
					<div class="jk-pcs-meta-pair">
						<span class="jk-pcs-meta-key">${__("Period")}</span>
						<span class="jk-pcs-meta-val">${frappe.utils.escape_html(date_display)}</span>
					</div>
					<div class="jk-pcs-meta-pair">
						<span class="jk-pcs-meta-key">${__("Branch")}</span>
						<span class="jk-pcs-meta-val">${frappe.utils.escape_html(meta.branch_label || "")}</span>
					</div>
					<div class="jk-pcs-meta-pair">
						<span class="jk-pcs-meta-key">${__("Scope")}</span>
						<span class="jk-pcs-meta-val">${frappe.utils.escape_html(meta.shift_status_label || "")}</span>
					</div>
					<div class="jk-pcs-meta-pair">
						<span class="jk-pcs-meta-key">${__("Currency")}</span>
						<span class="jk-pcs-meta-val">${frappe.utils.escape_html(currency)}</span>
					</div>
				</div>
			</header>
		`;

		const summary_html = `
			<section class="jk-pcs-summary-strip" aria-label="${__("Period Totals")}">
				<div class="jk-pcs-metric">
					<div class="jk-pcs-metric-label">${__("Shifts Processed")}</div>
					<div class="jk-pcs-metric-value">${cint(summary.total_shifts)}</div>
					<div class="jk-pcs-metric-sub">${cint(summary.closed_shifts)} ${__("Closed")} &middot; ${cint(summary.open_shifts)} ${__("Open")}</div>
				</div>
				<div class="jk-pcs-metric">
					<div class="jk-pcs-metric-label">${__("Gross Sales")}</div>
					<div class="jk-pcs-metric-value">${this.format_money(summary.total_sales, currency)}</div>
					<div class="jk-pcs-metric-sub">${cint(summary.total_sales_invoices)} ${__("sales invoices")}</div>
				</div>
				<div class="jk-pcs-metric">
					<div class="jk-pcs-metric-label">${__("Returns & Exchanges")}</div>
					<div class="jk-pcs-metric-value ${return_val < 0 ? "is-negative" : ""}">${this.format_money(return_val, currency)}</div>
					<div class="jk-pcs-metric-sub">${cint(summary.total_return_exchange_invoices)} ${__("return / exchange invoices")}</div>
				</div>
				<div class="jk-pcs-metric is-net">
					<div class="jk-pcs-metric-label">${__("Net Period Total")}</div>
					<div class="jk-pcs-metric-value ${net_val < 0 ? "is-negative" : ""}">${this.format_money(net_val, currency)}</div>
					<div class="jk-pcs-metric-sub">${cint(summary.total_sales_invoices) + cint(summary.total_return_exchange_invoices)} ${__("total invoices processed")}</div>
				</div>
			</section>
		`;

		let body_section_html = "";
		if (!rows.length) {
			body_section_html = `
				<div class="jk-pcs-state">
					<div class="jk-pcs-state-title">${__("No POS Openings or Closings Found")}</div>
					<div class="jk-pcs-state-desc">
						${__("There are no submitted POS shifts for {0} during {1}.", [
							frappe.utils.escape_html(meta.branch_label || ""),
							frappe.utils.escape_html(date_display),
						])}
					</div>
					<button type="button" class="btn btn-default btn-sm jk-pcs-prev-day-btn">&lsaquo; ${__("Check Previous Day")}</button>
				</div>
			`;
		} else {
			const rows_html = rows
				.map((row, idx) => {
					const is_open = row.shift_status === "Open";
					const status_cls = is_open ? "jk-pcs-status-open" : "jk-pcs-status-closed";
					const status_txt = is_open ? __("Open") : __("Closed");

					const cashier_name = frappe.utils.escape_html(row.cashier_name || row.user || "");
					const cashier_id = frappe.utils.escape_html(row.user || "");
					const show_id_sub =
						row.cashier_name &&
						row.user &&
						row.cashier_name.toLowerCase() !== row.user.toLowerCase();

					const opening_link = row.pos_opening_entry
						? `<a class="jk-pcs-doc-link" href="/app/pos-opening-entry/${encodeURIComponent(row.pos_opening_entry)}">${frappe.utils.escape_html(row.pos_opening_entry)}</a>`
						: "";

					const closing_cell = row.pos_closing_entry
						? `<div class="jk-pcs-time-primary">${frappe.utils.escape_html(row.closing_time || "—")}</div>
						   <a class="jk-pcs-doc-link" href="/app/pos-closing-entry/${encodeURIComponent(row.pos_closing_entry)}">${frappe.utils.escape_html(row.pos_closing_entry)}</a>`
						: `<span class="jk-pcs-status jk-pcs-status-open"><span class="jk-pcs-status-dot"></span>${__("Still Open")}</span>`;

					const row_return = flt(row.total_return_exchange);
					const row_net = flt(row.net_total);

					return `
						<tr>
							<td class="jk-pcs-center text-muted">${idx + 1}</td>
							${show_branch_col ? `<td><span class="jk-pcs-branch-code">${frappe.utils.escape_html(row.branch_id || "—")}</span></td>` : ""}
							<td>
								<div class="jk-pcs-cashier-name">${cashier_name}</div>
								${show_id_sub ? `<div class="jk-pcs-cashier-id">${cashier_id}</div>` : ""}
							</td>
							<td class="jk-pcs-nowrap">${frappe.utils.escape_html(row.pos_profile || "—")}</td>
							<td>
								<div class="jk-pcs-time-primary">${frappe.utils.escape_html(row.opening_time || "—")}</div>
								${opening_link}
							</td>
							<td>${closing_cell}</td>
							<td class="jk-pcs-center">
								<span class="jk-pcs-status ${status_cls}">
									<span class="jk-pcs-status-dot"></span>${status_txt}
								</span>
							</td>
							<td class="jk-pcs-num">${cint(row.sales_invoice_count)}</td>
							<td class="jk-pcs-num">${cint(row.return_exchange_count)}</td>
							<td class="jk-pcs-num">${this.format_money(row.total_sales, currency)}</td>
							<td class="jk-pcs-num ${row_return < 0 ? "jk-pcs-neg" : ""}">${this.format_money(row_return, currency)}</td>
							<td class="jk-pcs-num jk-pcs-net-cell ${row_net < 0 ? "jk-pcs-neg" : ""}">${this.format_money(row_net, currency)}</td>
						</tr>
					`;
				})
				.join("");

			const label_colspan = show_branch_col ? 7 : 6;

			body_section_html = `
				<div class="jk-pcs-table-wrap">
					<table class="jk-pcs-table">
						<thead>
							<tr>
								<th class="jk-pcs-center">#</th>
								${show_branch_col ? `<th>${__("Branch")}</th>` : ""}
								<th>${__("Cashier")}</th>
								<th>${__("POS Profile")}</th>
								<th>${__("Opening Time")}</th>
								<th>${__("Closing Time")}</th>
								<th class="jk-pcs-center">${__("Status")}</th>
								<th class="jk-pcs-num">${__("Sales Inv.")}</th>
								<th class="jk-pcs-num">${__("Return / Exch.")}</th>
								<th class="jk-pcs-num">${__("Total Sales")}</th>
								<th class="jk-pcs-num">${__("Returns & Exch.")}</th>
								<th class="jk-pcs-num">${__("Net Total")}</th>
							</tr>
						</thead>
						<tbody>${rows_html}</tbody>
						<tfoot>
							<tr>
								<td colspan="${label_colspan}" class="jk-pcs-num">${__("TOTALS & NET")}</td>
								<td class="jk-pcs-num">${cint(summary.total_sales_invoices)}</td>
								<td class="jk-pcs-num">${cint(summary.total_return_exchange_invoices)}</td>
								<td class="jk-pcs-num">${this.format_money(summary.total_sales, currency)}</td>
								<td class="jk-pcs-num ${return_val < 0 ? "jk-pcs-neg" : ""}">${this.format_money(return_val, currency)}</td>
								<td class="jk-pcs-num jk-pcs-net-cell ${net_val < 0 ? "jk-pcs-neg" : ""}">${this.format_money(net_val, currency)}</td>
							</tr>
						</tfoot>
					</table>
				</div>
			`;
		}

		const footer_note_html = `
			<div class="jk-pcs-footer-note">
				<span>${__("Prepared on")} ${frappe.utils.escape_html(meta.generated_at || "")} ${__("by")} ${frappe.utils.escape_html(meta.generated_by_name || meta.generated_by || "")}</span>
				<span>${__("Accounting Basis: Net Total = Gross Sales + Returns & Exchanges")}</span>
			</div>
		`;

		this.$content.html(`
			<div class="jk-pcs-sheet">
				${letterhead_html}
				${summary_html}
				${body_section_html}
				${footer_note_html}
			</div>
		`);
	}
}
