// Copyright (c) 2026, mohtashim and contributors
// For license information, please see license.txt

frappe.ui.form.on("SAP Match Check", {
	refresh(frm) {
		frm.disable_save();
		const colour = { Matched: "green", Differences: "orange", Failed: "red" }[frm.doc.status] || "blue";
		frm.page.set_indicator(__(frm.doc.status), colour);
		if (frm.doc.status === "Running") {
			frm.dashboard.set_headline(
				__("Comparing. This page fills in by itself when it is done, in a few minutes at most.")
			);
			return;
		}
		// The notes say what a total leaves out; in a table row nobody sees them.
		const notes = (frm.doc.areas || [])
			.filter((row) => row.note)
			.map((row) => `<li><b>${frappe.utils.escape_html(row.area)}</b>: ${frappe.utils.escape_html(row.note)}</li>`);
		frm.dashboard.clear_headline();
		if (notes.length) frm.dashboard.set_headline(`<ul class="mb-0 pl-3">${notes.join("")}</ul>`);

		if (frappe.user.has_role("System Manager")) {
			frm.add_custom_button(__("Compare Again"), () =>
				frappe
					.xcall("stock_addon.stock_addon.sap_integration.match_check.start")
					.then((name) => frappe.set_route("Form", "SAP Match Check", name))
			);
		}
	},
});
