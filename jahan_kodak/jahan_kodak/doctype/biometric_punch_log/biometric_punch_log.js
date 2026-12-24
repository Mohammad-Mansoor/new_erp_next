// Copyright (c) 2026, Jahan Kodak and contributors
// For license information, please see license.txt

frappe.ui.form.on("Biometric Punch Log", {
	refresh(frm) {
		if (
			!frm.is_new() &&
			["Unmapped Employee", "Error", "Pending"].includes(frm.doc.status) &&
			(frappe.user.has_role("System Manager") || frappe.user.has_role("HR Manager"))
		) {
			frm.add_custom_button(__("Reprocess Punch"), () => {
				frappe.call({
					method: "jahan_kodak.biometric.processor.reprocess_biometric_punches",
					args: {
						punch_uids: [frm.doc.name],
						reprocess_note: "Manual form reprocess",
					},
					freeze: true,
					callback(r) {
						if (r.message) {
							frappe.msgprint(
								__("Reprocess completed. Processed: {0}, Unmapped: {1}, Errors: {2}", [
									r.message.processed || 0,
									r.message.unmapped || 0,
									r.message.errors || 0,
								])
							);
							frm.reload_doc();
						}
					},
				});
			});
		}
	},
});
