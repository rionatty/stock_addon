// Copyright (c) 2026, mohtashim and contributors
// For license information, please see license.txt

frappe.query_reports["Landed Cost Breakdown"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{
			fieldname: "landed_cost_voucher",
			label: __("Landed Cost Voucher"),
			fieldtype: "Link",
			options: "Landed Cost Voucher",
			// drafts too: to compare the two ways before submitting one
			get_query: () => ({
				filters: { company: frappe.query_report.get_filter_value("company"), docstatus: ["<", 2] },
			}),
		},
		{
			fieldname: "purchase_receipt",
			label: __("Purchase Receipt"),
			fieldtype: "Link",
			options: "Purchase Receipt",
			depends_on: "eval:!doc.landed_cost_voucher",
			get_query: () => ({
				filters: { company: frappe.query_report.get_filter_value("company"), docstatus: 1 },
			}),
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -3),
			depends_on: "eval:!doc.landed_cost_voucher && !doc.purchase_receipt",
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			depends_on: "eval:!doc.landed_cost_voucher && !doc.purchase_receipt",
		},
		{
			fieldname: "show",
			label: __("Show"),
			fieldtype: "Select",
			options: [
				{ value: "All", label: __("All Three Tables") },
				{ value: "Summary", label: __("Landed Cost Summary") },
				{ value: "By Unit", label: __("Landed Cost by Unit") },
				{ value: "By Value", label: __("Landed Cost by Value") },
			],
			default: "All",
		},
	],

	// A row's kind (landed_cost_breakdown.py) says how it is drawn: the marks put on it here are styled in onload
	formatter: function (value, row, column, data, default_formatter) {
		const kind = data && data.kind;
		if (!kind) return "";
		const first = column.fieldname === "particulars";

		if (!first) {
			if (kind === "section" && column.fieldname === "share") {
				return `<div class="lcb-share">${frappe.utils.escape_html(data.share_label)}</div>`;
			}
			if (value === null || value === undefined || value === "") return "";
			value = default_formatter(value, row, column, data);
			return kind === "total" ? `<b>${value}</b>` : value;
		}

		const escape = frappe.utils.escape_html;
		let text = escape(data.particulars);
		if (kind === "shipment") {
			// it starts with the vouchers' names: each one a link
			const links = data.vouchers.map((name) =>
				frappe.utils.get_form_link("Landed Cost Voucher", name, true, escape(name))
			);
			text = links.join(", ") + escape(data.particulars.slice(data.vouchers.join(", ").length));
		} else if (data.item_code) {
			text = frappe.utils.get_form_link("Item", data.item_code, true, text);
		}
		return `<span class="lcb-${kind}">${text}</span>`;
	},

	onload: function (report) {
		// bands across the whole row, and titles running over the blank cells beside them
		frappe.dom.set_style(
			`.dt-row:has(.lcb-section) { background: #232c3d; }
			.dt-row:has(.lcb-section) .dt-cell__content { color: #ffffff; }
			.dt-row:has(.lcb-group) { background: var(--subtle-fg, #f3f3f3); }
			.dt-row:is(:has(.lcb-shipment), :has(.lcb-section), :has(.lcb-group), :has(.lcb-total)) .dt-cell {
				background: transparent;
				border-left-color: transparent;
			}
			.dt-row:is(:has(.lcb-shipment), :has(.lcb-section), :has(.lcb-total)) .dt-cell__content { overflow: visible; }
			.lcb-shipment, .lcb-section, .lcb-share, .lcb-group, .lcb-total { font-weight: 600; }
			.lcb-shipment { font-size: 14px; }
			.lcb-share { text-align: right; }
			.lcb-note { color: var(--text-muted); }`,
			"landed-cost-breakdown-style"
		);

		report.page.add_inner_button(__("Print PDF"), function () {
			const data = report.data || [];
			if (!data.length) {
				frappe.msgprint(__("Run the report first."));
				return;
			}
			frappe.call({
				method: "stock_addon.stock_addon.report.landed_cost_breakdown.landed_cost_breakdown.get_pdf_html",
				args: {
					filters: JSON.stringify(report.get_values()),
					data: JSON.stringify(data),
				},
				freeze: true,
				freeze_message: __("Generating PDF..."),
				callback: function (r) {
					if (r.message) {
						const w = window.open();
						w.document.write(r.message);
						w.document.close();
						setTimeout(() => w.print(), 600);
					}
				},
			});
		}).addClass("btn-primary");
	},
};
