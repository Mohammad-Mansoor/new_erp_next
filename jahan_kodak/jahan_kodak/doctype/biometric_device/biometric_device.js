// Copyright (c) 2026, Jahan Kodak and contributors
// For license information, please see license.txt

(function () {
	"use strict";

	const esc = (val) => frappe.utils.escape_html(val == null ? "" : String(val));

	const BIOMETRIC_DEVICE_ACTIONS = [
		["Test Connection", "LAN Device"],
		["Pull Punches Now", "LAN Device"],
		["Audit Enrolled Users", "LAN Device"],
		["Import USB Attendance File", "USB Fallback"],
	];

	function clear_biometric_device_actions(frm) {
		if (typeof frm.remove_custom_button === "function") {
			for (const [label, group] of BIOMETRIC_DEVICE_ACTIONS) {
				frm.remove_custom_button(__(label), __(group));
			}
			return;
		}
		if (typeof frm.clear_custom_buttons === "function") {
			frm.clear_custom_buttons();
		}
	}

function render_device_status_banners(frm) {
	frm.set_intro(null);

	if (frm.is_new()) {
		return;
	}

	if (frm.doc.connection_status === "Offline") {
		const err = frm.doc.last_error
			? __("Device is Offline. Last error: {0}", [esc(frm.doc.last_error)])
			: __("Device is Offline. Check LAN connectivity or use USB Fallback import.");
		frm.set_intro(err, "red");
	} else if (frm.doc.connection_status === "Stale") {
		frm.set_intro(
			__("Device is Stale: no recent heartbeat received within the alert threshold."),
			"orange"
		);
	}

	if (frm.doc.device_log_capacity > 0) {
		const pct = Math.round((frm.doc.device_log_count / frm.doc.device_log_capacity) * 100);
		if (pct >= 80) {
			frm.set_intro(
				__(
					"Warning: Device flash memory is at {0}% ({1} / {2} logs). Archive and review logs before memory fills. Automatic clearing is permanently disabled.",
					[pct, cint(frm.doc.device_log_count), cint(frm.doc.device_log_capacity)]
				),
				"orange"
			);
		}
	}
}

function show_connection_result(res) {
	if (!res || !res.ok) {
		const code = esc((res && res.outcome_code) || "CONNECTION_FAILED");
		const msg = esc((res && res.error_message) || __("Unable to reach biometric device."));
		frappe.msgprint({
			title: __("Device Connection Failed"),
			indicator: "red",
			message: `<div><strong>${code}</strong><br>${msg}</div>`,
		});
		return;
	}

	const drift = Number(res.clock_drift_seconds || 0);
	const drift_sign = drift >= 0 ? `+${drift}` : String(drift);
	const html = `
		<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
			<tbody>
				<tr><th style="width: 42%;">${__("Serial Number")}</th><td>${esc(res.serial_number)}</td></tr>
				<tr><th>${__("Firmware")}</th><td>${esc(res.firmware_version || "-")}</td></tr>
				<tr><th>${__("Platform / Name")}</th><td>${esc(res.platform || "-")} / ${esc(res.device_name || "-")}</td></tr>
				<tr><th>${__("Enrolled Users")}</th><td>${cint(res.device_user_count)}</td></tr>
				<tr><th>${__("Stored Logs / Capacity")}</th><td>${cint(res.device_log_count)} / ${cint(res.device_log_capacity)}</td></tr>
				<tr><th>${__("Device Time (Site)")}</th><td>${esc(res.device_time_site || "-")}</td></tr>
				<tr><th>${__("Read-Only Clock Drift")}</th><td>${esc(drift_sign)}s (${__("auto clock sync disabled")})</td></tr>
			</tbody>
		</table>
	`;
	frappe.msgprint({
		title: __("Device Connection Verified (Read-Only)"),
		indicator: "green",
		message: html,
	});
}

function show_pull_result(res) {
	if (!res) {
		return;
	}
	const status = String(res.status || "Failed");
	const indicator = status === "Success" ? "green" : status === "Partial" || status === "Skipped" ? "orange" : "red";
	const warnings = Array.isArray(res.warnings) ? res.warnings : [];

	let extra_html = "";
	if (res.error_message) {
		extra_html += `<div class="text-danger" style="margin-top: 8px;"><strong>${__("Error")}:</strong> ${esc(res.error_message)}</div>`;
	}
	if (warnings.length > 0) {
		const items = warnings.slice(0, 10).map((w) => `<li>${esc(w)}</li>`).join("");
		extra_html += `<div style="margin-top: 8px;"><strong>${__("Warnings")}:</strong><ul style="margin-bottom: 0; padding-left: 18px;">${items}</ul></div>`;
	}

	const html = `
		<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
			<tbody>
				<tr><th style="width: 45%;">${__("Status")}</th><td>${esc(status)} (${esc(res.outcome_code || "-")})</td></tr>
				<tr><th>${__("Records Fetched")}</th><td>${cint(res.records_fetched)}</td></tr>
				<tr><th>${__("New Pending Logs Staged")}</th><td><strong>${cint(res.records_new)}</strong></td></tr>
				<tr><th>${__("Duplicates Skipped")}</th><td>${cint(res.records_duplicate)}</td></tr>
				<tr><th>${__("Failed / Quarantined")}</th><td>${cint(res.records_failed)}</td></tr>
				<tr><th>${__("Watermark")}</th><td>${esc(res.watermark_before || "-")} &rarr; ${esc(res.watermark_after || "-")}</td></tr>
			</tbody>
		</table>
		${extra_html}
	`;
	frappe.msgprint({
		title: __("Manual LAN Pull Summary"),
		indicator,
		message: html,
	});
}

function show_user_audit_dialog(res) {
	if (!res || !res.ok) {
		frappe.msgprint({
			title: __("User Audit Failed"),
			indicator: "red",
			message: `<div><strong>${esc((res && res.outcome_code) || "AUDIT_FAILED")}</strong><br>${esc((res && res.error_message) || "")}</div>`,
		});
		return;
	}

	const unmapped = Array.isArray(res.unmapped_pins) ? res.unmapped_pins : [];
	const inactive = Array.isArray(res.inactive_or_ambiguous) ? res.inactive_or_ambiguous : [];

	let details_html = "";
	if (unmapped.length > 0) {
		const rows = unmapped
			.map((u) => `<tr><td>${esc(u.device_user_id)}</td><td>${esc(u.device_name || "-")}</td></tr>`)
			.join("");
		details_html += `
			<h6 style="margin-top: 12px;">${__("Unmapped Device PINs (showing up to 100)")}</h6>
			<table class="table table-bordered table-condensed">
				<thead><tr><th>${__("Device PIN")}</th><th>${__("Device Name")}</th></tr></thead>
				<tbody>${rows}</tbody>
			</table>
		`;
	}
	if (inactive.length > 0) {
		const rows = inactive
			.map((entry) => {
				const matches = (entry.matches || [])
					.map((m) => `${esc(m.employee)} (${esc(m.status)})`)
					.join(", ");
				return `<tr><td>${esc(entry.device_user_id)}</td><td>${matches}</td></tr>`;
			})
			.join("");
		details_html += `
			<h6 style="margin-top: 12px;">${__("Inactive or Ambiguous Employee Mappings")}</h6>
			<table class="table table-bordered table-condensed">
				<thead><tr><th>${__("Device PIN")}</th><th>${__("Matched Employees")}</th></tr></thead>
				<tbody>${rows}</tbody>
			</table>
		`;
	}

	const summary_html = `
		<table class="table table-bordered table-condensed">
			<tbody>
				<tr><th style="width: 55%;">${__("Device Serial Number")}</th><td>${esc(res.serial_number)}</td></tr>
				<tr><th>${__("Total Enrolled Users")}</th><td>${cint(res.total_enrolled_users)}</td></tr>
				<tr><th>${__("Mapped Active Employees")}</th><td>${cint(res.mapped_active_count)}</td></tr>
				<tr><th>${__("Unmapped Device PINs")}</th><td>${cint(res.unmapped_count)}</td></tr>
				<tr><th>${__("Inactive / Ambiguous Mappings")}</th><td>${cint(res.inactive_or_ambiguous_count)}</td></tr>
			</tbody>
		</table>
		${details_html}
	`;

	const d = new frappe.ui.Dialog({
		title: __("Device Enrolled User Audit (Read-Only)"),
		size: "large",
		fields: [{ fieldtype: "HTML", fieldname: "audit_html", options: summary_html }],
		primary_action_label: __("Close"),
		primary_action() {
			d.hide();
		},
	});
	d.show();
}

function cleanup_uploaded_usb_file(frm, file_url) {
	if (!file_url) {
		return;
	}
	// Best-effort cleanup of a failed or abandoned temporary upload attached to this device.
	frappe.call({
		method: "frappe.client.get_value",
		args: {
			doctype: "File",
			filters: {
				file_url: file_url,
				attached_to_doctype: "Biometric Device",
				attached_to_name: frm.doc.name,
			},
			fieldname: "name",
		},
		callback(r) {
			const file_doc_name = r && r.message && r.message.name;
			if (!file_doc_name) {
				return;
			}
			frappe.call({
				method: "frappe.client.delete",
				args: { doctype: "File", name: file_doc_name },
				error() {
					// Never mask the primary import error if cleanup is not permitted.
				},
			});
		},
		error() {},
	});
}

function open_usb_import_dialog(frm, ctx) {
	const profiles = Array.isArray(ctx.usb_profiles) && ctx.usb_profiles.length > 0
		? ctx.usb_profiles
		: ["generic_zk_attlog"];
	let import_succeeded = false;
	let submitted_file_url = null;

	const d = new frappe.ui.Dialog({
		title: __("Import USB Attendance File (Offline Fallback)"),
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "usb_notice",
				options: `<div class="text-muted small" style="margin-bottom: 10px;">
					${esc(
						__(
							"Upload a raw plain-text ZKTeco attendance log (.dat or .txt, max 10 MiB / 100,000 rows). SSR Excel exports (.xls/.xlsx) are unsupported. Records are staged locally as Pending Biometric Punch Logs only."
						)
					)}
				</div>`,
			},
			{
				label: __("Attendance File (.dat / .txt)"),
				fieldname: "file_url",
				fieldtype: "Attach",
				reqd: 1,
				options: {
					restrictions: {
						allowed_file_types: [".dat", ".txt"],
					},
					make_attachments_public: 0,
					doctype: "Biometric Device",
					docname: frm.doc.name,
				},
			},
			{
				label: __("Column Profile"),
				fieldname: "profile_name",
				fieldtype: "Select",
				options: profiles.join("\n"),
				default: profiles[0],
				reqd: 1,
				description: __(
					"Physical ZKTeco K70 USB column order is UNVERIFIED; select or override profile if needed."
				),
			},
			{
				label: __("Custom Column Mapping (Optional JSON)"),
				fieldname: "column_mapping",
				fieldtype: "Small Text",
				description: __(
					'Optional JSON override, e.g. {"delimiter_mode":"tab","user_id_index":0,"timestamp_index":1,"punch_state_index":2,"verify_type_index":3}'
				),
			},
		],
		primary_action_label: __("Import File"),
		primary_action(values) {
			submitted_file_url = values.file_url;
			d.disable_primary_action();

			frappe.call({
				method: "jahan_kodak.biometric.usb_import.import_usb_attendance_file",
				freeze: true,
				freeze_message: __("Validating and staging USB attendance records..."),
				args: {
					device_name: frm.doc.name,
					file_url: values.file_url,
					profile_name: values.profile_name,
					column_mapping: values.column_mapping || null,
				},
				callback(r) {
					const res = r && r.message;
					if (!res || res.status === "Failed") {
						cleanup_uploaded_usb_file(frm, values.file_url);
						d.enable_primary_action();
						frappe.msgprint({
							title: __("USB Attendance Import Failed"),
							indicator: "red",
							message: `<div><strong>${esc((res && res.outcome_code) || "USB_IMPORT_FAILED")}</strong><br>${esc((res && res.error_message) || "")}</div>`,
						});
						return;
					}

					import_succeeded = true;
					d.hide();

					const indicator = res.status === "Success" ? "green" : "orange";
					const warnings = Array.isArray(res.warnings) ? res.warnings : [];
					let warn_html = "";
					if (warnings.length > 0) {
						const items = warnings.slice(0, 10).map((w) => `<li>${esc(w)}</li>`).join("");
						warn_html = `<div style="margin-top: 8px;"><strong>${__("Warnings")}:</strong><ul style="margin-bottom: 0; padding-left: 18px;">${items}</ul></div>`;
					}

					frappe.msgprint({
						title: __("USB Attendance Import Summary"),
						indicator,
						message: `
							<table class="table table-bordered table-condensed" style="margin-bottom: 0;">
								<tbody>
									<tr><th style="width: 48%;">${__("Status")}</th><td>${esc(res.status)} (${esc(res.outcome_code || "-")})</td></tr>
									<tr><th>${__("File")}</th><td>${esc(res.file_name)}</td></tr>
									<tr><th>${__("Profile")}</th><td>${esc(res.profile_name)}</td></tr>
									<tr><th>${__("Data Lines")}</th><td>${cint(res.total_lines)}</td></tr>
									<tr><th>${__("New Pending Logs Staged")}</th><td><strong>${cint(res.records_new)}</strong></td></tr>
									<tr><th>${__("Duplicates Skipped")}</th><td>${cint(res.records_duplicate)}</td></tr>
									<tr><th>${__("Malformed / Failed Lines")}</th><td>${cint(res.records_failed)}</td></tr>
								</tbody>
							</table>
							${warn_html}
						`,
					});
					frm.reload_doc();
				},
				error() {
					cleanup_uploaded_usb_file(frm, values.file_url);
					d.enable_primary_action();
				},
			});
		},
		onhide() {
			const attached_url = submitted_file_url || d.get_value("file_url");
			if (!import_succeeded && attached_url) {
				cleanup_uploaded_usb_file(frm, attached_url);
			}
		},
	});
	d.show();
}

frappe.ui.form.on("Biometric Device", {
	refresh(frm) {
		const request_seq = (frm._jk_biometric_ui_req_seq || 0) + 1;
		frm._jk_biometric_ui_req_seq = request_seq;

		clear_biometric_device_actions(frm);
		render_device_status_banners(frm);

		if (frm.is_new()) {
			return;
		}

		const current_docname = frm.doc.name;
		frappe.call({
			method: "jahan_kodak.biometric.scheduler.get_biometric_device_ui_context",
			callback(r) {
				if (
					!r ||
					!r.message ||
					frm.is_new() ||
					!frm.doc ||
					frm.doc.name !== current_docname ||
					frm._jk_biometric_ui_req_seq !== request_seq
				) {
					return;
				}
				const ctx = r.message;

				clear_biometric_device_actions(frm);
				render_device_status_banners(frm);

				if (ctx.is_cloud_hq) {
					frm.set_intro(
						__(
							"Cloud (HQ) mode: LAN polling and branch USB staging are disabled on Cloud HQ. Device telemetry shown here is synced from branch servers."
						),
						"blue"
					);
					return;
				}

				if (!ctx.is_local_branch) {
					return;
				}

				if (ctx.can_manage_lan) {
					frm.add_custom_button(
						__("Test Connection"),
						() => {
							frappe.call({
								method: "jahan_kodak.biometric.zk_pull.test_device_connection",
								args: { device_name: frm.doc.name },
								freeze: true,
								freeze_message: __("Testing read-only LAN connection..."),
								callback(resp) {
									show_connection_result(resp && resp.message);
									frm.reload_doc();
								},
							});
						},
						__("LAN Device")
					);

					frm.add_custom_button(
						__("Pull Punches Now"),
						() => {
							if (!ctx.sync_enabled) {
								frappe.msgprint({
									title: __("Attendance Sync Disabled"),
									indicator: "orange",
									message: esc(
										__(
											"Enable Attendance Sync in Attendance Sync Config before pulling punches."
										)
									),
								});
								return;
							}
							frappe.call({
								method: "jahan_kodak.biometric.zk_pull.pull_device_punches_now",
								args: { device_name: frm.doc.name },
								freeze: true,
								freeze_message: __("Pulling attendance logs into local staging..."),
								callback(resp) {
									show_pull_result(resp && resp.message);
									frm.reload_doc();
								},
							});
						},
						__("LAN Device")
					);

					frm.add_custom_button(
						__("Audit Enrolled Users"),
						() => {
							frappe.call({
								method: "jahan_kodak.biometric.zk_pull.audit_device_users",
								args: { device_name: frm.doc.name },
								freeze: true,
								freeze_message: __("Auditing enrolled device PINs..."),
								callback(resp) {
									show_user_audit_dialog(resp && resp.message);
								},
							});
						},
						__("LAN Device")
					);
				}

				if (ctx.can_import_usb) {
					frm.add_custom_button(
						__("Import USB Attendance File"),
						() => open_usb_import_dialog(frm, ctx),
						__("USB Fallback")
					);
				}
			},
		});
	},
});
})();
