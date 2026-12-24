// Copyright (c) 2026, Jahan Kodak and contributors
// For license information, please see license.txt

(function () {
	"use strict";

	const ROLE_CLOUD = "Cloud (HQ)";
	const ROLE_BRANCH = "Local Branch";
	const MODE_DIRECT = "Direct to Cloud (Immediate Push)";

	const esc = (val) => frappe.utils.escape_html(val == null ? "" : String(val));

	function render_config_banners(frm) {
		frm.set_intro(null);

		const is_cloud = frm.doc.server_role === ROLE_CLOUD;
		if (is_cloud) {
			frm.set_intro(
				__(
					"Cloud (HQ) mode: authenticates branches read-only via Cloud Branch Master, ingests Attendance Sync Inbox records, and creates HRMS Employee Checkin entries. Cloud HQ never polls branch LAN devices."
				),
				"blue"
			);
		} else {
			const mode_detail =
				frm.doc.delivery_mode === MODE_DIRECT
					? cint(frm.doc.fallback_to_outbox_on_direct_failure)
						? __("Direct Push with automatic Outbox fallback enabled")
						: __("Direct Push with Outbox fallback disabled (bounded Direct Retries only)")
					: __("Local Queue -> Sync to Cloud (Async Outbox)");
			frm.set_intro(
				__(
					"Local Branch mode: stages punches from local ZKTeco K70 devices (LAN/USB) and synchronizes them to Cloud HQ ({0}). Local branches never create Employee Checkin or Attendance records.",
					[mode_detail]
				),
				"blue"
			);
		}

		if (!cint(frm.doc.enabled)) {
			const disabled_hint = is_cloud
				? __("Attendance Sync is disabled. Scheduled Cloud Inbox processing and retention jobs are dormant.")
				: __(
					"Attendance Sync is disabled. Scheduled polling, delivery, and retention jobs are dormant. Save your configuration and use Test Cloud Connection to verify HTTP/HTTPS connectivity and credentials before enabling."
				);
			frm.set_intro(disabled_hint, "orange");
		}
	}

	function require_saved_config(frm, action_label) {
		if (!frm.is_dirty()) {
			return true;
		}
		frappe.msgprint({
			title: __("Unsaved Changes"),
			indicator: "orange",
			message: esc(
				__("Please save Attendance Sync Config before running '{0}'.", [action_label])
			),
		});
		return false;
	}

	function show_cloud_connection_result(res) {
		if (!res || !res.ok) {
			const code = esc((res && (res.error_code || res.failure_class)) || "CONNECTION_FAILED");
			const msg = esc(
				(res && res.error_message) || __("Unable to verify Cloud HQ connectivity.")
			);
			const http_line =
				res && cint(res.http_status) > 0
					? `<div><strong>${__("HTTP Status")}:</strong> ${cint(res.http_status)}</div>`
					: "";
			frappe.msgprint({
				title: __("Cloud HQ Connection Failed"),
				indicator: "red",
				message: `<div><strong>${code}</strong>${http_line}<div style="margin-top: 6px;">${msg}</div></div>`,
			});
			return;
		}

		const skew_val =
			res.clock_skew_seconds === null || res.clock_skew_seconds === undefined
				? "-"
				: `${Number(res.clock_skew_seconds) >= 0 ? "+" : ""}${Number(res.clock_skew_seconds)}s`;
		const html = `
			<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
				<tbody>
					<tr><th style="width: 45%;">${__("Branch ID")}</th><td>${esc(res.branch_id)}</td></tr>
					<tr><th>${__("HTTP Status")}</th><td>${cint(res.http_status)}</td></tr>
					<tr><th>${__("Latency")}</th><td>${cint(res.latency_ms)} ms</td></tr>
					<tr><th>${__("Cloud Server Role")}</th><td>${esc(res.cloud_server_role || "-")}</td></tr>
					<tr><th>${__("Cloud Site Time")}</th><td>${esc(res.cloud_site_time || "-")}</td></tr>
					<tr><th>${__("Clock Skew")}</th><td>${esc(skew_val)}</td></tr>
					<tr><th>${__("Gzip Compression")}</th><td>${res.use_gzip ? __("Enabled") : __("Disabled")}</td></tr>
					<tr><th>${__("Max Batch Events")}</th><td>${cint(res.max_batch_events) || "-"}</td></tr>
				</tbody>
			</table>
		`;
		frappe.msgprint({
			title: __("Cloud HQ Connection Verified"),
			indicator: "green",
			message: html,
		});
	}

	function show_branch_sync_result(res) {
		if (!res) {
			return;
		}
		const overall = String(res.status || "Failed");
		const indicator =
			overall === "OK" || overall === "Success"
				? "green"
				: overall === "Partial" || overall === "Skipped"
					? "orange"
					: "red";

		const delivery = res.delivery || {};
		const direct_res = delivery.direct_result || null;
		const outbox_res = delivery.outbox_result || null;
		const wm_res = res.watermark || {};

		let rows_html = `
			<tr><th style="width: 48%;">${__("Overall Status")}</th><td>${esc(overall)} (${esc(res.reason || "-")})</td></tr>
			<tr><th>${__("Delivery Status")}</th><td>${esc(delivery.status || "-")} (${esc(delivery.delivery_mode || delivery.reason || "-")})</td></tr>
		`;

		if (direct_res) {
			rows_html += `
				<tr><th>${__("Direct Push (Claimed / Synced)")}</th><td>${cint(direct_res.claimed)} / <strong>${cint(direct_res.synced)}</strong></td></tr>
				<tr><th>${__("Direct Push (Spilled / Retried / Failed)")}</th><td>${cint(direct_res.spilled_to_outbox)} / ${cint(direct_res.retried)} / ${cint(direct_res.permanent_failed)}</td></tr>
			`;
		}

		if (outbox_res) {
			rows_html += `
				<tr><th>${__("Outbox (Enqueued / Claimed / Synced)")}</th><td>${cint(outbox_res.enqueued)} / ${cint(outbox_res.claimed)} / <strong>${cint(outbox_res.synced)}</strong></td></tr>
				<tr><th>${__("Outbox (Retried / Dead Letter / 413 Split)")}</th><td>${cint(outbox_res.retried)} / ${cint(outbox_res.dead_lettered)} / ${cint(outbox_res.split_events)}</td></tr>
			`;
		}

		rows_html += `
			<tr><th>${__("Watermark Report")}</th><td>${esc(wm_res.status || "-")} (${cint(wm_res.devices_reported)} ${__("device(s)")})</td></tr>
		`;

		let error_html = "";
		const err_parts = [];
		if (delivery.error) {
			err_parts.push(`${__("Delivery")}: ${esc(delivery.error)}`);
		}
		if (wm_res.error || wm_res.error_message) {
			err_parts.push(`${__("Watermark")}: ${esc(wm_res.error || wm_res.error_message)}`);
		}
		if (err_parts.length > 0) {
			error_html = `<div class="text-danger" style="margin-top: 8px;">${err_parts.join("<br>")}</div>`;
		}

		frappe.msgprint({
			title: __("Local Branch Attendance Sync Summary"),
			indicator,
			message: `
				<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
					<tbody>${rows_html}</tbody>
				</table>
				${error_html}
			`,
		});
	}

	function show_cloud_inbox_result(res) {
		if (!res) {
			return;
		}
		const overall = String(res.status || "Failed");
		const indicator =
			overall === "OK" || overall === "Success"
				? "green"
				: overall === "Partial" || overall === "Skipped"
					? "orange"
					: "red";

		const inbox_res = res.inbox || {};
		const stale_res = res.stale_devices || {};
		const stale_list = Array.isArray(stale_res.marked_stale) ? stale_res.marked_stale : [];

		let error_html = "";
		const err_parts = [];
		if (inbox_res.error) {
			err_parts.push(`${__("Cloud Inbox")}: ${esc(inbox_res.error)}`);
		}
		if (stale_res.error) {
			err_parts.push(`${__("Stale Monitor")}: ${esc(stale_res.error)}`);
		}
		if (err_parts.length > 0) {
			error_html = `<div class="text-danger" style="margin-top: 8px;">${err_parts.join("<br>")}</div>`;
		}

		const html = `
			<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
				<tbody>
					<tr><th style="width: 50%;">${__("Overall Status")}</th><td>${esc(overall)} (${esc(res.reason || "-")})</td></tr>
					<tr><th>${__("Inbox Worker Status")}</th><td>${esc(inbox_res.status || "-")} (${esc(inbox_res.reason || "DONE")})</td></tr>
					<tr><th>${__("Leases Reclaimed / Claimed")}</th><td>${cint(inbox_res.reclaimed)} / ${cint(inbox_res.claimed)}</td></tr>
					<tr><th>${__("Processed / Retried / Dead Letter")}</th><td><strong>${cint(inbox_res.processed)}</strong> / ${cint(inbox_res.retried)} / ${cint(inbox_res.dead_lettered)}</td></tr>
					<tr><th>${__("Late Arrivals / Watermarks Advanced")}</th><td>${cint(inbox_res.late_arrivals)} / ${cint(inbox_res.watermarks_advanced)}</td></tr>
					<tr><th>${__("Devices Marked Stale")}</th><td>${stale_list.length}</td></tr>
				</tbody>
			</table>
			${error_html}
		`;
		frappe.msgprint({
			title: __("Cloud HQ Inbox Processing Summary"),
			indicator,
			message: html,
		});
	}

	function render_role_actions(frm) {
		frm.clear_custom_buttons();

		// UI visibility convenience only; server-side whitelisted methods remain the
		// sole authoritative enforcement boundary for System Manager RBAC & role checks.
		if (!frappe.user || !frappe.user.has_role("System Manager")) {
			return;
		}

		const is_enabled = cint(frm.doc.enabled) === 1;

		if (frm.doc.server_role === ROLE_BRANCH) {
			frm.add_custom_button(
				__("Test Cloud Connection"),
				() => {
					if (!require_saved_config(frm, __("Test Cloud Connection"))) {
						return;
					}
					frappe.call({
						method: "jahan_kodak.biometric.transport.test_cloud_connection",
						type: "POST",
						freeze: true,
						freeze_message: __("Verifying HTTP/HTTPS connectivity and HMAC credentials with Cloud HQ..."),
						callback(r) {
							show_cloud_connection_result(r && r.message);
						},
					});
				},
				__("Actions")
			);

			if (is_enabled) {
				frm.add_custom_button(
					__("Sync Pending Attendance Now"),
					() => {
						if (!require_saved_config(frm, __("Sync Pending Attendance Now"))) {
							return;
						}
						frappe.call({
							method: "jahan_kodak.biometric.sync_scheduler.trigger_branch_sync_now",
							type: "POST",
							freeze: true,
							freeze_message: __("Synchronizing pending attendance punches and device watermarks to Cloud HQ..."),
							callback(r) {
								show_branch_sync_result(r && r.message);
							},
						});
					},
					__("Actions")
				);
			}
		} else if (frm.doc.server_role === ROLE_CLOUD) {
			if (is_enabled) {
				frm.add_custom_button(
					__("Process Cloud Inbox Now"),
					() => {
						if (!require_saved_config(frm, __("Process Cloud Inbox Now"))) {
							return;
						}
						frappe.call({
							method: "jahan_kodak.biometric.sync_scheduler.trigger_cloud_inbox_now",
							type: "POST",
							freeze: true,
							freeze_message: __("Processing pending Cloud Attendance Sync Inbox batches..."),
							callback(r) {
								show_cloud_inbox_result(r && r.message);
							},
						});
					},
					__("Actions")
				);
			}
		}
	}

	frappe.ui.form.on("Attendance Sync Config", {
		refresh(frm) {
			render_config_banners(frm);
			render_role_actions(frm);
		},
		server_role(frm) {
			render_config_banners(frm);
			render_role_actions(frm);
		},
		delivery_mode(frm) {
			render_config_banners(frm);
		},
		fallback_to_outbox_on_direct_failure(frm) {
			render_config_banners(frm);
		},
		enabled(frm) {
			render_config_banners(frm);
			render_role_actions(frm);
		},
	});
})();
