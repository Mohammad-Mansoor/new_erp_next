/* Copyright (c) 2026, Jahan Kodak and contributors
 * Local Branch Attendance Sync Monitor — Desk Page Controller (Phase 5+).
 * Presentation & user interaction only; branch identity, RBAC, and sync logic live in Python.
 */

frappe.pages["branch-attendance-sync-monitor"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Branch Attendance Sync Monitor"),
		single_column: true,
	});
	wrapper.branch_attendance_monitor = new BranchAttendanceSyncMonitor(page);
};

frappe.pages["branch-attendance-sync-monitor"].refresh = function (wrapper) {
	if (wrapper.branch_attendance_monitor && wrapper.branch_attendance_monitor.initialized) {
		wrapper.branch_attendance_monitor.refresh_all();
	}
};

class BranchAttendanceSyncMonitor {
	constructor(page) {
		this.page = page;
		this.initialized = false;
		this._overview_seq = 0;
		this._tab_seq = 0;
		this.active_tab = "overview";
		this.overview = null;
		this.capabilities = {};

		this.filters = {
			device: "",
			status: "",
			run_type: "",
			from_date: "",
			to_date: "",
			punch_uid: "",
		};

		this.pagination = {
			outbox: { limit: 25, offset: 0, total: 0 },
			punches: { limit: 25, offset: 0, total: 0 },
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
		return `<a href="${this.esc(route)}" class="jk-basm-mono">${this.esc(label || name)}</a>`;
	}

	badge(text, tone, withDot) {
		const t = tone || "gray";
		const dot = withDot ? `<span class="jk-basm-dot ${this.esc(t)}"></span>` : "";
		return `<span class="jk-basm-badge ${this.esc(t)}">${dot}${this.esc(text || "-")}</span>`;
	}

	status_tone(status) {
		const s = String(status || "").toLowerCase();
		if (["active", "delivered", "synced", "synced to cloud", "success", "online", "healthy (recent sync)"].includes(s)) return "green";
		if (["stopped", "failed", "dead letter", "offline", "error", "direct push failed", "degraded (last attempt failed)"].includes(s)) return "red";
		if (["degraded", "retry", "stale", "partial", "pending", "idle / stale", "disabled", "not configured", "incomplete configuration", "no recorded cloud communication"].includes(s)) return "amber";
		if (["processing", "sending", "queued for cloud", "direct pushing"].includes(s)) return "blue";
		return "gray";
	}

	setup_page_actions() {
		this.page.set_primary_action(__("Refresh"), () => this.refresh_all());
	}

	render_shell() {
		this.$root = $(`
			<div class="jk-basm-root">
				<div class="jk-basm-status-banner"></div>
				<div class="jk-basm-worker-container"></div>
				<div class="jk-basm-nav-row">
					<div class="jk-basm-tabs" role="tablist">
						<button type="button" class="jk-basm-tab active" data-tab="overview">${this.esc(__("Connection & Devices"))}</button>
						<button type="button" class="jk-basm-tab" data-tab="outbox">${this.esc(__("Outbox Monitor"))}<span class="jk-basm-tab-outbox-badge"></span></button>
						<button type="button" class="jk-basm-tab" data-tab="punches">${this.esc(__("Punch Stream"))}</button>
						<button type="button" class="jk-basm-tab" data-tab="runs">${this.esc(__("Branch Run History"))}</button>
					</div>
					<div class="jk-basm-action-bar"></div>
				</div>
				<div class="jk-basm-toolbar" role="region" aria-label="${this.esc(__("Branch Monitor Filters"))}">
					<div class="jk-basm-filter">
						<label>${this.esc(__("Device"))}</label>
						<select class="form-control input-sm" data-filter="device"><option value="">${this.esc(__("All Local Devices"))}</option></select>
					</div>
					<div class="jk-basm-filter">
						<label>${this.esc(__("Status"))}</label>
						<select class="form-control input-sm" data-filter="status"><option value="">${this.esc(__("All"))}</option></select>
					</div>
					<div class="jk-basm-filter">
						<label>${this.esc(__("From Date"))}</label>
						<input type="date" class="form-control input-sm" data-filter="from_date" />
					</div>
					<div class="jk-basm-filter">
						<label>${this.esc(__("To Date"))}</label>
						<input type="date" class="form-control input-sm" data-filter="to_date" />
					</div>
					<div class="jk-basm-filter">
						<label>${this.esc(__("Punch UID"))}</label>
						<input type="text" class="form-control input-sm" data-filter="punch_uid" placeholder="BIO-..." />
					</div>
					<div class="jk-basm-filter-actions">
						<button type="button" class="btn btn-default btn-sm" data-action="reset-filters">${this.esc(__("Reset"))}</button>
						<button type="button" class="btn btn-primary btn-sm" data-action="apply-filters">${this.esc(__("Apply"))}</button>
					</div>
				</div>
				<div class="jk-basm-panel"></div>
			</div>
		`);

		this.page.main.empty().append(this.$root);
		this.$banner = this.$root.find(".jk-basm-status-banner");
		this.$worker_strip = this.$root.find(".jk-basm-worker-container");
		this.$action_bar = this.$root.find(".jk-basm-action-bar");
		this.$panel = this.$root.find(".jk-basm-panel");

		this.$root.on("click", ".jk-basm-tab", (e) => {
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
				device: "",
				status: "",
				run_type: "",
				from_date: "",
				to_date: "",
				punch_uid: "",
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

		this.$root.on("click", "[data-op]", (e) => {
			const $btn = $(e.currentTarget);
			const op = $btn.attr("data-op");
			const targetId = $btn.attr("data-id") || "";
			this.handle_operation(op, targetId);
		});
	}

	read_filters_from_dom() {
		this.$root.find("[data-filter]").each((_, el) => {
			const $el = $(el);
			this.filters[$el.attr("data-filter")] = ($el.val() || "").trim();
		});
	}

	reset_pagination() {
		Object.keys(this.pagination).forEach((k) => {
			this.pagination[k].offset = 0;
		});
	}

	switch_tab(tab) {
		this.active_tab = tab;
		this.$root.find(".jk-basm-tab").removeClass("active");
		this.$root.find(`.jk-basm-tab[data-tab='${tab}']`).addClass("active");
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
		if (this.active_tab === "outbox") {
			options = ["", "Pending", "Processing", "Retry", "Delivered", "Failed", "Dead Letter"];
		} else if (this.active_tab === "punches") {
			options = ["", "Pending", "Direct Pushing", "Queued for Cloud", "Synced to Cloud", "Direct Push Failed", "Error"];
		} else if (this.active_tab === "runs") {
			options = ["", "Success", "Partial", "Failed"];
		}
		$sel.html(
			options.map((opt) => `<option value="${this.esc(opt)}">${this.esc(opt || __("All"))}</option>`).join("")
		);
		if (options.includes(current)) {
			$sel.val(current);
		} else {
			$sel.val("");
			this.filters.status = "";
		}
	}

	populate_device_filter(opts) {
		const $dev = this.$root.find("[data-filter='device']");
		const prev = this.filters.device || "";
		const devices = (opts && opts.devices) || [];
		let html = `<option value="">${this.esc(__("All Local Devices"))}</option>`;
		devices.forEach((d) => {
			html += `<option value="${this.esc(d.name)}">${this.esc(d.label || d.name)}</option>`;
		});
		$dev.html(html);
		if (prev) $dev.val(prev);
	}

	render_loading(msg) {
		this.$panel.html(
			`<div class="jk-basm-state"><span class="jk-basm-spinner"></span>${this.esc(msg || __("Loading Local Branch attendance monitor..."))}</div>`
		);
	}

	render_error(msg) {
		this.$panel.html(`
			<div class="jk-basm-state is-error">
				<div style="margin-bottom:10px;font-weight:600;">${this.esc(msg || __("Unable to load Local Branch monitor."))}</div>
				<button type="button" class="btn btn-default btn-xs" data-action="retry-load">${this.esc(__("Retry"))}</button>
			</div>
		`);
	}

	render_empty(msg) {
		this.$panel.html(`<div class="jk-basm-state">${this.esc(msg || __("No records found for this Local Branch."))}</div>`);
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
		this.render_loading(__("Loading Local Branch connection, workers, and device status..."));
		frappe.call({
			method: "jahan_kodak.biometric.branch_dashboard_api.get_branch_dashboard_overview",
			args: {},
			callback: (r) => {
				if (seq !== this._overview_seq) return;
				const data = r && r.message;
				if (!data || data.status !== "OK") {
					this.render_error(__("Unexpected response from Branch dashboard API."));
					return;
				}
				this.overview = data;
				this.capabilities = data.capabilities || {};
				this.populate_device_filter(data.filter_options);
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
				this.render_error(this.extract_error_message(err, __("Unable to load Local Branch dashboard.")));
			},
		});
	}

	render_banner() {
		if (!this.overview) return;
		const cs = this.overview.connection_status || {};
		const wh = this.overview.worker_health || null;
		const branchLabel = cs.branch_id
			? `${cs.branch || cs.branch_id} (${cs.branch_id})`
			: __("Branch Not Configured");

		let heroTone = "is-amber";
		let statusPill = this.badge(__("Sync Disabled"), "amber", true);
		if (cs.enabled && cs.configured) {
			if (wh && wh.tone === "red") {
				heroTone = "is-red";
				statusPill = this.badge(__("Workers Attention Needed"), "red", true);
			} else if ((cs.failed_delivery_count || 0) > 0) {
				heroTone = "is-red";
				statusPill = this.badge(__("Delivery Failures"), "red", true);
			} else {
				heroTone = "is-green";
				statusPill = this.badge(__("Local Branch Active"), "green", true);
			}
		}

		const subText = cs.enabled
			? __("Local Branch Staging & Outbound Sync · Cloud HQ processes HRMS Employee Checkins")
			: __("Attendance Sync is disabled in Attendance Sync Config (read-only monitoring active)");

		this.$banner.html(`
			<div class="jk-basm-hero ${heroTone}">
				<div class="jk-basm-hero-left">
					<div class="jk-basm-hero-title-row">
						<h3 class="jk-basm-hero-title">${this.esc(branchLabel)}</h3>
						${statusPill}
					</div>
					<div class="jk-basm-hero-sub">${this.esc(subText)}</div>
				</div>
				<div class="jk-basm-hero-meta">
					<span class="jk-basm-chip">${this.esc(__("Timezone"))}: <span class="jk-basm-mono">${this.esc(this.overview.timezone || "Asia/Kabul")}</span></span>
					<span class="jk-basm-chip">${this.esc(__("Updated"))}: <span class="jk-basm-mono">${this.esc(this.overview.reference_now || "-")}</span></span>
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
			? stdQueues.map((q) => `<span class="jk-basm-queue-pill">${this.esc(q)}</span>`).join(" ")
			: `<span class="jk-basm-worker-sub">${this.esc(__("No standard queues covered"))}</span>`;

		const workerDetail = wh.redis_queue_ok
			? __("{0} standard / {1} total ({2} busy, {3} idle)", [
				wh.standard_queue_workers || 0,
				wh.workers_online || 0,
				wh.workers_busy || 0,
				wh.workers_idle || 0,
			])
			: __("Redis Queue unreachable");

		this.$worker_strip.html(`
			<div class="jk-basm-worker-strip">
				<div class="jk-basm-worker-head ${headCls}">
					<div class="jk-basm-worker-title">
						<span class="jk-basm-dot ${this.esc(tone)}"></span>
						<span>${this.esc(__("Background Workers & Scheduler"))}</span>
						${this.badge(wh.status_label || wh.overall_status, tone)}
					</div>
					<div class="jk-basm-worker-summary">${this.esc(wh.summary || "")}</div>
				</div>
				<div class="jk-basm-worker-grid">
					<div class="jk-basm-worker-cell">
						<div class="jk-basm-worker-k">${this.esc(__("RQ Background Workers"))}</div>
						<div class="jk-basm-worker-v">${this.badge(wh.overall_status || "-", tone, true)}</div>
						<div class="jk-basm-worker-sub">${this.esc(workerDetail)}</div>
					</div>
					<div class="jk-basm-worker-cell">
						<div class="jk-basm-worker-k">${this.esc(__("Frappe Scheduler"))}</div>
						<div class="jk-basm-worker-v">${schedBadge}</div>
						<div class="jk-basm-worker-sub">${this.esc(__("Queues"))}: ${queuesHtml}</div>
					</div>
					<div class="jk-basm-worker-cell">
						<div class="jk-basm-worker-k">${this.esc(__("Last Automated LAN Pull"))}</div>
						<div class="jk-basm-worker-v jk-basm-mono">${this.esc(wh.last_poll_run_at || __("No Run Yet"))}</div>
						<div class="jk-basm-worker-sub">${this.esc(__("Cron schedule: every 1 min"))}</div>
					</div>
					<div class="jk-basm-worker-cell">
						<div class="jk-basm-worker-k">${this.esc(__("Last Automated Cloud Sync"))}</div>
						<div class="jk-basm-worker-v jk-basm-mono">${this.esc(wh.last_delivery_run_at || __("No Run Yet"))}</div>
						<div class="jk-basm-worker-sub">${this.esc(__("Cron schedule: every 1 min"))}</div>
					</div>
				</div>
			</div>
		`);
	}

	render_tab_badges() {
		if (!this.overview) return;
		const cs = this.overview.connection_status || {};
		const failed = cs.failed_delivery_count || 0;
		const pending = cs.pending_outbox_count || 0;
		const $badge = this.$root.find(".jk-basm-tab-outbox-badge");
		if (failed > 0) {
			$badge.html(`<span class="jk-basm-tab-count is-red">${this.esc(failed)}</span>`);
		} else if (pending > 0) {
			$badge.html(`<span class="jk-basm-tab-count is-amber">${this.esc(pending)}</span>`);
		} else {
			$badge.html("");
		}
	}

	render_action_bar() {
		const c = this.capabilities || {};
		const btns = [];
		if (c.can_test_cloud_connectivity && this.active_tab === "overview") {
			btns.push(`<button type="button" class="btn btn-default btn-xs" data-op="test-cloud-conn">${this.esc(__("Test Cloud Connectivity"))}</button>`);
		}
		if (c.can_trigger_branch_sync && (this.active_tab === "overview" || this.active_tab === "outbox")) {
			btns.push(`<button type="button" class="btn btn-primary btn-xs" data-op="trigger-branch-sync">${this.esc(__("Run Delivery Cycle Now"))}</button>`);
		}
		if (c.can_retry_outbox && this.active_tab === "outbox") {
			btns.push(`<button type="button" class="btn btn-default btn-xs" data-op="retry-outbox-failed">${this.esc(__("Retry Failed Outbox"))}</button>`);
		}
		this.$action_bar.html(btns.length ? btns.join("") : "");
	}

	render_capacity_meter(dev) {
		const count = dev.device_log_count || 0;
		const cap = dev.device_log_capacity || 0;
		if (cap <= 0) {
			return `<span class="jk-basm-mono">${this.esc(`${count} logs`)}</span>`;
		}
		const pct = dev.capacity_percent !== null && dev.capacity_percent !== undefined ? Number(dev.capacity_percent) : 0;
		const clamped = Math.max(0, Math.min(100, pct));
		const fillCls = dev.capacity_warning || clamped >= 80 ? "is-red" : clamped >= 65 ? "is-amber" : "";
		const pctBadge = dev.capacity_warning
			? this.badge(`${pct}%`, "red")
			: `<span class="jk-basm-mono">${this.esc(`${pct}%`)}</span>`;
		return `
			<div class="jk-basm-meter">
				<div class="jk-basm-meter-label">
					<span>${this.esc(`${count.toLocaleString()}/${cap.toLocaleString()}`)}</span>
					${pctBadge}
				</div>
				<div class="jk-basm-meter-track">
					<div class="jk-basm-meter-fill ${fillCls}" style="width:${clamped}%;"></div>
				</div>
			</div>
		`;
	}

	render_overview_panel() {
		const d = this.overview;
		if (!d) return this.render_empty();
		const cs = d.connection_status || {};
		const ob = d.outbox_summary || {};
		const ds = d.device_summary || {};
		const c = this.capabilities || {};

		const connTone = this.status_tone(cs.cloud_connectivity);
		const pendCount = cs.pending_outbox_count || 0;
		const failCount = cs.failed_delivery_count || 0;

		const kpis = [
			{
				label: __("Cloud Connectivity"),
				value: cs.cloud_connectivity || "-",
				sub: cs.cloud_url || __("Cloud URL not set"),
				tone: connTone,
			},
			{
				label: __("Delivery Mode"),
				value: cs.delivery_mode || "-",
				sub: cs.fallback_to_outbox_on_direct_failure ? __("Fallback to Outbox: Enabled") : __("Fallback to Outbox: Disabled"),
				tone: "blue",
			},
			{
				label: __("Local Devices Online"),
				value: `${ds.online || 0} / ${ds.enabled || 0}`,
				sub: __("Total: {0} · Offline/Stale: {1}", [ds.total || (d.devices || []).length, ds.offline_or_stale || 0]),
				tone: (ds.offline_or_stale || 0) > 0 ? "amber" : (ds.online || 0) > 0 ? "green" : "gray",
			},
			{
				label: __("Last Cloud Sync"),
				value: cs.last_successful_cloud_comm_at || __("Never"),
				sub: __("Last Delivery: {0}", [cs.last_successful_delivery_at || __("Never")]),
				tone: cs.last_successful_cloud_comm_at ? "green" : "gray",
			},
			{
				label: __("Pending Outbox"),
				value: pendCount,
				sub: __("Pending: {0} · Sending: {1} · Retry: {2}", [ob.Pending || 0, ob.Processing || 0, ob.Retry || 0]),
				tone: pendCount > 0 ? "amber" : "green",
			},
			{
				label: __("Failed / Dead Letter"),
				value: failCount,
				sub: __("Failed: {0} · Dead Letter: {1} · Delivered: {2}", [ob.Failed || 0, ob["Dead Letter"] || 0, ob.Delivered || 0]),
				tone: failCount > 0 ? "red" : "green",
			},
		];

		const kpiHtml = `<div class="jk-basm-kpi-grid">${kpis
			.map(
				(k) => `
				<div class="jk-basm-kpi tone-${this.esc(k.tone)}">
					<div class="jk-basm-kpi-label">${this.esc(k.label)}</div>
					<div class="jk-basm-kpi-value">${this.esc(k.value)}</div>
					<div class="jk-basm-kpi-sub">${this.esc(k.sub)}</div>
				</div>`
			)
			.join("")}</div>`;

		const errBox = cs.latest_sync_error
			? `<div class="jk-basm-banner is-danger"><div><strong>${this.esc(__("Latest Sync Error"))}:</strong> ${this.esc(cs.latest_sync_error)}</div></div>`
			: "";

		const devRows = (d.devices || []).length
			? d.devices
					.map((dev) => {
						const capCell = this.render_capacity_meter(dev);
						const clockTxt = dev.last_device_time
							? `${dev.last_device_time}${dev.clock_drift_seconds !== null ? ` (${dev.clock_drift_seconds}s)` : ""}`
							: "-";
						const clockCell = dev.clock_skew_warning
							? this.badge(clockTxt, "amber")
							: `<span class="jk-basm-mono">${this.esc(clockTxt)}</span>`;

						const actions = [
							`<button type="button" class="btn btn-default btn-xs" data-op="view-device-history" data-id="${this.esc(dev.name)}">${this.esc(__("Pull History"))}</button>`,
						];
						if (c.can_refresh_device_status) {
							actions.unshift(
								`<button type="button" class="btn btn-default btn-xs" data-op="refresh-device" data-id="${this.esc(dev.name)}">${this.esc(__("Refresh Status"))}</button>`
							);
						}
						if (c.can_pull_device && dev.enabled) {
							actions.unshift(
								`<button type="button" class="btn btn-primary btn-xs" data-op="pull-device" data-id="${this.esc(dev.name)}">${this.esc(__("Pull Punches Now"))}</button>`
							);
						}
						const errText = dev.last_error || "";
						return `<tr>
							<td>${this.doc_link("Biometric Device", dev.name, dev.device_name)}</td>
							<td class="jk-basm-mono">${this.esc(dev.serial_number)}</td>
							<td>${this.badge(dev.enabled ? __("Enabled") : __("Disabled"), dev.enabled ? "green" : "gray")} ${this.badge(dev.connection_status, this.status_tone(dev.connection_status), true)}</td>
							<td class="jk-basm-mono">${this.esc(dev.last_successful_pull_at || "-")}</td>
							<td class="jk-basm-mono">${this.esc(dev.last_pull_attempt_at || "-")}</td>
							<td>${clockCell}</td>
							<td>${capCell}</td>
							<td class="jk-basm-mono">${this.esc(dev.staged_punch_count)} <span style="color:var(--text-muted);">(${this.esc(dev.total_punches_ingested)} tot)</span></td>
							<td><div class="jk-basm-err-cell ${errText ? "has-err" : ""}" title="${this.esc(errText)}">${this.esc(errText || "-")}</div></td>
							<td style="white-space:nowrap;"><div class="jk-basm-btn-group">${actions.join("")}</div></td>
						</tr>`;
					})
					.join("")
			: `<tr><td colspan="10" style="text-align:center;color:var(--text-muted);padding:24px;">${this.esc(__("No local biometric devices registered for this branch."))}</td></tr>`;

		this.$panel.html(`
			${kpiHtml}
			${errBox}
			<div class="jk-basm-card">
				<div class="jk-basm-card-head">
					<h4 class="jk-basm-card-title">${this.esc(__("Local Branch Biometric Devices"))}</h4>
					<span class="jk-basm-card-meta">${this.esc(__("{0} registered terminal(s)", [(d.devices || []).length]))}</span>
				</div>
				<div class="jk-basm-table-wrap">
					<table class="jk-basm-table">
						<thead><tr>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Serial Number"))}</th>
							<th>${this.esc(__("State / Status"))}</th>
							<th>${this.esc(__("Last Successful Pull"))}</th>
							<th>${this.esc(__("Last Pull Attempt"))}</th>
							<th>${this.esc(__("Device Clock"))}</th>
							<th>${this.esc(__("Flash Capacity"))}</th>
							<th>${this.esc(__("Punches"))}</th>
							<th>${this.esc(__("Last Error"))}</th>
							<th>${this.esc(__("Actions"))}</th>
						</tr></thead>
						<tbody>${devRows}</tbody>
					</table>
				</div>
			</div>
		`);
	}

	load_active_tab() {
		const seq = ++this._tab_seq;
		if (this.active_tab === "outbox") {
			this.render_loading(__("Loading Local Branch Outbox queue..."));
			const pg = this.pagination.outbox;
			frappe.call({
				method: "jahan_kodak.biometric.branch_dashboard_api.get_branch_outbox_records",
				args: {
					status: this.filters.status || null,
					device: this.filters.device || null,
					from_date: this.filters.from_date || null,
					to_date: this.filters.to_date || null,
					punch_uid: this.filters.punch_uid || null,
					limit: pg.limit,
					offset: pg.offset,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_outbox_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load Outbox records.")));
				},
			});
		} else if (this.active_tab === "punches") {
			this.render_loading(__("Loading locally staged punch stream..."));
			const pg = this.pagination.punches;
			frappe.call({
				method: "jahan_kodak.biometric.branch_dashboard_api.get_branch_punch_stream",
				args: {
					device: this.filters.device || null,
					status: this.filters.status || null,
					from_date: this.filters.from_date || null,
					to_date: this.filters.to_date || null,
					punch_uid: this.filters.punch_uid || null,
					limit: pg.limit,
					offset: pg.offset,
				},
				callback: (r) => {
					if (seq !== this._tab_seq) return;
					this.render_punches_panel(r && r.message);
				},
				error: (err) => {
					if (seq !== this._tab_seq) return;
					this.render_error(this.extract_error_message(err, __("Failed to load Punch Stream.")));
				},
			});
		} else if (this.active_tab === "runs") {
			this.render_loading(__("Loading Local Branch run history..."));
			const pg = this.pagination.runs;
			frappe.call({
				method: "jahan_kodak.biometric.branch_dashboard_api.get_branch_run_history",
				args: {
					device: this.filters.device || null,
					run_type: this.filters.run_type || null,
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
					this.render_error(this.extract_error_message(err, __("Failed to load Branch run history.")));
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
			<div class="jk-basm-pager">
				<div>${this.esc(__("Showing {0}-{1} of {2}", [start, end, pg.total]))}</div>
				<div class="jk-basm-btn-group">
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

	render_outbox_panel(data) {
		if (!data || !data.records || !data.records.length) {
			return this.render_empty(__("No Local Branch Outbox records match these filters."));
		}
		const canRetry = Boolean(this.capabilities.can_retry_outbox);
		const rows = data.records
			.map((r) => {
				const retryBtn = canRetry && r.can_retry
					? `<button type="button" class="btn btn-default btn-xs" data-op="retry-outbox-single" data-id="${this.esc(r.event_id)}">${this.esc(__("Retry"))}</button>`
					: "-";
				const errText = r.last_error || "";
				return `<tr>
					<td>${this.doc_link("Attendance Sync Outbox", r.name, r.event_id)}</td>
					<td>${r.device ? this.doc_link("Biometric Device", r.device, r.device) : this.esc(r.device_serial_number || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.punch_time || "-")}</td>
					<td>${this.badge(r.display_status || r.status, this.status_tone(r.display_status || r.status), true)}</td>
					<td class="jk-basm-mono">${this.esc(r.retry_count)}</td>
					<td class="jk-basm-mono">${this.esc(r.next_retry_at || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.event_age_human || "-")}</td>
					<td><div class="jk-basm-err-cell ${errText ? "has-err" : ""}" title="${this.esc(errText)}">${this.esc(errText || "-")}</div></td>
					<td>${retryBtn}</td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			<div class="jk-basm-card">
				<div class="jk-basm-card-head">
					<h4 class="jk-basm-card-title">${this.esc(__("Local Branch Outbox Queue"))}</h4>
					<span class="jk-basm-card-meta">${this.esc(__("{0} total record(s)", [data.total || 0]))}</span>
				</div>
				<div class="jk-basm-table-wrap">
					<table class="jk-basm-table">
						<thead><tr>
							<th>${this.esc(__("Event / Punch UID"))}</th>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Punch Time"))}</th>
							<th>${this.esc(__("Status"))}</th>
							<th>${this.esc(__("Retries"))}</th>
							<th>${this.esc(__("Next Retry"))}</th>
							<th>${this.esc(__("Event Age"))}</th>
							<th>${this.esc(__("Last Error"))}</th>
							<th>${this.esc(__("Action"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
				${this.render_pager("outbox", data.total, data.returned_count)}
			</div>
		`);
	}

	render_punches_panel(data) {
		if (!data || !data.records || !data.records.length) {
			return this.render_empty(__("No locally staged biometric punches found."));
		}
		const rows = data.records
			.map((r) => {
				const dir = (r.inferred_log_type || "").toUpperCase();
				const lbl = r.punch_state_label || `State ${r.punch_state_code}`;
				const stateCell = dir === "IN"
					? this.badge(`IN · ${lbl}`, "green")
					: dir === "OUT"
						? this.badge(`OUT · ${lbl}`, "amber")
						: this.badge(lbl, "gray");
				return `<tr>
					<td>${this.doc_link("Biometric Punch Log", r.name, r.punch_uid)}</td>
					<td>${r.device ? this.doc_link("Biometric Device", r.device, r.device) : this.esc(r.device_serial_number || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.device_user_id || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.employee || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.punch_time || "-")}</td>
					<td title="Code ${this.esc(r.punch_state_code)}">${stateCell}</td>
					<td>${this.badge(r.source_channel || "-", "blue")}</td>
					<td>${this.badge(r.status, this.status_tone(r.status), true)}</td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			<div class="jk-basm-card">
				<div class="jk-basm-card-head">
					<h4 class="jk-basm-card-title">${this.esc(__("Local Branch Punch Stream"))}</h4>
					<span class="jk-basm-card-meta">${this.esc(__("{0} total punch(es)", [data.total || 0]))}</span>
				</div>
				<div class="jk-basm-table-wrap">
					<table class="jk-basm-table">
						<thead><tr>
							<th>${this.esc(__("Punch UID"))}</th>
							<th>${this.esc(__("Device"))}</th>
							<th>${this.esc(__("Employee PIN"))}</th>
							<th>${this.esc(__("Resolved Employee"))}</th>
							<th>${this.esc(__("Punch Time"))}</th>
							<th>${this.esc(__("Punch Type"))}</th>
							<th>${this.esc(__("Source Channel"))}</th>
							<th>${this.esc(__("Delivery Status"))}</th>
						</tr></thead>
						<tbody>${rows}</tbody>
					</table>
				</div>
				${this.render_pager("punches", data.total, data.returned_count)}
			</div>
		`);
	}

	render_runs_panel(data) {
		if (!data || !data.records || !data.records.length) {
			return this.render_empty(__("No Local Branch run history records found."));
		}
		const rows = data.records
			.map((r) => {
				const msgText = r.message || "";
				return `<tr>
					<td>${this.doc_link("Attendance Sync Run Log", r.name, r.run_type)}</td>
					<td>${r.device ? this.doc_link("Biometric Device", r.device, r.device) : "-"}</td>
					<td class="jk-basm-mono">${this.esc(r.started_at || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.ended_at || "-")}</td>
					<td class="jk-basm-mono">${this.esc(r.records_synced || r.records_new)} / ${this.esc(r.records_fetched)}</td>
					<td>${r.records_failed > 0 ? this.badge(r.records_failed, "red") : `<span class="jk-basm-mono">0</span>`}</td>
					<td>${this.badge(r.status, this.status_tone(r.status), true)}</td>
					<td><div class="jk-basm-err-cell ${r.status === "Failed" ? "has-err" : ""}" title="${this.esc(msgText)}">${this.esc(msgText || "-")}</div></td>
				</tr>`;
			})
			.join("");

		this.$panel.html(`
			<div class="jk-basm-card">
				<div class="jk-basm-card-head">
					<h4 class="jk-basm-card-title">${this.esc(__("Local Branch Run History (Pull, Delivery & USB Import)"))}</h4>
					<span class="jk-basm-card-meta">${this.esc(__("{0} total run(s)", [data.total || 0]))}</span>
				</div>
				<div class="jk-basm-table-wrap">
					<table class="jk-basm-table">
						<thead><tr>
							<th>${this.esc(__("Run Type"))}</th>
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
						indicator: msg && (msg.ok === false || msg.status === "Failed") ? "red" : "green",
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

	handle_operation(op, targetId) {
		if (op === "view-device-history" && targetId) {
			this.filters.device = targetId;
			this.filters.run_type = "K40 LAN Pull";
			this.$root.find("[data-filter='device']").val(targetId);
			this.pagination.runs.offset = 0;
			this.switch_tab("runs");
			return;
		}
		if (op === "pull-device" && targetId) {
			if (!this.capabilities.can_pull_device) return;
			this.confirm_and_post(
				__("Pull attendance punches from local device '{0}' into local staging now? (Strictly read-only device protocol; never clears or disables the device.)", [targetId]),
				"jahan_kodak.biometric.branch_dashboard_api.pull_branch_device_now",
				{ device_name: targetId },
				__("Device pull completed.")
			);
		} else if (op === "refresh-device" && targetId) {
			if (!this.capabilities.can_refresh_device_status) return;
			this.confirm_and_post(
				__("Run read-only connectivity and status check on local device '{0}'?", [targetId]),
				"jahan_kodak.biometric.branch_dashboard_api.refresh_branch_device_status",
				{ device_name: targetId },
				__("Device status refreshed.")
			);
		} else if (op === "test-cloud-conn") {
			if (!this.capabilities.can_test_cloud_connectivity) return;
			this.confirm_and_post(
				__("Send signed connectivity ping to Cloud HQ now?"),
				"jahan_kodak.biometric.branch_dashboard_api.test_branch_cloud_connectivity",
				{},
				__("Cloud HQ connectivity check finished.")
			);
		} else if (op === "trigger-branch-sync") {
			if (!this.capabilities.can_trigger_branch_sync) return;
			this.confirm_and_post(
				__("Run one bounded Local Branch delivery and watermark sync cycle to Cloud HQ now?"),
				"jahan_kodak.biometric.branch_dashboard_api.trigger_branch_delivery_now",
				{},
				__("Local Branch delivery cycle completed.")
			);
		} else if (op === "retry-outbox-failed") {
			if (!this.capabilities.can_retry_outbox) return;
			this.confirm_and_post(
				__("Reset eligible Failed Outbox entries for this Local Branch back to Pending?"),
				"jahan_kodak.biometric.branch_dashboard_api.retry_branch_outbox_entries",
				{ include_dead_letter: 0, limit: 50 },
				__("Eligible Failed Outbox entries requeued.")
			);
		} else if (op === "retry-outbox-single" && targetId) {
			if (!this.capabilities.can_retry_outbox) return;
			this.confirm_and_post(
				__("Reset Outbox event '{0}' back to Pending for delivery retry?", [targetId]),
				"jahan_kodak.biometric.branch_dashboard_api.retry_branch_outbox_entries",
				{ event_ids: JSON.stringify([targetId]), include_dead_letter: 1 },
				__("Outbox event requeued.")
			);
		}
	}
}
