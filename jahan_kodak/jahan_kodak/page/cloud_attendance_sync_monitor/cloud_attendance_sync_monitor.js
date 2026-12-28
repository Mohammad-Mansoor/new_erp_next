/* Copyright (c) 2026, Jahan Kodak and contributors
 * Cloud HQ Attendance Sync Monitor — Desk Page Controller (Phase 5+).
 * Presentation & user interaction only; all authorization and business rules live in Python.
 */

frappe.pages["cloud-attendance-sync-monitor"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Cloud Attendance Sync Monitor"),
		single_column: true,
	});
	wrapper.cloud_attendance_monitor = new CloudAttendanceSyncMonitor(page);
};

frappe.pages["cloud-attendance-sync-monitor"].refresh = function (wrapper) {
	if (wrapper.cloud_attendance_monitor && wrapper.cloud_attendance_monitor.initialized) {
		wrapper.cloud_attendance_monitor.refresh_all();
	}
};

class CloudAttendanceSyncMonitor {
	constructor(page) {
		this.page = page;
		this.initialized = false;
		this._overview_seq = 0;
		this._tab_seq = 0;
		this.active_tab = "overview";
		this.overview = null;
		this.capabilities = {};

		this.filters = {
			branch_id: "",
			device: "",
			status: "",
			run_type: "",
			from_date: "",
			to_date: "",
			employee_or_pin: "",
			punch_uid: "",
			lookback_days: 30,
		};

		this.pagination = {
			inbox: { limit: 25, offset: 0, total: 0 },
			exceptions: { limit: 25, offset: 0, total: 0 },
			runs: { limit: 25, offset: 0, total: 0 },
		};

		this.setup_page_actions();
		this.render_shell();
		this.initialized = true;
		this.refresh_all();
	}

	esc(val) {
		if (val === null || val === undefined) return "";
		return frappe.utils.escape_html(String(val));
	}

	doc_link(doctype, name, label) {
		if (!name) return "-";
		const route = frappe.router && frappe.router.slug
			? `/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}`
			: `#Form/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}`;
		return `<a href="${this.esc(route)}" class="jk-casm-mono">${this.esc(label || name)}</a>`;
	}

	badge(text, tone, withDot) {
		const t = tone || "gray";
		const dot = withDot ? `<span class="jk-casm-dot ${this.esc(t)}"></span>` : "";
		return `<span class="jk-casm-badge ${this.esc(t)}">${dot}${this.esc(text || "-")}</span>`;
	}

	status_tone(status) {
		const s = String(status || "").toLowerCase();
		if (["active", "processed", "success", "online", "recent", "advanced", "ok"].includes(s)) return "green";
		if (["stopped", "failed", "dead letter", "offline", "error", "conflict"].includes(s)) return "red";
		if (["degraded", "retry", "stale", "partial", "warning", "held", "investigation", "pending"].includes(s)) return "amber";
		if (["received", "processing"].includes(s)) return "blue";
		return "gray";
	}

	setup_page_actions() {
		this.page.set_primary_action(__("Refresh"), () => this.refresh_all());
	}

	render_shell() {
		this.$root = $(`
			<div class="jk-casm-root">
				<div class="jk-casm-status-banner"></div>
				<div class="jk-casm-worker-container"></div>
				<div class="jk-casm-nav-row">
					<div class="jk-casm-tabs" role="tablist">
						<button type="button" class="jk-casm-tab active" data-tab="overview">${this.esc(__("Overview & Fleet"))}</button>
						<button type="button" class="jk-casm-tab" data-tab="inbox">${this.esc(__("Inbox Monitor"))}<span class="jk-casm-tab-inbox-badge"></span></button>
						<button type="button" class="jk-casm-tab" data-tab="exceptions">${this.esc(__("Exceptions & Triage"))}</button>
						<button type="button" class="jk-casm-tab" data-tab="watermarks">${this.esc(__("Shift Watermarks"))}</button>
						<button type="button" class="jk-casm-tab" data-tab="runs">${this.esc(__("Run History"))}</button>
					</div>
					<div class="jk-casm-action-bar"></div>
				</div>
				<div class="jk-casm-toolbar" role="region" aria-label="${this.esc(__("Dashboard Filters"))}">
					<div class="jk-casm-filter">
						<label>${this.esc(__("Branch"))}</label>
						<select class="form-control input-sm" data-filter="branch_id"><option value="">${this.esc(__("All Branches"))}</option></select>
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("Device"))}</label>
						<select class="form-control input-sm" data-filter="device"><option value="">${this.esc(__("All Devices"))}</option></select>
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("From Date"))}</label>
						<input type="date" class="form-control input-sm" data-filter="from_date" />
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("To Date"))}</label>
						<input type="date" class="form-control input-sm" data-filter="to_date" />
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("Status"))}</label>
						<select class="form-control input-sm" data-filter="status"><option value="">${this.esc(__("All"))}</option></select>
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("Employee / PIN"))}</label>
						<input type="text" class="form-control input-sm" data-filter="employee_or_pin" placeholder="${this.esc(__("ID or PIN"))}" />
					</div>
					<div class="jk-casm-filter">
						<label>${this.esc(__("Punch UID"))}</label>
						<input type="text" class="form-control input-sm" data-filter="punch_uid" placeholder="BIO-..." />
					</div>
					<div class="jk-casm-filter-actions">
						<button type="button" class="btn btn-default btn-sm" data-action="reset-filters">${this.esc(__("Reset"))}</button>
						<button type="button" class="btn btn-primary btn-sm" data-action="apply-filters">${this.esc(__("Apply"))}</button>
					</div>
				</div>
				<div class="jk-casm-panel"></div>
			</div>
		`);

		this.page.main.empty().append(this.$root);
		this.$banner = this.$root.find(".jk-casm-status-banner");
		this.$worker_strip = this.$root.find(".jk-casm-worker-container");
		this.$action_bar = this.$root.find(".jk-casm-action-bar");
		this.$panel = this.$root.find(".jk-casm-panel");

		this.$root.on("click", ".jk-casm-tab", (e) => {
			const tab = $(e.currentTarget).attr("data-tab");
			if (!tab || tab === this.active_tab) return;
			this.switch_tab(tab);
		});

		this.$root.on("click", "[data-action='apply-filters']", () => {
			this.read_filters_from_dom();
			this.reset_pagination();
			this.refresh_all();
		});

		this.$root.on("click", "[data-action='reset-filters']", () => {
			this.filters = {
				branch_id: "",
				device: "",
				status: "",
				run_type: "",
				from_date: "",
				to_date: "",
				employee_or_pin: "",
				punch_uid: "",
				lookback_days: 30,
			};
			this.$root.find("[data-filter]").each((_, el) => {
				$(el).val("");
			});
			this.reset_pagination();
			this.refresh_all();
		});

		this.$root.on("click", "[data-action='retry-load']", () => this.refresh_all());
		this.$root.on("click", "[data-action='page-prev']", () => this.step_page(-1));
		this.$root.on("click", "[data-action='page-next']", () => this.step_page(1));

		// Operational POST actions — every single mutation goes through confirm_and_post()
		this.$root.on("click", "[data-op]", (e) => {
			const $btn = $(e.currentTarget);
			const op = $btn.attr("data-op");
			const entityId = $btn.attr("data-id") || "";
			const entityType = $btn.attr("data-doctype") || "";
			this.handle_operation(op, entityId, entityType);
		});
	}

	read_filters_from_dom() {
		this.$root.find("[data-filter]").each((_, el) => {
			const $el = $(el);
			const key = $el.attr("data-filter");
			this.filters[key] = ($el.val() || "").trim();
		});
	}

	reset_pagination() {
		Object.keys(this.pagination).forEach((k) => {
			this.pagination[k].offset = 0;
		});
	}

	switch_tab(tab) {
		this.active_tab = tab;
		this.$root.find(".jk-casm-tab").removeClass("active");
		this.$root.find(`.jk-casm-tab[data-tab='${tab}']`).addClass("active");
		this.populate_status_filter_for_tab();
		this.render_action_bar();
		if (tab === "overview") {
			if (this.overview) {
				this.render_overview_panel();
			} else {
				this.refresh_all();
			}
		} else {
			this.load_active_tab();
		}
	}

	populate_status_filter_for_tab() {
		const $sel = this.$root.find("[data-filter='status']");
		const current = this.filters.status || "";
		let options = [""];
		if (this.active_tab === "inbox") {
			options = ["", "Received", "Pending", "Processing", "Processed", "Retry", "Failed", "Dead Letter", "Duplicate"];
		} else if (this.active_tab === "runs") {
			options = ["", "Success", "Partial", "Failed"];
		}
		const html = options
			.map((opt) => `<option value="${this.esc(opt)}">${this.esc(opt || __("All"))}</option>`)
			.join("");
		$sel.html(html);
		if (options.includes(current)) {
			$sel.val(current);
		} else {
			$sel.val("");
			this.filters.status = "";
		}
	}

	populate_filter_options(opts, scope) {
		const $br = this.$root.find("[data-filter='branch_id']");
		const prevBr = this.filters.branch_id || "";
		const branches = (opts && opts.branches) || [];
		let brHtml = "";
		if (!scope || !scope.branch_scoped) {
			brHtml += `<option value="">${this.esc(__("All Branches"))}</option>`;
		}
		branches.forEach((b) => {
			brHtml += `<option value="${this.esc(b)}">${this.esc(b)}</option>`;
		});
		$br.html(brHtml);
		if (prevBr && branches.includes(prevBr)) {
			$br.val(prevBr);
		} else if (scope && scope.branch_scoped && branches.length === 1) {
			$br.val(branches[0]);
			this.filters.branch_id = branches[0];
		}

		const $dev = this.$root.find("[data-filter='device']");
		const prevDev = this.filters.device || "";
		const devices = (opts && opts.devices) || [];
		let devHtml = `<option value="">${this.esc(__("All Devices"))}</option>`;
		devices.forEach((d) => {
			devHtml += `<option value="${this.esc(d.name)}">${this.esc(d.label || d.name)}</option>`;
		});
		$dev.html(devHtml);
		if (prevDev) $dev.val(prevDev);
	}

	render_loading(msg) {
		this.$panel.html(
			`<div class="jk-casm-state"><span class="jk-casm-spinner"></span>${this.esc(msg || __("Loading Cloud HQ attendance telemetry..."))}</div>`
		);
	}

	render_error(msg) {
		this.$panel.html(`
			<div class="jk-casm-state is-error">
				<div style="margin-bottom:10px; font-weight:600;">${this.esc(msg || __("Failed to load monitoring data."))}</div>
				<button type="button" class="btn btn-default btn-xs" data-action="retry-load">${this.esc(__("Retry"))}</button>
			</div>
		`);
	}

	render_empty(msg) {
		this.$panel.html(`<div class="jk-casm-state">${this.esc(msg || __("No records match the current filters."))}</div>`);
	}

	extract_error_message(err, fallback) {
		if (err && typeof err === "object") {
			if (err._server_messages) {
				try {
					const parsed = JSON.parse(err._server_messages);
					if (Array.isArray(parsed) && parsed.length) {
						const first = JSON.parse(parsed[0]);
						if (first && first.message) return first.message;
					}
				} catch (_e) {
					// fall through
				}
			}
			if (err.message) return String(err.message);
		}
		return fallback || __("Operation failed.");
	}

	refresh_all() {
		const seq = ++this._overview_seq;
		this.render_loading(__("Loading Cloud HQ fleet, workers, and synchronization status..."));
		frappe.call({
			method: "jahan_kodak.biometric.cloud_dashboard_api.get_cloud_dashboard_overview",
			args: {
				branch_id: this.filters.branch_id || null,
				device: this.filters.device || null,
			},
			callback: (r) => {
				if (seq !== this._overview_seq) return;
				const data = r && r.message;
				if (!data || data.status !== "OK") {
					this.render_error(__("Unexpected response from Cloud dashboard API."));
					return;
				}
				this.overview = data;
				this.capabilities = data.capabilities || {};
				this.populate_filter_options(data.filter_options, data.user_scope);
				this.populate_status_filter_for_tab();
				this.render_banner();
				this.render_worker_health();
				this.render_tab_badges();
				this.render_action_bar();
				if (this.active_tab === "overview") {
					this.render_overview_panel();
				} else {
					this.load_active_tab();
				}
			},
			error: (err) => {
				if (seq !== this._overview_seq) return;
				this.$banner.empty();
				this.$worker_strip.empty();
				this.$action_bar.empty();
				this.render_error(this.extract_error_message(err, __("Unable to load Cloud HQ dashboard.")));
			},
		});
	}

	render_banner() {
		if (!this.overview) return;
		const enabled = Boolean(this.overview.sync_enabled);
		const wh = this.overview.worker_health || null;
		const ib = this.overview.inbox_summary || {};
		const failedTotal = (ib.Failed || 0) + (ib["Dead Letter"] || 0);
		const tz = this.overview.timezone || "Asia/Kabul";
		const scopeTxt = this.overview.user_scope && this.overview.user_scope.branch_scoped
			? __("Scoped Branch Access: {0}", [(this.overview.user_scope.allowed_branch_ids || []).join(", ")])
			: __("Full Cloud HQ Fleet Access · Authoritative HRMS Checkin & Watermark Engine");

		let heroTone = "is-amber";
		let statusPill = this.badge(__("Sync Disabled"), "amber", true);
		if (enabled) {
			if (wh && wh.tone === "red") {
				heroTone = "is-red";
				statusPill = this.badge(__("Workers Attention Needed"), "red", true);
			} else if (failedTotal > 0) {
				heroTone = "is-red";
				statusPill = this.badge(__("Inbox Failures Detected"), "red", true);
			} else {
				heroTone = "is-green";
				statusPill = this.badge(__("Cloud HQ Active"), "green", true);
			}
		}

		const titleTxt = enabled
			? __("Cloud HQ Attendance Synchronization")
			: __("Cloud HQ Attendance Synchronization (Disabled)");

		this.$banner.html(`
			<div class="jk-casm-hero ${heroTone}">
				<div class="jk-casm-hero-left">
					<div class="jk-casm-hero-title-row">
						<h3 class="jk-casm-hero-title">${this.esc(titleTxt)}</h3>
						${statusPill}
					</div>
					<div class="jk-casm-hero-sub">${this.esc(scopeTxt)}</div>
				</div>
				<div class="jk-casm-hero-meta">
					<span class="jk-casm-chip">${this.esc(__("Timezone"))}: <span class="jk-casm-mono">${this.esc(tz)}</span></span>
					<span class="jk-casm-chip">${this.esc(__("Updated"))}: <span class="jk-casm-mono">${this.esc(this.overview.reference_now || "-")}</span></span>
				</div>
			</div>
		`);
	}

	render_worker_health() {
		if (!this.overview || !this.overview.worker_health) {
			this.$worker_strip.empty();
			return;
		}
		const wh = this.overview.worker_health;
		const tone = wh.tone || this.status_tone(wh.overall_status);
		const headCls = tone === "green" ? "is-green" : tone === "red" ? "is-red" : "is-amber";

		const schedBadge = wh.maintenance_mode
			? this.badge(__("Maintenance Mode"), "red", true)
			: wh.scheduler_active
				? this.badge(__("Scheduler Active"), "green", true)
				: wh.pause_scheduler
					? this.badge(__("Scheduler Paused"), "amber", true)
					: this.badge(__("Scheduler Disabled"), "amber", true);

		const stdQueues = Array.isArray(wh.standard_queues_covered) ? wh.standard_queues_covered : [];
		const queuesHtml = stdQueues.length
			? stdQueues.map((q) => `<span class="jk-casm-queue-pill">${this.esc(q)}</span>`).join(" ")
			: `<span class="jk-casm-worker-sub">${this.esc(__("No standard queues covered"))}</span>`;

		const workerDetail = wh.redis_queue_ok
			? __("{0} standard / {1} total ({2} busy, {3} idle)", [
				wh.standard_queue_workers || 0,
				wh.workers_online || 0,
				wh.workers_busy || 0,
				wh.workers_idle || 0,
			])
			: __("Redis Queue unreachable");

		this.$worker_strip.html(`
			<div class="jk-casm-worker-strip">
				<div class="jk-casm-worker-head ${headCls}">
					<div class="jk-casm-worker-title">
						<span class="jk-casm-dot ${this.esc(tone)}"></span>
						<span>${this.esc(__("Background Workers & Scheduler"))}</span>
						${this.badge(wh.status_label || wh.overall_status, tone)}
					</div>
					<div class="jk-casm-worker-summary">${this.esc(wh.summary || "")}</div>
				</div>
				<div class="jk-casm-worker-grid">
					<div class="jk-casm-worker-cell">
						<div class="jk-casm-worker-k">${this.esc(__("RQ Background Workers"))}</div>
						<div class="jk-casm-worker-v">${this.badge(wh.overall_status || "-", tone, true)}</div>
						<div class="jk-casm-worker-sub">${this.esc(workerDetail)}</div>
					</div>
					<div class="jk-casm-worker-cell">
						<div class="jk-casm-worker-k">${this.esc(__("Frappe Scheduler"))}</div>
						<div class="jk-casm-worker-v">${schedBadge}</div>
						<div class="jk-casm-worker-sub">${this.esc(__("Queues"))}: ${queuesHtml}</div>
					</div>
					<div class="jk-casm-worker-cell">
						<div class="jk-casm-worker-k">${this.esc(__("Last Inbox Process Tick"))}</div>
						<div class="jk-casm-worker-v jk-casm-mono">${this.esc(wh.last_inbox_process_run_at || __("No Run Yet"))}</div>
						<div class="jk-casm-worker-sub">${this.esc(__("Cron schedule: every 1 min"))}</div>
					</div>
					<div class="jk-casm-worker-cell">
						<div class="jk-casm-worker-k">${this.esc(__("Last Watermark Evaluation"))}</div>
						<div class="jk-casm-worker-v jk-casm-mono">${this.esc(wh.last_watermark_advance_run_at || __("No Run Yet"))}</div>
						<div class="jk-casm-worker-sub">${this.esc(__("Safe MIN(W_cloud) gate"))}</div>
					</div>
				</div>
			</div>
		`);
	}

	render_tab_badges() {
		if (!this.overview) return;
		const ib = this.overview.inbox_summary || {};
		const failed = (ib.Failed || 0) + (ib["Dead Letter"] || 0);
		const pending = (ib.Pending || 0) + (ib.Processing || 0);
		const $badge = this.$root.find(".jk-casm-tab-inbox-badge");
		if (failed > 0) {
			$badge.html(`<span class="jk-casm-tab-count is-red">${this.esc(failed)}</span>`);
		} else if (pending > 0) {
			$badge.html(`<span class="jk-casm-tab-count is-amber">${this.esc(pending)}</span>`);
		} else {
			$badge.html("");
		}
	}

	render_action_bar() {
		const c = this.capabilities || {};
		const btns = [];
		if (c.can_trigger_inbox_tick && (this.active_tab === "overview" || this.active_tab === "inbox")) {
			btns.push(`<button type="button" class="btn btn-primary btn-xs" data-op="trigger-inbox-tick">${this.esc(__("Process Inbox Now"))}</button>`);
		}
		if (c.can_retry_inbox && this.active_tab === "inbox") {
			btns.push(`<button type="button" class="btn btn-default btn-xs" data-op="retry-inbox-failed">${this.esc(__("Retry Failed Inbox"))}</button>`);
		}
		if (c.can_reprocess_punches && this.active_tab === "exceptions") {
			btns.push(`<button type="button" class="btn btn-default btn-xs" data-op="reprocess-unmapped">${this.esc(__("Reprocess Unmapped / Error Punches"))}</button>`);
		}
		if (c.can_refresh_checkin_shifts && this.active_tab === "exceptions") {
			btns.push(`<button type="button" class="btn btn-default btn-xs" data-op="refresh-shifts-batch">${this.esc(__("Refresh Unassigned Biometric Shifts"))}</button>`);
		}
		if (c.can_advance_shift_watermarks && this.active_tab === "watermarks") {
			btns.push(`<button type="button" class="btn btn-primary btn-xs" data-op="advance-watermarks">${this.esc(__("Advance Eligible Shift Watermarks"))}</button>`);
		}
		this.$action_bar.html(btns.length ? btns.join("") : "");
	}

	render_overview_panel() {
		const d = this.overview;
		if (!d) return this.render_empty();
		const fh = d.fleet_health || {};
		const ib = d.inbox_summary || {};

		const inboxPending = (ib.Pending || 0) + (ib.Processing || 0);
		const inboxFailed = (ib.Failed || 0) + (ib["Dead Letter"] || 0);

		const kpis = [
			{
				label: __("Registered Branches"),
				value: fh.total_registered_branches || 0,
				sub: __("Active: {0} · Inactive: {1}", [fh.active_branches || 0, fh.inactive_branches || 0]),
				tone: (fh.active_branches || 0) > 0 ? "blue" : "gray",
			},
			{
				label: __("Biometric Devices"),
				value: fh.total_devices || 0,
				sub: __("Enabled: {0} · Disabled: {1}", [fh.enabled_devices || 0, fh.disabled_devices || 0]),
				tone: "blue",
			},
			{
				label: __("Device Communication"),
				value: `${fh.devices_recent_comm || 0} / ${fh.enabled_devices || 0}`,
				sub: __("Recent: {0} · Stale/Offline: {1}", [fh.devices_recent_comm || 0, fh.devices_stale_comm || 0]),
				tone: (fh.devices_stale_comm || 0) > 0 ? "amber" : (fh.devices_recent_comm || 0) > 0 ? "green" : "gray",
			},
			{
				label: __("Branches Pending / Failed"),
				value: `${fh.branches_with_pending_sync || 0} / ${fh.branches_with_delivery_failures || 0}`,
				sub: __("Pending Sync · With Failures"),
				tone: (fh.branches_with_delivery_failures || 0) > 0 ? "red" : (fh.branches_with_pending_sync || 0) > 0 ? "amber" : "green",
			},
			{
				label: __("Inbox Pending / Processing"),
				value: `${ib.Pending || 0} / ${ib.Processing || 0}`,
				sub: __("Received: {0} · Retry: {1}", [ib.Received || 0, ib.Retry || 0]),
				tone: inboxPending > 0 ? "amber" : "green",
			},
			{
				label: __("Inbox Failed / Dead Letter"),
				value: `${ib.Failed || 0} / ${ib["Dead Letter"] || 0}`,
				sub: __("Processed: {0} · Duplicate: {1}", [ib.Processed || 0, ib.Duplicate || 0]),
				tone: inboxFailed > 0 ? "red" : "green",
			},
			{
				label: __("Last Successful Sync"),
				value: fh.last_successful_sync_at || __("Never"),
				sub: __("Site Time ({0})", [d.timezone || "Asia/Kabul"]),
				tone: fh.last_successful_sync_at ? "green" : "gray",
			},
		];

		const kpiHtml = `<div class="jk-casm-kpi-grid">${kpis
			.map(
				(k) => `
				<div class="jk-casm-kpi tone-${this.esc(k.tone)}">
					<div class="jk-casm-kpi-label">${this.esc(k.label)}</div>
					<div class="jk-casm-kpi-value">${this.esc(k.value)}</div>
					<div class="jk-casm-kpi-sub">${this.esc(k.sub)}</div>
				</div>`
			)
			.join("")}</div>`;

		const branchRows = (d.branches || []).length
			? d.branches
					.map((b) => {
						const errTxt = b.latest_error || "";
						return `<tr>
							<td class="jk-casm-mono"><strong>${this.esc(b.branch_id)}</strong></td>
							<td>${this.badge(b.is_active ? __("Active") : __("Inactive"), b.is_active ? "green" : "gray", true)}</td>
							<td class="jk-casm-mono">${this.esc(b.enabled_device_count)} / ${this.esc(b.device_count)}</td>
							<td class="jk-casm-mono">${this.esc(b.online_device_count)} / ${b.stale_or_offline_device_count > 0 ? this.badge(b.stale_or_offline_device_count, "amber") : "0"}</td>
							<td class="jk-casm-mono">${b.pending_inbox_count > 0 ? this.badge(b.pending_inbox_count, "amber") : "0"}</td>
							<td>${b.failed_inbox_count > 0 ? this.badge(b.failed_inbox_count, "red") : `<span class="jk-casm-mono">0</span>`}</td>
							<td class="jk-casm-mono">${this.esc(b.last_successful_sync_at || "-")}</td>
							<td><div class="jk-casm-err-cell ${errTxt ? "has-err" : ""}" title="${this.esc(errTxt)}">${this.esc(errTxt || "-")}</div></td>
						</tr>`;
					})
					.join("")
			: `<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:24px;">${this.esc(__("No branches registered or matching filter."))}</td></tr>`;

		const devRows = (d.devices || []).length
			? d.devices
					.map((dev) => {
						const errTxt = dev.last_error || "";
						return `<tr>
							<td>${this.doc_link("Biometric Device", dev.name, dev.device_name)}</td>
							<td class="jk-casm-mono">${this.esc(dev.serial_number)}</td>
							<td class="jk-casm-mono">${this.esc(dev.branch_id)}</td>
							<td>${this.badge(dev.communication_health, this.status_tone(dev.communication_health), true)}</td>
							<td>${this.esc(dev.last_delivery_mode || "-")}</td>
							<td class="jk-casm-mono">${this.esc(dev.last_heartbeat_at || "-")}</td>
							<td class="jk-casm-mono">${this.esc(dev.last_sync_watermark || "-")}</td>
							<td><div class="jk-casm-err-cell ${errTxt ? "has-err" : ""}" title="${this.esc(errTxt)}">${this.esc(errTxt || "-")}</div></td>
						</tr>`;
					})
					.join("")
			: `<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:24px;">${this.esc(__("No biometric devices registered."))}</td></tr>`;

		this.$panel.html(`
			${kpiHtml}
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Branch Fleet Health"))}</h4>
					<span class="jk-casm-card-meta">${this.esc(__("{0} branch(es)", [(d.branches || []).length]))}</span>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Branch ID"))}</th>
							<th>${this.esc(__("State"))}</th>
							<th>${this.esc(__("Devices (En/Tot)"))}</th>
							<th>${this.esc(__("Online / Stale"))}</th>
							<th>${this.esc(__("Pending Inbox"))}</th>
							<th>${this.esc(__("Failed / DL"))}</th>
							<th>${this.esc(__("Last Successful Sync"))}</th>
							<th>${this.esc(__("Latest Error"))}</th>
						</tr></thead>
						<tbody>${branchRows}</tbody>
					</table>
				</div>
			</div>
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Registered Biometric Devices"))}</h4>
					<span class="jk-casm-card-meta">${this.esc(__("{0} terminal(s)", [(d.devices || []).length]))}</span>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Serial"))}</th>
							<th>${this.esc(__("Branch"))}</th>
							<th>${this.esc(__("Comm Health"))}</th>
							<th>${this.esc(__("Delivery Mode"))}</th>
							<th>${this.esc(__("Last Heartbeat"))}</th>
							<th>${this.esc(__("W_cloud Watermark"))}</th>
							<th>${this.esc(__("Last Error"))}</th>
						</tr></thead>
						<tbody>${devRows}</tbody>
					</table>
				</div>
			</div>
		`);
	}

	load_active_tab() {
		const seq = ++this._tab_seq;
		if (this.active_tab === "inbox") {
			this.render_loading(__("Loading Cloud Inbox records..."));
			const pg = this.pagination.inbox;
			frappe.call({
				method: "jahan_kodak.biometric.cloud_dashboard_api.get_cloud_inbox_records",
				args: {
					branch_id: this.filters.branch_id || null,
					device: this.filters.device || null,
					status: this.filters.status || null,
					from_date: this.filters.from_date || null,
					to_date: this.filters.to_date || null,
					employee_or_pin: this.filters.employee_or_pin || null,
					punch_uid: this.filters.punch_uid || null,
					limit: pg.limit,
					offset: pg.offset,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_inbox_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load Inbox records.")));
				},
			});
		} else if (this.active_tab === "exceptions") {
			this.render_loading(__("Loading attendance exceptions and triage queue..."));
			const pg = this.pagination.exceptions;
			frappe.call({
				method: "jahan_kodak.biometric.cloud_dashboard_api.get_cloud_exceptions",
				args: {
					branch_id: this.filters.branch_id || null,
					device: this.filters.device || null,
					employee: this.filters.employee_or_pin || null,
					lookback_days: this.filters.lookback_days || 30,
					limit: pg.limit,
					offset: pg.offset,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_exceptions_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load attendance exceptions.")));
				},
			});
		} else if (this.active_tab === "watermarks") {
			this.render_loading(__("Evaluating Shift Type watermarks..."));
			frappe.call({
				method: "jahan_kodak.biometric.cloud_dashboard_api.get_cloud_shift_watermarks",
				args: {
					branch_id: this.filters.branch_id || null,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_watermarks_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load Shift Type watermarks.")));
				},
			});
		} else if (this.active_tab === "runs") {
			this.render_loading(__("Loading Cloud synchronization run history..."));
			const pg = this.pagination.runs;
			frappe.call({
				method: "jahan_kodak.biometric.cloud_dashboard_api.get_cloud_run_history",
				args: {
					branch_id: this.filters.branch_id || null,
					device: this.filters.device || null,
					status: this.filters.status || null,
					from_date: this.filters.from_date || null,
					to_date: this.filters.to_date || null,
					limit: pg.limit,
					offset: pg.offset,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_runs_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load run history.")));
				},
			});
		}
	}

	render_pager(tabKey, total, returnedCount) {
		const pg = this.pagination[tabKey];
		pg.total = total || 0;
		const start = pg.total ? pg.offset + 1 : 0;
		const end = Math.min(pg.total, pg.offset + returnedCount);
		const prevDis = pg.offset <= 0 ? "disabled" : "";
		const nextDis = pg.offset + pg.limit >= pg.total ? "disabled" : "";
		return `
			<div class="jk-casm-pager">
				<div>${this.esc(__("Showing {0}-{1} of {2}", [start, end, pg.total]))}</div>
				<div class="jk-casm-btn-group">
					<button type="button" class="btn btn-default btn-xs" data-action="page-prev" ${prevDis}>${this.esc(__("Previous"))}</button>
					<button type="button" class="btn btn-default btn-xs" data-action="page-next" ${nextDis}>${this.esc(__("Next"))}</button>
				</div>
			</div>
		`;
	}

	step_page(dir) {
		const pg = this.pagination[this.active_tab];
		if (!pg) return;
		const next = pg.offset + dir * pg.limit;
		if (next < 0 || next >= pg.total) return;
		pg.offset = next;
		this.load_active_tab();
	}

	render_inbox_panel(data) {
		if (!data || !data.records || !data.records.length) {
			return this.render_empty(__("No Attendance Sync Inbox records found for these filters."));
		}
		const canRetry = Boolean(this.capabilities.can_retry_inbox);
		const rows = data.records
			.map((r) => {
				const actions = [
					`<button type="button" class="btn btn-default btn-xs" data-op="inspect-event" data-doctype="Attendance Sync Inbox" data-id="${this.esc(r.name)}">${this.esc(__("Inspect"))}</button>`,
				];
				if (canRetry && r.can_retry) {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="retry-inbox-single" data-id="${this.esc(r.event_id)}">${this.esc(__("Retry"))}</button>`
					);
				}
				const errTxt = r.last_error || "";
				const lt = (r.log_type || "").toUpperCase();
				const typeCell = lt === "IN"
					? this.badge("IN", "green")
					: lt === "OUT"
						? this.badge("OUT", "amber")
						: `<span class="jk-casm-mono">-</span>`;
				return `<tr>
					<td>${this.doc_link("Attendance Sync Inbox", r.name, r.event_id)}</td>
					<td class="jk-casm-mono">${this.esc(r.branch_id || "-")}</td>
					<td>${r.device ? this.doc_link("Biometric Device", r.device, r.device) : this.esc(r.device_serial_number || "-")}</td>
					<td class="jk-casm-mono">${this.esc(r.punch_time || "-")}</td>
					<td>${typeCell}</td>
					<td>${this.badge(r.status, this.status_tone(r.status), true)}</td>
					<td>${r.employee ? this.doc_link("Employee", r.employee, r.employee) : this.esc(r.device_user_id || "-")}</td>
					<td>${r.employee_checkin ? this.doc_link("Employee Checkin", r.employee_checkin, r.employee_checkin) : this.esc(r.punch_outcome || "-")}</td>
					<td class="jk-casm-mono">${this.esc(r.retry_count)}</td>
					<td><div class="jk-casm-err-cell ${errTxt ? "has-err" : ""}" title="${this.esc(errTxt)}">${this.esc(errTxt || "-")}</div></td>
					<td style="white-space:nowrap;"><div class="jk-casm-btn-group">${actions.join("")}</div></td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Attendance Sync Inbox ({0})", [data.timezone || "Asia/Kabul"]))}</h4>
					<span class="jk-casm-card-meta">${this.esc(__("{0} total event(s)", [data.total || 0]))}</span>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Event / Punch UID"))}</th>
							<th>${this.esc(__("Branch"))}</th>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Punch Time"))}</th>
							<th>${this.esc(__("Type"))}</th>
							<th>${this.esc(__("Status"))}</th>
							<th>${this.esc(__("Employee / PIN"))}</th>
							<th>${this.esc(__("Checkin / Outcome"))}</th>
							<th>${this.esc(__("Retries"))}</th>
							<th>${this.esc(__("Last Error"))}</th>
							<th>${this.esc(__("Actions"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
				${this.render_pager("inbox", data.total, data.returned_count)}
			</div>
		`);
	}

	render_exceptions_panel(data) {
		if (!data || !data.exceptions || !data.exceptions.length) {
			return this.render_empty(__("No unresolved biometric attendance exceptions found."));
		}
		const c = this.capabilities || {};
		const rows = data.exceptions
			.map((ex) => {
				const actions = [];
				if (["Attendance Sync Inbox", "Biometric Punch Log", "Employee Checkin"].includes(ex.entity_doctype)) {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="inspect-event" data-doctype="${this.esc(ex.entity_doctype)}" data-id="${this.esc(ex.entity_name)}">${this.esc(__("Inspect"))}</button>`
					);
				}
				if (c.can_retry_inbox && ex.entity_doctype === "Attendance Sync Inbox" && ex.category === "UNRESOLVED_INBOX_FAILED_OR_DEAD_LETTER") {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="retry-inbox-single" data-id="${this.esc(ex.entity_name)}">${this.esc(__("Retry Inbox"))}</button>`
					);
				}
				if (c.can_reprocess_punches && ex.entity_doctype === "Biometric Punch Log" && ["UNMAPPED_BIOMETRIC_EMPLOYEE", "BIOMETRIC_PUNCH_PROCESSING_ERROR", "PENDING_BIOMETRIC_PUNCH_LOG", "INACTIVE_BIOMETRIC_EMPLOYEE"].includes(ex.category)) {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="reprocess-punch-single" data-id="${this.esc(ex.entity_name)}">${this.esc(__("Reprocess"))}</button>`
					);
				}
				if (c.can_refresh_checkin_shifts && ex.entity_doctype === "Employee Checkin" && ex.category === "MISSING_SHIFT_TYPE") {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="refresh-shift-single" data-id="${this.esc(ex.entity_name)}">${this.esc(__("Refresh Shift"))}</button>`
					);
				}
				if (c.can_requeue_skipped_checkins && ex.entity_doctype === "Employee Checkin" && ex.category === "SKIPPED_CHECKIN_ELIGIBLE_FOR_REQUEUE") {
					actions.push(
						`<button type="button" class="btn btn-default btn-xs" data-op="requeue-checkin-single" data-id="${this.esc(ex.entity_name)}">${this.esc(__("Requeue"))}</button>`
					);
				}
				const targetLink = ex.entity_doctype === "Shift Type Advisory"
					? this.doc_link("Shift Type", ex.entity_name, ex.entity_name)
					: this.doc_link(ex.entity_doctype, ex.entity_name, ex.entity_name);
				return `<tr>
					<td>${this.badge(ex.severity, this.status_tone(ex.severity), true)}</td>
					<td class="jk-casm-mono">${this.esc(ex.category)}</td>
					<td>${targetLink}</td>
					<td class="jk-casm-mono">${this.esc(ex.branch_id || "-")}</td>
					<td>${ex.employee ? this.doc_link("Employee", ex.employee, ex.employee) : this.esc(ex.device_user_id || "-")}</td>
					<td>${ex.shift_type ? this.doc_link("Shift Type", ex.shift_type, ex.shift_type) : "-"}</td>
					<td class="jk-casm-mono">${this.esc(ex.event_time || "-")}</td>
					<td><div>${this.esc(ex.reason)}</div><div style="color:var(--text-muted);font-size:11px;margin-top:2px;">${this.esc(ex.recommended_action || "")}</div></td>
					<td style="white-space:nowrap;"><div class="jk-casm-btn-group">${actions.join("")}</div></td>
				</tr>`;
			})
			.join("");

		const sev = data.counts_by_severity || {};
		this.$panel.html(`
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Attendance Exceptions & Operational Triage"))}</h4>
					<div class="jk-casm-card-meta">
						${this.badge(__("Errors: {0}", [sev.error || 0]), "red")}
						${this.badge(__("Investigation: {0}", [sev.investigation || 0]), "amber")}
						${this.badge(__("Warnings: {0}", [sev.warning || 0]), "blue")}
					</div>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Severity"))}</th>
							<th>${this.esc(__("Category"))}</th>
							<th>${this.esc(__("Record"))}</th>
							<th>${this.esc(__("Branch"))}</th>
							<th>${this.esc(__("Employee"))}</th>
							<th>${this.esc(__("Shift"))}</th>
							<th>${this.esc(__("Event Time"))}</th>
							<th>${this.esc(__("Reason & Recommended Action"))}</th>
							<th>${this.esc(__("Actions"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
				${this.render_pager("exceptions", data.total, data.returned_count)}
			</div>
		`);
	}

	render_watermarks_panel(data) {
		if (!data) return this.render_empty();
		const notice = `
			<div class="jk-casm-banner is-info">
				<div><strong>${this.esc(__("HRMS Auto Attendance Separation"))}:</strong> ${this.esc(data.hrms_boundary_notice || "")}</div>
				<div class="jk-casm-mono">${this.esc(__("Last Advance Run"))}: ${this.esc(data.last_watermark_advance_run_at || __("Never"))}</div>
			</div>
		`;
		if (!data.shifts || !data.shifts.length) {
			this.$panel.html(notice + `<div class="jk-casm-state">${this.esc(__("No biometric-linked Shift Types found for current filters."))}</div>`);
			return;
		}
		const canAdv = Boolean(this.capabilities.can_advance_shift_watermarks);
		const rows = data.shifts
			.map((s) => {
				const devSummary = `${s.linked_device_count || 0} linked (${(s.offline_devices || []).length} offline, ${(s.stale_devices || []).length} stale, ${(s.missing_watermark_devices || []).length} uninit)`;
				const btn = canAdv && s.eligible
					? `<button type="button" class="btn btn-primary btn-xs" data-op="advance-watermark-single" data-id="${this.esc(s.shift_type)}">${this.esc(__("Advance Watermark"))}</button>`
					: "-";
				const warnTxt = (s.warnings || []).join("; ");
				return `<tr>
					<td>${this.doc_link("Shift Type", s.shift_type, s.shift_type)}</td>
					<td class="jk-casm-mono">${this.esc(s.previous_last_sync || "-")}</td>
					<td class="jk-casm-mono">${this.esc(s.safe_watermark || "-")}</td>
					<td class="jk-casm-mono">${this.esc(s.w_cloud || "-")}</td>
					<td class="jk-casm-mono">${this.esc(s.oldest_unprocessed_punch_time || "-")}</td>
					<td>${this.esc(devSummary)}</td>
					<td>${this.badge(`${s.action}: ${s.reason}`, this.status_tone(s.action), true)}</td>
					<td class="jk-casm-mono">${this.esc(s.last_shift_modified_at || "-")}</td>
					<td><div class="jk-casm-err-cell ${warnTxt ? "has-err" : ""}" title="${this.esc(warnTxt)}">${this.esc(warnTxt || "-")}</div></td>
					<td>${btn}</td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			${notice}
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Shift Watermark & Attendance Completion Frontier"))}</h4>
					<span class="jk-casm-card-meta">${this.esc(__("{0} linked shift(s)", [data.shifts.length]))}</span>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Shift Type"))}</th>
							<th>${this.esc(__("Current last_sync"))}</th>
							<th>${this.esc(__("Safe Watermark"))}</th>
							<th>${this.esc(__("W_cloud (MIN)"))}</th>
							<th>${this.esc(__("Oldest Unresolved"))}</th>
							<th>${this.esc(__("Linked Devices"))}</th>
							<th>${this.esc(__("Status"))}</th>
							<th>${this.esc(__("Last Updated"))}</th>
							<th>${this.esc(__("Warnings"))}</th>
							<th>${this.esc(__("Action"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
			</div>
		`);
	}

	render_runs_panel(data) {
		if (!data || !data.records || !data.records.length) {
			return this.render_empty(__("No Cloud HQ synchronization run logs found."));
		}
		const rows = data.records
			.map((r) => {
				const msgTxt = r.message || "";
				return `<tr>
					<td>${this.doc_link("Attendance Sync Run Log", r.name, r.run_type)}</td>
					<td class="jk-casm-mono">${this.esc(r.branch_id || "-")}</td>
					<td>${r.device ? this.doc_link("Biometric Device", r.device, r.device) : "-"}</td>
					<td class="jk-casm-mono">${this.esc(r.started_at || "-")}</td>
					<td class="jk-casm-mono">${this.esc(r.ended_at || "-")}</td>
					<td class="jk-casm-mono">${this.esc(r.records_synced)} / ${this.esc(r.records_fetched)}</td>
					<td>${r.records_failed > 0 ? this.badge(r.records_failed, "red") : `<span class="jk-casm-mono">0</span>`}</td>
					<td>${this.badge(r.status, this.status_tone(r.status), true)}</td>
					<td><div class="jk-casm-err-cell ${r.status === "Failed" ? "has-err" : ""}" title="${this.esc(msgTxt)}">${this.esc(msgTxt || "-")}</div></td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			<div class="jk-casm-card">
				<div class="jk-casm-card-head">
					<h4 class="jk-casm-card-title">${this.esc(__("Cloud HQ Synchronization Run History"))}</h4>
					<span class="jk-casm-card-meta">${this.esc(__("{0} total run(s)", [data.total || 0]))}</span>
				</div>
				<div class="jk-casm-table-wrap">
					<table class="jk-casm-table">
						<thead><tr>
							<th>${this.esc(__("Run Type"))}</th>
							<th>${this.esc(__("Branch"))}</th>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Started"))}</th>
							<th>${this.esc(__("Ended"))}</th>
							<th>${this.esc(__("Processed / Fetched"))}</th>
							<th>${this.esc(__("Failed"))}</th>
							<th>${this.esc(__("Status"))}</th>
							<th>${this.esc(__("Summary / Error"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
				${this.render_pager("runs", data.total, data.returned_count)}
			</div>
		`);
	}

	confirm_and_post(confirmMessage, method, args, successLabel) {
		frappe.confirm(confirmMessage, () => {
			frappe.call({
				method,
				type: "POST",
				args: args || {},
				freeze: true,
				callback: (r) => {
					const msg = r && r.message;
					frappe.show_alert({
						message: this.esc(successLabel || __("Operation completed.")),
						indicator: msg && msg.status === "Failed" ? "red" : "green",
					});
					this.refresh_all();
				},
				error: (err) => {
					frappe.msgprint({
						title: __("Operation Failed"),
						indicator: "red",
						message: this.esc(this.extract_error_message(err, __("Operation failed."))),
					});
				},
			});
		});
	}

	inspect_event(doctype, name) {
		frappe.call({
			method: "jahan_kodak.biometric.cloud_dashboard_api.inspect_cloud_event_detail",
			args: { entity_doctype: doctype, entity_name: name },
			callback: (r) => {
				const detail = r && r.message && r.message.detail;
				if (!detail) return;
				const pretty = JSON.stringify(detail, null, 2);
				frappe.msgprint({
					title: `${doctype}: ${name}`,
					message: `<pre style="max-height:420px;overflow:auto;font-size:11px;">${this.esc(pretty)}</pre>`,
					wide: true,
				});
			},
			error: (err) => {
				frappe.msgprint({
					title: __("Inspection Failed"),
					indicator: "red",
					message: this.esc(this.extract_error_message(err, __("Unable to inspect record."))),
				});
			},
		});
	}

	handle_operation(op, entityId, entityType) {
		if (op === "inspect-event") {
			this.inspect_event(entityType, entityId);
			return;
		}
		if (op === "trigger-inbox-tick") {
			if (!this.capabilities.can_trigger_inbox_tick) return;
			this.confirm_and_post(
				__("Run one bounded Cloud HQ Inbox processing and watermark evaluation tick now? (HRMS Auto Attendance will NOT be executed.)"),
				"jahan_kodak.biometric.cloud_dashboard_api.trigger_cloud_inbox_processing",
				{},
				__("Cloud HQ inbox tick completed.")
			);
		} else if (op === "retry-inbox-failed") {
			if (!this.capabilities.can_retry_inbox) return;
			this.confirm_and_post(
				__("Reset eligible Failed Attendance Sync Inbox rows back to Received for reprocessing?"),
				"jahan_kodak.biometric.cloud_dashboard_api.retry_cloud_inbox_entries",
				{ include_dead_letter: 0, limit: 50 },
				__("Eligible Failed Inbox entries requeued.")
			);
		} else if (op === "retry-inbox-single" && entityId) {
			if (!this.capabilities.can_retry_inbox) return;
			this.confirm_and_post(
				__("Reset Inbox event '{0}' back to Received for reprocessing?", [entityId]),
				"jahan_kodak.biometric.cloud_dashboard_api.retry_cloud_inbox_entries",
				{ event_ids: JSON.stringify([entityId]), include_dead_letter: 1 },
				__("Inbox event requeued.")
			);
		} else if (op === "reprocess-unmapped") {
			if (!this.capabilities.can_reprocess_punches) return;
			this.confirm_and_post(
				__("Reprocess up to 50 eligible unresolved Biometric Punch Logs for the current filter scope?"),
				"jahan_kodak.biometric.cloud_dashboard_api.reprocess_cloud_punch_logs",
				{ branch_id: this.filters.branch_id || null, limit: 50 },
				__("Punch reprocessing completed.")
			);
		} else if (op === "reprocess-punch-single" && entityId) {
			if (!this.capabilities.can_reprocess_punches) return;
			this.confirm_and_post(
				__("Reprocess Biometric Punch Log '{0}'?", [entityId]),
				"jahan_kodak.biometric.cloud_dashboard_api.reprocess_cloud_punch_logs",
				{ punch_uids: JSON.stringify([entityId]) },
				__("Punch log reprocessed.")
			);
		} else if (op === "refresh-shifts-batch") {
			if (!this.capabilities.can_refresh_checkin_shifts) return;
			this.confirm_and_post(
				__("Refresh unassigned biometric Employee Checkin shifts using unambiguous HRMS shift rules? (Ambiguous shifts and existing Attendance records are never modified.)"),
				"jahan_kodak.biometric.cloud_dashboard_api.refresh_cloud_unassigned_checkin_shifts",
				{ branch_id: this.filters.branch_id || null, limit: 50 },
				__("Biometric checkin shift refresh completed.")
			);
		} else if (op === "refresh-shift-single" && entityId) {
			if (!this.capabilities.can_refresh_checkin_shifts) return;
			this.confirm_and_post(
				__("Refresh HRMS shift assignment for biometric Employee Checkin '{0}'?", [entityId]),
				"jahan_kodak.biometric.cloud_dashboard_api.refresh_cloud_unassigned_checkin_shifts",
				{ checkin_names: JSON.stringify([entityId]) },
				__("Checkin shift refreshed.")
			);
		} else if (op === "requeue-checkin-single" && entityId) {
			if (!this.capabilities.can_requeue_skipped_checkins) return;
			this.confirm_and_post(
				__("Clear skip_auto_attendance on eligible biometric Employee Checkin '{0}'? Existing Attendance conflicts will remain blocked.", [entityId]),
				"jahan_kodak.biometric.cloud_dashboard_api.requeue_cloud_skipped_checkins",
				{ checkin_names: JSON.stringify([entityId]) },
				__("Skipped checkin requeued.")
			);
		} else if (op === "advance-watermarks" || (op === "advance-watermark-single" && entityId)) {
			if (!this.capabilities.can_advance_shift_watermarks) return;
			const label = entityId
				? __("Advance last_sync_of_checkin for Shift Type '{0}' using verified safe watermark rules? This does NOT execute HRMS Auto Attendance.", [entityId])
				: __("Advance last_sync_of_checkin for all eligible biometric-linked Shift Types? This does NOT execute HRMS Auto Attendance.");
			this.confirm_and_post(
				label,
				"jahan_kodak.biometric.cloud_dashboard_api.advance_cloud_shift_watermarks",
				{ shift_type: entityId || null },
				__("Shift watermark advancement completed.")
			);
		}
	}
}
