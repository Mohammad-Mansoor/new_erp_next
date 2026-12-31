/* Copyright (c) 2026, Jahan Kodak and contributors
 * Complete Backup Vault — Desk Page Controller.
 * Accessible only to logged-in Desk users via Awesome Search; protected by a
 * server-verified static vault password & HttpOnly session cookie.
 */

frappe.pages["complete-backup-vault"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Complete Backup Vault"),
		single_column: true,
	});
	wrapper.backup_vault = new CompleteBackupVaultController(page);
};

frappe.pages["complete-backup-vault"].on_page_show = function (wrapper) {
	if (wrapper.backup_vault) {
		wrapper.backup_vault.on_show();
	}
};

frappe.pages["complete-backup-vault"].on_page_hide = function (wrapper) {
	if (wrapper.backup_vault) {
		wrapper.backup_vault.stop_timers();
	}
};

class CompleteBackupVaultController {
	constructor(page) {
		this.page = page;
		this.$root = $('<div class="jk-bv-shell"></div>').appendTo(page.body);
		this.state = {
			site: "",
			desk_user: "",
			initialized: false,
			can_initialize: false,
			unlocked: false,
			expires_in_seconds: 0,
			lockout_remaining_seconds: 0,
			max_failed_attempts: 5,
			lockout_minutes: 15,
		};
		this.dashboard = null;
		this.audit_expanded = false;
		this.modal_open = false;
		this._session_timer = null;
		this._poll_timer = null;
		this._busy = false;
		this._include_site_config = true;
		this._include_config_initialized = false;

		this.bind_route_cleanup();
		this.load_state();
	}

	esc(val) {
		if (val === null || val === undefined) return "";
		return frappe.utils.escape_html(String(val));
	}

	bind_route_cleanup() {
		frappe.router.on("change", () => {
			if (frappe.get_route_str() !== "complete-backup-vault") {
				this.stop_timers();
			}
		});
	}

	on_show() {
		this.load_state();
	}

	stop_timers() {
		if (this._session_timer) {
			clearInterval(this._session_timer);
			this._session_timer = null;
		}
		if (this._poll_timer) {
			clearInterval(this._poll_timer);
			this._poll_timer = null;
		}
	}

	extract_error_message(json, fallback) {
		try {
			if (json && json._server_messages) {
				const parsed = JSON.parse(json._server_messages);
				if (Array.isArray(parsed) && parsed.length) {
					const first = typeof parsed[0] === "string" ? JSON.parse(parsed[0]) : parsed[0];
					if (first && first.message) {
						return $("<div>").html(first.message).text();
					}
				}
			}
			if (json && json.message && typeof json.message === "string") {
				return json.message;
			}
			if (json && json.exception && typeof json.exception === "string") {
				return json.exception.split(":").slice(-1)[0].trim();
			}
		} catch (e) {
			// Fall through to default message
		}
		return fallback || __("Request failed. Please try again.");
	}

	async call_api(method, args, opts = {}) {
		const httpMethod = (opts.http_method || "POST").toUpperCase();
		let url = `/api/method/jahan_kodak.api.backup_vault.${method}`;
		const headers = {
			Accept: "application/json",
			"X-Frappe-CSRF-Token": frappe.csrf_token,
		};
		const fetchOpts = {
			method: httpMethod,
			credentials: "same-origin",
			headers,
		};

		if (httpMethod === "GET") {
			const qs = new URLSearchParams(args || {}).toString();
			if (qs) url += `?${qs}`;
		} else {
			headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8";
			const params = new URLSearchParams();
			Object.entries(args || {}).forEach(([k, v]) => {
				if (v !== undefined && v !== null) {
					params.append(k, String(v));
				}
			});
			fetchOpts.body = params.toString();
		}

		let resp;
		try {
			resp = await fetch(url, fetchOpts);
		} catch (networkErr) {
			throw { status: 0, message: __("Network error while contacting server.") };
		}

		let data = null;
		try {
			data = await resp.json();
		} catch (parseErr) {
			data = null;
		}

		if (!resp.ok) {
			if (resp.status === 401 && frappe.app && frappe.app.handle_session_expired) {
				frappe.app.handle_session_expired();
			}
			throw {
				status: resp.status,
				message: this.extract_error_message(data, opts.fallback_error),
				data,
			};
		}

		return data ? data.message : null;
	}

	async load_state() {
		this.stop_timers();
		this.render_loading();
		try {
			const res = await this.call_api("get_vault_state", {}, { http_method: "GET" });
			this.state = Object.assign(this.state, res || {});
			if (this.state.unlocked) {
				await this.load_dashboard();
			} else {
				this.dashboard = null;
				this.render_gate();
			}
		} catch (err) {
			this.render_fatal_error(err.message);
		}
	}

	async load_dashboard() {
		try {
			const data = await this.call_api("get_dashboard_data", {}, { http_method: "GET" });
			this.dashboard = data;
			this.state.unlocked = true;
			this.state.expires_in_seconds = data.expires_in_seconds || 0;
			if (!this._include_config_initialized && data.config) {
				this._include_site_config = Boolean(data.config.default_include_site_config);
				this._include_config_initialized = true;
			}
			this.render_dashboard();
			this.start_session_countdown();
			this.sync_backup_polling();
		} catch (err) {
			if (err.status === 403) {
				this.handle_session_expired(err.message);
			} else {
				this.render_fatal_error(err.message);
			}
		}
	}

	handle_session_expired(msg) {
		this.stop_timers();
		this.state.unlocked = false;
		this.state.expires_in_seconds = 0;
		this.dashboard = null;
		this.modal_open = false;
		this.render_gate(msg || __("Your Backup Vault session expired. Please unlock again."));
	}

	start_session_countdown() {
		if (this._session_timer) {
			clearInterval(this._session_timer);
		}
		this._session_timer = setInterval(() => {
			if (!this.state.unlocked) {
				clearInterval(this._session_timer);
				this._session_timer = null;
				return;
			}
			if (this.state.expires_in_seconds > 0) {
				this.state.expires_in_seconds -= 1;
				const el = this.$root.find("#jk-bv-session-timer");
				if (el.length) {
					el.text(this.format_mmss(this.state.expires_in_seconds));
				}
			} else {
				this.handle_session_expired(__("Backup Vault locked automatically after session timeout."));
			}
		}, 1000);
	}

	sync_backup_polling() {
		const job = this.dashboard && this.dashboard.active_job;
		const isRunning = job && (job.status === "queued" || job.status === "running");

		if (isRunning && !this._poll_timer) {
			this._poll_timer = setInterval(() => this.poll_backup_status(), 2000);
		} else if (!isRunning && this._poll_timer) {
			clearInterval(this._poll_timer);
			this._poll_timer = null;
		}
	}

	async poll_backup_status() {
		if (!this.state.unlocked) {
			this.stop_timers();
			return;
		}
		try {
			const res = await this.call_api("get_backup_status", {}, { http_method: "GET" });
			if (!res) return;
			this.state.expires_in_seconds = res.expires_in_seconds || this.state.expires_in_seconds;
			const prevStatus = this.dashboard && this.dashboard.active_job ? this.dashboard.active_job.status : null;
			if (this.dashboard) {
				this.dashboard.active_job = res.job;
			}
			const newStatus = res.job ? res.job.status : null;
			if (newStatus === "completed" || newStatus === "failed") {
				if (this._poll_timer) {
					clearInterval(this._poll_timer);
					this._poll_timer = null;
				}
				if (prevStatus !== newStatus) {
					if (newStatus === "completed") {
						frappe.show_alert({
							message: __("Complete backup bundle is ready for download."),
							indicator: "green",
						});
					} else {
						frappe.show_alert({
							message: res.job.error || __("Complete backup failed."),
							indicator: "red",
						});
					}
					await this.load_dashboard();
					return;
				}
			}
			this.render_progress_drawer();
			this.update_backup_button_state();
		} catch (err) {
			if (err.status === 403) {
				this.handle_session_expired(err.message);
			}
		}
	}

	format_mmss(totalSeconds) {
		const s = Math.max(0, parseInt(totalSeconds || 0, 10));
		const mins = String(Math.floor(s / 60)).padStart(2, "0");
		const secs = String(s % 60).padStart(2, "0");
		return `${mins}:${secs}`;
	}

	eye_svg() {
		return `<svg width="16" height="16" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
			<path stroke-linecap="round" stroke-linejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
			<path stroke-linecap="round" stroke-linejoin="round" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z" />
		</svg>`;
	}

	shield_svg() {
		return `<svg width="24" height="24" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8">
			<path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75m-3-7.036A11.959 11.959 0 013.598 6 11.99 11.99 0 003 9.749c0 5.592 3.824 10.29 9 11.623 5.176-1.332 9-6.03 9-11.622 0-1.31-.21-2.571-.598-3.751h-.152c-3.196 0-6.1-1.248-8.25-3.285z" />
		</svg>`;
	}

	download_svg() {
		return `<svg width="15" height="15" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
			<path stroke-linecap="round" stroke-linejoin="round" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
		</svg>`;
	}

	lock_svg() {
		return `<svg width="15" height="15" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
			<path stroke-linecap="round" stroke-linejoin="round" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z" />
		</svg>`;
	}

	key_svg() {
		return `<svg width="15" height="15" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
			<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 5.25a3 3 0 013 3m3 0a6 6 0 01-7.029 5.912c-.563-.097-1.159.026-1.563.43L10.5 17.25H8.25v2.25H6v2.25H2.25v-2.818c0-.597.237-1.17.659-1.591l6.499-6.499c.404-.404.527-1 .43-1.563A6 6 0 1121.75 8.25z" />
		</svg>`;
	}

	trash_svg() {
		return `<svg width="15" height="15" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
			<path stroke-linecap="round" stroke-linejoin="round" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16" />
		</svg>`;
	}

	check_svg() {
		return `<svg width="14" height="14" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.4">
			<path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
		</svg>`;
	}

	render_loading() {
		this.$root.html(`
			<div class="jk-bv-narrow">
				<div class="jk-bv-card" style="padding: 36px 24px; text-align: center; color: var(--bv-muted); font-size: 13px;">
					${__("Loading Complete Backup Vault…")}
				</div>
			</div>
		`);
	}

	render_fatal_error(msg) {
		this.$root.html(`
			<div class="jk-bv-narrow">
				<div class="jk-bv-card" style="padding: 24px;">
					<div class="jk-bv-alert jk-bv-alert-red">${this.esc(msg)}</div>
					<div style="margin-top: 14px; text-align: right;">
						<button type="button" class="jk-bv-btn jk-bv-btn-secondary jk-bv-btn-sm" id="jk-bv-retry-btn">
							${__("Retry")}
						</button>
					</div>
				</div>
			</div>
		`);
		this.$root.find("#jk-bv-retry-btn").on("click", () => this.load_state());
	}

	render_gate(bannerMessage) {
		const site = this.esc(this.state.site || window.location.hostname);

		if (!this.state.initialized) {
			this.render_initial_setup_gate(site, bannerMessage);
			return;
		}

		const lockoutSec = this.state.lockout_remaining_seconds || 0;
		const lockoutBanner =
			lockoutSec > 0
				? `<div class="jk-bv-alert jk-bv-alert-red" id="jk-bv-gate-error">
						${this.esc(
							__("Too many failed attempts. Unlock is locked for approximately {0} minute(s).", [
								Math.max(1, Math.ceil(lockoutSec / 60)),
							])
						)}
					</div>`
				: bannerMessage
				? `<div class="jk-bv-alert jk-bv-alert-amber" id="jk-bv-gate-error">${this.esc(bannerMessage)}</div>`
				: `<div class="jk-bv-alert jk-bv-alert-red hidden" id="jk-bv-gate-error"></div>`;

		this.$root.html(`
			<div class="jk-bv-narrow">
				<div class="jk-bv-card">
					<div class="jk-bv-gate-head">
						<div class="jk-bv-shield-badge">${this.shield_svg()}</div>
						<h1 class="jk-bv-gate-title">${__("Complete Backup Vault")}</h1>
						<p class="jk-bv-gate-sub">
							${__("Enter the static vault access password to create and download complete site backups.")}
						</p>
						<div class="jk-bv-site-pill">
							<span class="jk-bv-dot jk-bv-dot-green"></span>
							<span>${__("Site")}: <strong style="color: var(--bv-ink);">${site}</strong></span>
						</div>
					</div>

					<form class="jk-bv-gate-form" id="jk-bv-unlock-form">
						<div class="jk-bv-field">
							<label for="jk-bv-unlock-pwd">${__("Vault Access Password")}</label>
							<div class="jk-bv-input-wrap">
								<input
									id="jk-bv-unlock-pwd"
									type="password"
									class="jk-bv-input"
									autocomplete="off"
									placeholder="${__("Enter static vault password")}"
									${lockoutSec > 0 ? "disabled" : ""}
								/>
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-unlock-pwd" title="${__("Show / hide password")}">
									${this.eye_svg()}
								</button>
							</div>
						</div>

						${lockoutBanner}

						<button type="submit" class="jk-bv-btn jk-bv-btn-primary" id="jk-bv-unlock-submit" ${lockoutSec > 0 ? "disabled" : ""}>
							${this.lock_svg()}
							<span>${__("Unlock Backup Vault")}</span>
						</button>
					</form>

					<div class="jk-bv-gate-footer">
						<span>${__("Separate static vault password")}</span>
						<span>${this.esc(
							__("{0} attempts max · {1}m lockout", [
								this.state.max_failed_attempts || 5,
								this.state.lockout_minutes || 15,
							])
						)}</span>
					</div>
				</div>
			</div>
		`);

		this.bind_eye_toggles();
		const $input = this.$root.find("#jk-bv-unlock-pwd");
		if (lockoutSec <= 0) {
			setTimeout(() => $input.focus(), 40);
		}

		this.$root.find("#jk-bv-unlock-form").on("submit", async (e) => {
			e.preventDefault();
			if (this._busy) return;
			const pwd = $input.val() || "";
			const $err = this.$root.find("#jk-bv-gate-error");
			const $btn = this.$root.find("#jk-bv-unlock-submit");

			if (!pwd) {
				$err.removeClass("hidden jk-bv-alert-amber").addClass("jk-bv-alert-red").text(__("Please enter the vault password."));
				return;
			}

			this._busy = true;
			$btn.prop("disabled", true);
			$err.addClass("hidden");
			try {
				await this.call_api("unlock_vault", { password: pwd });
				$input.val("");
				frappe.show_alert({ message: __("Backup Vault unlocked."), indicator: "green" });
				await this.load_dashboard();
			} catch (err) {
				$err.removeClass("hidden jk-bv-alert-amber").addClass("jk-bv-alert-red").text(err.message);
				$input.select().focus();
			} finally {
				this._busy = false;
				$btn.prop("disabled", false);
			}
		});
	}

	render_initial_setup_gate(site, bannerMessage) {
		if (!this.state.can_initialize) {
			this.$root.html(`
				<div class="jk-bv-narrow">
					<div class="jk-bv-card">
						<div class="jk-bv-gate-head">
							<div class="jk-bv-shield-badge">${this.shield_svg()}</div>
							<h1 class="jk-bv-gate-title">${__("Complete Backup Vault")}</h1>
							<p class="jk-bv-gate-sub">
								${__("This vault has not been initialized yet. Ask a System Manager or Administrator to set the initial static vault password.")}
							</p>
							<div class="jk-bv-site-pill">
								<span class="jk-bv-dot jk-bv-dot-amber"></span>
								<span>${__("Site")}: <strong style="color: var(--bv-ink);">${site}</strong></span>
							</div>
						</div>
					</div>
				</div>
			`);
			return;
		}

		this.$root.html(`
			<div class="jk-bv-narrow">
				<div class="jk-bv-card">
					<div class="jk-bv-gate-head">
						<div class="jk-bv-shield-badge">${this.shield_svg()}</div>
						<h1 class="jk-bv-gate-title">${__("Initialize Backup Vault")}</h1>
						<p class="jk-bv-gate-sub">
							${__("First-time setup: create the static password that unlocks this page for authorized operators.")}
						</p>
						<div class="jk-bv-site-pill">
							<span class="jk-bv-dot jk-bv-dot-amber"></span>
							<span>${__("Site")}: <strong style="color: var(--bv-ink);">${site}</strong></span>
						</div>
					</div>

					<form class="jk-bv-gate-form" id="jk-bv-init-form">
						${bannerMessage ? `<div class="jk-bv-alert jk-bv-alert-amber">${this.esc(bannerMessage)}</div>` : ""}

						<div class="jk-bv-field">
							<label for="jk-bv-init-pwd">${__("New Static Vault Password (min 12 characters)")}</label>
							<div class="jk-bv-input-wrap">
								<input id="jk-bv-init-pwd" type="password" class="jk-bv-input" autocomplete="new-password" placeholder="${__("Create a strong vault password")}" />
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-init-pwd">${this.eye_svg()}</button>
							</div>
							<div class="jk-bv-strength">
								<div class="jk-bv-strength-track"><div class="jk-bv-strength-fill" id="jk-bv-init-strength-bar" style="width:0%"></div></div>
								<span class="jk-bv-strength-label" id="jk-bv-init-strength-lbl">${__("Empty")}</span>
							</div>
						</div>

						<div class="jk-bv-field">
							<label for="jk-bv-init-confirm">${__("Confirm Static Vault Password")}</label>
							<div class="jk-bv-input-wrap">
								<input id="jk-bv-init-confirm" type="password" class="jk-bv-input" autocomplete="new-password" placeholder="${__("Re-enter vault password")}" />
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-init-confirm">${this.eye_svg()}</button>
							</div>
						</div>

						<div class="jk-bv-alert jk-bv-alert-red hidden" id="jk-bv-init-error"></div>

						<button type="submit" class="jk-bv-btn jk-bv-btn-primary" id="jk-bv-init-submit">
							${this.key_svg()}
							<span>${__("Set Initial Password & Unlock")}</span>
						</button>
					</form>

					<div class="jk-bv-gate-footer">
						<span>${__("Stored salted & hashed — never plaintext")}</span>
						<span>${__("Changeable from UI anytime")}</span>
					</div>
				</div>
			</div>
		`);

		this.bind_eye_toggles();
		this.$root.find("#jk-bv-init-pwd").on("input", (e) => {
			this.update_strength_meter(e.target.value, "#jk-bv-init-strength-bar", "#jk-bv-init-strength-lbl");
		});

		this.$root.find("#jk-bv-init-form").on("submit", async (e) => {
			e.preventDefault();
			if (this._busy) return;
			const pwd = this.$root.find("#jk-bv-init-pwd").val() || "";
			const confirm = this.$root.find("#jk-bv-init-confirm").val() || "";
			const $err = this.$root.find("#jk-bv-init-error");
			const $btn = this.$root.find("#jk-bv-init-submit");

			if (pwd.length < 12) {
				$err.removeClass("hidden").text(__("Vault password must be at least 12 characters long."));
				return;
			}
			if (pwd !== confirm) {
				$err.removeClass("hidden").text(__("Password and confirmation do not match."));
				return;
			}

			this._busy = true;
			$btn.prop("disabled", true);
			$err.addClass("hidden");
			try {
				await this.call_api("initialize_password", { new_password: pwd, confirm_password: confirm });
				frappe.show_alert({ message: __("Initial vault password set."), indicator: "green" });
				await this.load_dashboard();
			} catch (err) {
				$err.removeClass("hidden").text(err.message);
			} finally {
				this._busy = false;
				$btn.prop("disabled", false);
			}
		});
	}

	render_dashboard() {
		const data = this.dashboard;
		if (!data) return;

		const fp = data.footprint || {};
		const cfg = data.config || {};
		const backups = data.backups || [];
		const logs = data.audit_logs || [];
		const latest = backups.length ? backups[0] : null;
		const site = this.esc(data.site || this.state.site);
		const diskBadge = fp.disk_healthy
			? `<span style="font-size:12px; font-weight:600; color:var(--bv-emerald);">${__("Healthy")}</span>`
			: `<span style="font-size:12px; font-weight:600; color:var(--bv-red);">${__("Low Space")}</span>`;

		this.$root.html(`
			<div class="jk-bv-container jk-bv-stack">
				<!-- Masthead -->
				<div class="jk-bv-card jk-bv-masthead">
					<div class="jk-bv-masthead-left">
						<div class="jk-bv-shield-badge" style="margin-bottom:0; width:42px; height:42px;">
							${this.shield_svg()}
						</div>
						<div>
							<h1 class="jk-bv-masthead-title">
								<span>${__("Complete Site Backup Vault")}</span>
								<span class="jk-bv-badge jk-bv-badge-green">
									<span class="jk-bv-dot jk-bv-dot-green"></span>
									${site}
								</span>
							</h1>
							<p class="jk-bv-masthead-sub">
								${__("Equivalent to")} <code class="jk-bv-code-inline jk-bv-mono">bench --site ${site} backup --with-files</code> ${__("packaged into one single downloadable .tar file.")}
							</p>
						</div>
					</div>

					<div class="jk-bv-masthead-actions">
						<span class="jk-bv-badge jk-bv-tabular">
							${__("Session")}: <strong id="jk-bv-session-timer" style="color:var(--bv-ink);">${this.format_mmss(this.state.expires_in_seconds)}</strong>
						</span>
						<button type="button" class="jk-bv-btn jk-bv-btn-secondary jk-bv-btn-sm" id="jk-bv-open-pwd-btn">
							${this.key_svg()}
							<span>${__("Change Password")}</span>
						</button>
						<button type="button" class="jk-bv-btn jk-bv-btn-danger-soft jk-bv-btn-sm" id="jk-bv-lock-btn">
							${this.lock_svg()}
							<span>${__("Lock Vault")}</span>
						</button>
					</div>
				</div>

				<!-- KPI Strip -->
				<div class="jk-bv-kpi-grid">
					<div class="jk-bv-kpi">
						<div class="jk-bv-kpi-label">${__("Estimated Full Size")}</div>
						<div class="jk-bv-kpi-value jk-bv-tabular">~${this.esc(fp.estimated_bundle_display || "0 B")}</div>
						<div class="jk-bv-kpi-sub jk-bv-tabular">DB ${this.esc(fp.database_display || "0 B")} · Files ${this.esc(fp.files_total_display || "0 B")}</div>
					</div>
					<div class="jk-bv-kpi">
						<div class="jk-bv-kpi-label">${__("Server Disk Free")}</div>
						<div class="jk-bv-kpi-value jk-bv-tabular">${this.esc(fp.disk_free_display || "0 B")} ${diskBadge}</div>
						<div class="jk-bv-kpi-sub jk-bv-tabular">${__("Min recommended")}: ${this.esc(fp.required_free_display || "512 MB")}</div>
					</div>
					<div class="jk-bv-kpi">
						<div class="jk-bv-kpi-label">${__("Stored Bundles")}</div>
						<div class="jk-bv-kpi-value jk-bv-tabular">${backups.length} / ${cfg.retention_count || 3}</div>
						<div class="jk-bv-kpi-sub">${this.esc(__("Auto-retains latest {0} bundles", [cfg.retention_count || 3]))}</div>
					</div>
					<div class="jk-bv-kpi">
						<div class="jk-bv-kpi-label">${__("Last Complete Backup")}</div>
						<div class="jk-bv-kpi-value jk-bv-tabular" style="font-size:17px;">${latest ? this.esc(latest.created_display) : __("None yet")}</div>
						<div class="jk-bv-kpi-sub">${latest ? this.esc(`${latest.size_display} · Ready`) : __("Run your first backup below")}</div>
					</div>
				</div>

				<!-- Primary Action Card -->
				<div class="jk-bv-card jk-bv-card-body">
					<div class="jk-bv-action-row">
						<div class="jk-bv-action-info">
							<h2>${__("Generate New Complete Backup Bundle")}</h2>
							<p>
								${__("Runs asynchronously in the background")} (<code class="jk-bv-code-inline jk-bv-mono">long</code> ${__("queue) and packages the full database dump plus public and private files into a single")} <code class="jk-bv-code-inline jk-bv-mono">.tar</code> ${__("archive ready for")} <code class="jk-bv-code-inline jk-bv-mono">bench restore</code>.
							</p>
							<div class="jk-bv-pills">
								<span class="jk-bv-pill"><span style="color:var(--bv-emerald); display:inline-flex;">${this.check_svg()}</span> MariaDB Dump (.sql.gz)</span>
								<span class="jk-bv-pill"><span style="color:var(--bv-emerald); display:inline-flex;">${this.check_svg()}</span> Public Files (.tgz)</span>
								<span class="jk-bv-pill"><span style="color:var(--bv-emerald); display:inline-flex;">${this.check_svg()}</span> Private Files (.tgz)</span>
								<span class="jk-bv-pill"><span style="color:var(--bv-emerald); display:inline-flex;">${this.check_svg()}</span> RESTORE_README.txt</span>
							</div>
							<label class="jk-bv-toggle-row">
								<input type="checkbox" id="jk-bv-include-config" ${this._include_site_config ? "checked" : ""} />
								<span style="font-weight:600; color:var(--bv-ink);">${__("Include")} <code class="jk-bv-code-inline jk-bv-mono">site_config_backup.json</code></span>
								<span class="jk-bv-badge jk-bv-badge-amber">${__("Contains DB & encryption keys")}</span>
							</label>
						</div>

						<div class="jk-bv-cta-col">
							<button type="button" class="jk-bv-btn jk-bv-btn-primary" id="jk-bv-start-backup-btn">
								${this.download_svg()}
								<span id="jk-bv-start-backup-label">${__("Take Complete Backup Now")}</span>
							</button>
							<span style="font-size:12px; color:var(--bv-muted);">
								${__("Single-file")} <code class="jk-bv-mono">.tar</code> ${__("download once ready")}
							</span>
						</div>
					</div>

					${!fp.disk_healthy ? `<div class="jk-bv-alert jk-bv-alert-red" style="margin-top:14px;">${this.esc(__("Server free disk space ({0}) is below the recommended safety threshold ({1}). Free disk space or delete older backups before starting.", [fp.disk_free_display, fp.required_free_display]))}</div>` : ""}

					<div id="jk-bv-progress-container"></div>
				</div>

				<!-- Available Backups -->
				<div class="jk-bv-card">
					<div class="jk-bv-card-header">
						<div>
							<h2 style="margin:0; font-size:15px; font-weight:600; color:var(--bv-ink);">${__("Available Complete Backups")}</h2>
							<div style="margin-top:3px; font-size:12px; color:var(--bv-muted);">
								${__("Streamed directly from disk with browser download progress and resume support.")}
							</div>
						</div>
						<button type="button" class="jk-bv-btn jk-bv-btn-secondary jk-bv-btn-sm" id="jk-bv-refresh-btn">
							${__("Refresh")}
						</button>
					</div>
					<div class="jk-bv-list" id="jk-bv-backup-list">
						${this.render_backup_rows_html(backups)}
					</div>
				</div>

				<!-- Audit Log -->
				<div class="jk-bv-card" style="overflow:hidden;">
					<button type="button" class="jk-bv-audit-toggle" id="jk-bv-audit-toggle">
						<span style="display:inline-flex; align-items:center; gap:8px;">
							<span>${__("Recent Security & Download Audit Log")}</span>
							<span class="jk-bv-badge jk-bv-tabular">${logs.length}</span>
						</span>
						<span id="jk-bv-audit-caret">${this.audit_expanded ? "▲" : "▼"}</span>
					</button>
					<div id="jk-bv-audit-body" class="${this.audit_expanded ? "" : "hidden"}">
						${this.render_audit_rows_html(logs)}
					</div>
				</div>
			</div>
			<div id="jk-bv-modal-host"></div>
		`);

		this.bind_dashboard_events();
		this.render_progress_drawer();
		this.update_backup_button_state();

		if (this.modal_open) {
			this.render_change_password_modal();
		}
	}

	render_backup_rows_html(backups) {
		if (!backups.length) {
			return `<div class="jk-bv-empty">${__("No complete backup bundles stored yet. Click")} <strong>${__("Take Complete Backup Now")}</strong> ${__("above to generate one.")}</div>`;
		}

		return backups
			.map((b, idx) => {
				const downloadUrl = `/api/method/jahan_kodak.api.backup_vault.download_backup?filename=${encodeURIComponent(b.filename)}`;
				const newestBadge = idx === 0 ? `<span class="jk-bv-badge jk-bv-badge-green">${__("Latest")}</span>` : "";
				const configChip = b.includes_site_config
					? `<span class="jk-bv-chip jk-bv-chip-amber">Site Config</span>`
					: "";
				const encChip = b.encrypted
					? `<span class="jk-bv-chip jk-bv-chip-amber">GPG Encrypted</span>`
					: "";

				return `
					<div class="jk-bv-item">
						<div class="jk-bv-item-main">
							<div class="jk-bv-item-name jk-bv-mono">
								<span>${this.esc(b.filename)}</span>
								${newestBadge}
							</div>
							<div class="jk-bv-item-meta">
								<span class="jk-bv-tabular">${this.esc(b.created_display)}</span>
								<span>·</span>
								<strong class="jk-bv-tabular" style="color:var(--bv-ink);">${this.esc(b.size_display)}</strong>
								<span>·</span>
								<span class="jk-bv-chip">DB</span>
								<span class="jk-bv-chip">Public Files</span>
								<span class="jk-bv-chip">Private Files</span>
								${configChip}
								${encChip}
							</div>
						</div>
						<div class="jk-bv-item-actions">
							<a class="jk-bv-btn jk-bv-btn-primary jk-bv-btn-sm jk-bv-download-link" href="${this.esc(downloadUrl)}">
								${this.download_svg()}
								<span>${__("Download (.tar)")}</span>
							</a>
							<button type="button" class="jk-bv-btn-icon jk-bv-delete-btn" data-filename="${this.esc(b.filename)}" title="${__("Delete backup from server")}">
								${this.trash_svg()}
							</button>
						</div>
					</div>
				`;
			})
			.join("");
	}

	render_audit_rows_html(logs) {
		if (!logs.length) {
			return `<div class="jk-bv-empty" style="padding:20px;">${__("No audit events recorded yet.")}</div>`;
		}

		const dotClass = (status) => {
			if (status === "Success") return "jk-bv-dot-green";
			if (status === "Warning") return "jk-bv-dot-amber";
			if (status === "Error") return "jk-bv-dot-red";
			return "jk-bv-dot-blue";
		};

		return logs
			.map(
				(l) => `
				<div class="jk-bv-audit-row">
					<div class="jk-bv-audit-left">
						<span class="jk-bv-dot ${dotClass(l.status)}"></span>
						<strong style="color:var(--bv-ink); white-space:nowrap;">${this.esc(l.action)}</strong>
						<span style="color:var(--bv-muted); overflow:hidden; text-overflow:ellipsis;">— ${this.esc(l.details)}</span>
					</div>
					<div class="jk-bv-audit-right jk-bv-tabular">
						<span>${this.esc(l.desk_user)}</span>
						<span class="jk-bv-mono">${this.esc(l.ip_address)}</span>
						<span>${this.esc(l.event_time)}</span>
					</div>
				</div>
			`
			)
			.join("");
	}

	render_progress_drawer() {
		const $container = this.$root.find("#jk-bv-progress-container");
		if (!$container.length) return;
		const job = this.dashboard && this.dashboard.active_job;
		if (!job) {
			$container.empty();
			return;
		}

		const stageOrder = ["preflight", "database", "config", "files", "bundle"];
		const stepDefs = [
			{ key: "preflight", label: __("1. Disk Check") },
			{ key: "database", label: __("2. DB Dump") },
			{ key: "config", label: __("3. Site Config") },
			{ key: "files", label: __("4. Files (.tgz)") },
			{ key: "bundle", label: __("5. Single .tar") },
		];

		const currentStage = job.stage === "encrypt" ? "files" : job.stage;
		const activeIndex = stageOrder.indexOf(currentStage);
		const isDone = job.status === "completed";
		const isFailed = job.status === "failed";
		const pct = isDone ? 100 : Math.min(100, Math.max(0, parseInt(job.percent || 0, 10)));

		const stepsHtml = stepDefs
			.map((step, idx) => {
				let cls = "";
				let icon = `<span class="jk-bv-dot" style="background: var(--bv-muted); opacity:0.45;"></span>`;
				if (isDone || (activeIndex > idx && !isFailed)) {
					cls = "is-done";
					icon = this.check_svg();
				} else if (!isFailed && activeIndex === idx) {
					cls = "is-active";
					icon = `<span class="jk-bv-dot jk-bv-dot-blue"></span>`;
				}
				return `<div class="jk-bv-step ${cls}">${icon}<span>${this.esc(step.label)}</span></div>`;
			})
			.join("");

		let extraHtml = "";
		if (isDone && job.filename) {
			const dlUrl = `/api/method/jahan_kodak.api.backup_vault.download_backup?filename=${encodeURIComponent(job.filename)}`;
			extraHtml = `
				<div class="jk-bv-ready-bar">
					<div style="font-size:13px; font-weight:600; color:var(--bv-emerald); display:flex; align-items:center; gap:8px;">
						${this.check_svg()}
						<span class="jk-bv-mono">${this.esc(job.filename)}</span>
						<span class="jk-bv-tabular">(${this.esc(job.size_display)})</span>
					</div>
					<a class="jk-bv-btn jk-bv-btn-emerald jk-bv-btn-sm" href="${this.esc(dlUrl)}">
						${this.download_svg()}
						<span>${__("Download Complete Backup")}</span>
					</a>
				</div>
			`;
		} else if (isFailed) {
			extraHtml = `
				<div class="jk-bv-alert jk-bv-alert-red" style="margin-top:12px;">
					${this.esc(job.error || __("Backup failed. Check ERPNext Error Log for details."))}
				</div>
			`;
		}

		const dotClass = isDone ? "jk-bv-dot-green" : isFailed ? "jk-bv-dot-red" : "jk-bv-dot-blue";
		const fillClass = isDone ? "is-done" : isFailed ? "is-failed" : "";

		$container.html(`
			<div class="jk-bv-progress-wrap">
				<div class="jk-bv-progress-head">
					<span style="display:inline-flex; align-items:center; gap:8px;">
						<span class="jk-bv-dot ${dotClass}"></span>
						<span>${this.esc(job.stage_label || __("Running complete backup…"))}</span>
					</span>
					<span class="jk-bv-tabular">${pct}%</span>
				</div>
				<div class="jk-bv-progress-track">
					<div class="jk-bv-progress-fill ${fillClass}" style="width:${pct}%;"></div>
				</div>
				<div class="jk-bv-steps">${stepsHtml}</div>
				${extraHtml}
			</div>
		`);
	}

	update_backup_button_state() {
		const $btn = this.$root.find("#jk-bv-start-backup-btn");
		const $lbl = this.$root.find("#jk-bv-start-backup-label");
		if (!$btn.length) return;
		const job = this.dashboard && this.dashboard.active_job;
		const fp = this.dashboard && this.dashboard.footprint;
		const running = Boolean(job && (job.status === "queued" || job.status === "running"));
		const diskBad = Boolean(fp && fp.disk_healthy === false);

		$btn.prop("disabled", running || diskBad);
		$lbl.text(running ? __("Backup in Progress…") : __("Take Complete Backup Now"));
	}

	bind_dashboard_events() {
		this.$root.find("#jk-bv-include-config").on("change", (e) => {
			this._include_site_config = Boolean(e.target.checked);
		});

		this.$root.find("#jk-bv-start-backup-btn").on("click", async () => {
			if (this._busy) return;
			this._busy = true;
			const $btn = this.$root.find("#jk-bv-start-backup-btn");
			$btn.prop("disabled", true);
			try {
				const res = await this.call_api("start_backup", {
					include_site_config: this._include_site_config ? 1 : 0,
				});
				if (this.dashboard && res && res.job) {
					this.dashboard.active_job = res.job;
				}
				this.render_progress_drawer();
				this.update_backup_button_state();
				this.sync_backup_polling();
				frappe.show_alert({
					message: __("Complete backup job started in background worker."),
					indicator: "blue",
				});
			} catch (err) {
				if (err.status === 403) {
					this.handle_session_expired(err.message);
				} else {
					frappe.show_alert({ message: err.message, indicator: "red" });
					this.update_backup_button_state();
				}
			} finally {
				this._busy = false;
			}
		});

		this.$root.find("#jk-bv-refresh-btn").on("click", () => this.load_dashboard());

		this.$root.find("#jk-bv-lock-btn").on("click", async () => {
			try {
				await this.call_api("lock_vault", {});
			} catch (e) {
				// Proceed to lock local state even if session already expired
			}
			this.stop_timers();
			this.state.unlocked = false;
			this.dashboard = null;
			this.modal_open = false;
			frappe.show_alert({ message: __("Backup Vault locked."), indicator: "blue" });
			this.render_gate();
		});

		this.$root.find("#jk-bv-open-pwd-btn").on("click", () => {
			this.modal_open = true;
			this.render_change_password_modal();
		});

		this.$root.find("#jk-bv-audit-toggle").on("click", () => {
			this.audit_expanded = !this.audit_expanded;
			this.$root.find("#jk-bv-audit-body").toggleClass("hidden", !this.audit_expanded);
			this.$root.find("#jk-bv-audit-caret").text(this.audit_expanded ? "▲" : "▼");
		});

		this.$root.find(".jk-bv-delete-btn").on("click", (e) => {
			const filename = $(e.currentTarget).attr("data-filename");
			if (!filename) return;
			frappe.confirm(
				__("Permanently delete backup bundle {0} from server disk?", [`<strong>${this.esc(filename)}</strong>`]),
				async () => {
					try {
						await this.call_api("delete_backup", { filename });
						frappe.show_alert({ message: __("Backup bundle deleted."), indicator: "green" });
						await this.load_dashboard();
					} catch (err) {
						if (err.status === 403) {
							this.handle_session_expired(err.message);
						} else {
							frappe.show_alert({ message: err.message, indicator: "red" });
						}
					}
				}
			);
		});
	}

	render_change_password_modal() {
		const $host = this.$root.find("#jk-bv-modal-host");
		if (!$host.length) return;

		$host.html(`
			<div class="jk-bv-modal-backdrop" id="jk-bv-modal-backdrop">
				<div class="jk-bv-modal" role="dialog" aria-modal="true" aria-label="${__("Change Vault Access Password")}">
					<div class="jk-bv-card-header">
						<div>
							<h3 style="margin:0; font-size:15px; font-weight:600; color:var(--bv-ink);">${__("Change Vault Access Password")}</h3>
							<div style="margin-top:3px; font-size:12px; color:var(--bv-muted);">
								${__("Updates the shared static password for this Backup Vault page.")}
							</div>
						</div>
						<button type="button" class="jk-bv-btn-icon" id="jk-bv-modal-close" title="${__("Close")}">✕</button>
					</div>

					<form class="jk-bv-gate-form" id="jk-bv-chg-pwd-form">
						<div class="jk-bv-field">
							<label for="jk-bv-chg-cur">${__("Current Vault Password")}</label>
							<div class="jk-bv-input-wrap">
								<input id="jk-bv-chg-cur" type="password" class="jk-bv-input" autocomplete="current-password" placeholder="${__("Enter current static password")}" />
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-chg-cur">${this.eye_svg()}</button>
							</div>
						</div>

						<div class="jk-bv-field">
							<label for="jk-bv-chg-new">${__("New Vault Password (min 12 characters)")}</label>
							<div class="jk-bv-input-wrap">
								<input id="jk-bv-chg-new" type="password" class="jk-bv-input" autocomplete="new-password" placeholder="${__("Enter new strong password")}" />
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-chg-new">${this.eye_svg()}</button>
							</div>
							<div class="jk-bv-strength">
								<div class="jk-bv-strength-track"><div class="jk-bv-strength-fill" id="jk-bv-chg-strength-bar" style="width:0%"></div></div>
								<span class="jk-bv-strength-label" id="jk-bv-chg-strength-lbl">${__("Empty")}</span>
							</div>
						</div>

						<div class="jk-bv-field">
							<label for="jk-bv-chg-confirm">${__("Confirm New Vault Password")}</label>
							<div class="jk-bv-input-wrap">
								<input id="jk-bv-chg-confirm" type="password" class="jk-bv-input" autocomplete="new-password" placeholder="${__("Re-enter new password")}" />
								<button type="button" class="jk-bv-eye-btn" data-toggle-target="jk-bv-chg-confirm">${this.eye_svg()}</button>
							</div>
						</div>

						<div class="jk-bv-alert jk-bv-alert-red hidden" id="jk-bv-chg-error"></div>

						<div class="jk-bv-alert jk-bv-alert-amber">
							${__("Saving a new password immediately signs out all other active Backup Vault sessions.")}
						</div>

						<div style="display:flex; justify-content:flex-end; gap:8px; margin-top:4px;">
							<button type="button" class="jk-bv-btn jk-bv-btn-secondary jk-bv-btn-sm" id="jk-bv-modal-cancel">
								${__("Cancel")}
							</button>
							<button type="submit" class="jk-bv-btn jk-bv-btn-primary jk-bv-btn-sm" id="jk-bv-chg-submit">
								${__("Update Password")}
							</button>
						</div>
					</form>
				</div>
			</div>
		`);

		const close = () => {
			this.modal_open = false;
			$host.empty();
		};

		this.bind_eye_toggles();
		$host.find("#jk-bv-modal-close, #jk-bv-modal-cancel").on("click", close);
		$host.find("#jk-bv-modal-backdrop").on("click", (e) => {
			if (e.target.id === "jk-bv-modal-backdrop") close();
		});
		$host.find("#jk-bv-chg-new").on("input", (e) => {
			this.update_strength_meter(e.target.value, "#jk-bv-chg-strength-bar", "#jk-bv-chg-strength-lbl");
		});
		setTimeout(() => $host.find("#jk-bv-chg-cur").focus(), 40);

		$host.find("#jk-bv-chg-pwd-form").on("submit", async (e) => {
			e.preventDefault();
			if (this._busy) return;
			const cur = $host.find("#jk-bv-chg-cur").val() || "";
			const next = $host.find("#jk-bv-chg-new").val() || "";
			const conf = $host.find("#jk-bv-chg-confirm").val() || "";
			const $err = $host.find("#jk-bv-chg-error");
			const $btn = $host.find("#jk-bv-chg-submit");

			if (!cur) {
				$err.removeClass("hidden").text(__("Current password is required."));
				return;
			}
			if (next.length < 12) {
				$err.removeClass("hidden").text(__("New password must be at least 12 characters long."));
				return;
			}
			if (next !== conf) {
				$err.removeClass("hidden").text(__("New password and confirmation do not match."));
				return;
			}

			this._busy = true;
			$btn.prop("disabled", true);
			$err.addClass("hidden");
			try {
				const res = await this.call_api("change_password", {
					current_password: cur,
					new_password: next,
					confirm_password: conf,
				});
				if (res && res.expires_in_seconds) {
					this.state.expires_in_seconds = res.expires_in_seconds;
				}
				close();
				frappe.show_alert({
					message: __("Vault password updated. Other active sessions were signed out."),
					indicator: "green",
				});
				await this.load_dashboard();
			} catch (err) {
				if (err.status === 403) {
					close();
					this.handle_session_expired(err.message);
				} else {
					$err.removeClass("hidden").text(err.message);
				}
			} finally {
				this._busy = false;
				$btn.prop("disabled", false);
			}
		});
	}

	bind_eye_toggles() {
		this.$root.find(".jk-bv-eye-btn").off("click").on("click", (e) => {
			const targetId = $(e.currentTarget).attr("data-toggle-target");
			const input = document.getElementById(targetId);
			if (input) {
				input.type = input.type === "password" ? "text" : "password";
			}
		});
	}

	update_strength_meter(val, barSel, lblSel) {
		const $bar = this.$root.find(barSel);
		const $lbl = this.$root.find(lblSel);
		if (!val) {
			$bar.css({ width: "0%", backgroundColor: "transparent" });
			$lbl.text(__("Empty"));
			return;
		}
		let score = 0;
		if (val.length >= 12) score += 1;
		if (/[A-Z]/.test(val) && /[a-z]/.test(val)) score += 1;
		if (/[0-9]/.test(val)) score += 1;
		if (/[^A-Za-z0-9]/.test(val)) score += 1;

		const tiers = [
			{ w: "25%", color: "#dc2626", text: __("Weak") },
			{ w: "50%", color: "#d97706", text: __("Fair") },
			{ w: "75%", color: "#2563eb", text: __("Good") },
			{ w: "100%", color: "#059669", text: __("Strong") },
		];
		const tier = tiers[Math.max(0, score - 1)];
		$bar.css({ width: tier.w, backgroundColor: tier.color });
		$lbl.text(tier.text);
	}
}
