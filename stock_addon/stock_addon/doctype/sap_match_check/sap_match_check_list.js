// Copyright (c) 2026, mohtashim and contributors
// For license information, please see license.txt

frappe.listview_settings["SAP Match Check"] = {
	get_indicator(doc) {
		const colour = { Matched: "green", Differences: "orange", Failed: "red" }[doc.status] || "blue";
		return [__(doc.status), colour, `status,=,${doc.status}`];
	},
	onload(listview) {
		if (!frappe.user.has_role("System Manager")) return;
		listview.page.add_inner_button(__("Compare With SAP"), () =>
			frappe
				.xcall("stock_addon.stock_addon.sap_integration.match_check.start")
				.then((name) => frappe.set_route("Form", "SAP Match Check", name))
		);
	},
};
