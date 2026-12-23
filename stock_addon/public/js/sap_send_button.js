// Stock Addon — where a document stands with SAP, and the buttons to act on it.
//
// Documents go to SAP by themselves on submit, and what fails is sent again by
// itself. The buttons are for not waiting: after correcting a mapping, or for a
// document submitted before the integration was switched on. The headline says
// how it stands either way, so nobody has to open the log to find out.

(function () {
	if (typeof frappe === "undefined") return;

	const METHODS = "stock_addon.stock_addon.sap_integration.transactions.";

	// doctype -> is this document one that SAP would accept?
	// Mirrors the flows registered in sap_integration/transactions.py.
	const GOES_TO_SAP = {
		"Sales Invoice": () => true,
		"Sales Order": () => true,
		"Material Request": (doc) => doc.material_request_type === "Material Transfer",
		"Payment Entry": (doc) => doc.payment_type === "Receive" && doc.party_type === "Customer",
		"Field Expense": (doc) => doc.status === "Posted",
	};

	const escape = (text) => frappe.utils.escape_html(text || "");

	function run(frm, method, args, message) {
		frappe.call({
			method: METHODS + method,
			args: Object.assign({ doctype: frm.doctype, name: frm.doc.name }, args),
			freeze: true,
			freeze_message: message,
			callback(r) {
				frappe.msgprint({ title: __("SAP"), message: escape(r.message || __("Done")) });
				frm.reload_doc();
			},
		});
	}

	function headline(frm, text, failed) {
		const why = failed
			? ` <a href="/app/sap-integration-log?reference_name=${encodeURIComponent(frm.doc.name)}">${__("See why")}</a>`
			: "";
		frm.dashboard.set_headline(
			failed ? `<span style="color:var(--red-600,#dc3545)">${text}</span>${why}` : text
		);
	}

	function show_state(frm) {
		const doc = frm.doc;
		const number = escape(doc.custom_sap_docnum || doc.custom_sap_docentry || "?");
		const cancelled = doc.docstatus === 2;
		switch (doc.custom_sap_sync_status) {
			case "Pending":
				return headline(frm, cancelled ? __("Being cancelled in SAP.") : __("On its way to SAP."));
			case "Synced":
				if (cancelled && doc.custom_from_sap)
					return headline(frm, __("Cancelled here only. It was entered in SAP as document {0} and has to be cancelled there.", [number]));
				if (cancelled)
					return headline(frm, __("Cancelled here only. It still stands in SAP as document {0}.", [number]));
				if (doc.custom_from_sap)
					return headline(frm, __("Entered in SAP as document {0} and copied here.", [number]));
				return headline(frm, __("In SAP as document {0}", [number]));
			case "Failed":
				if (cancelled) return;
				return headline(frm, __("Not in SAP yet: the last try failed. It is sent again by itself for about a week."), true);
			case "Check in SAP":
				return headline(frm, __("This may be in SAP already: the connection was lost before SAP answered. Look for {0} there before sending it again.", [escape(doc.name)]), true);
			case "Cancelled":
				return headline(frm, __("Cancelled, and nothing of it is left open in SAP."));
			case "Cancel Failed":
				return headline(frm, __("Cancelled here, but still standing in SAP as document {0}.", [number]), true);
			case "Cancelled in SAP":
				return headline(frm, __("SAP has cancelled its document {0}, but this one still stands.", [number]), true);
		}
	}

	function add_buttons(frm) {
		const doc = frm.doc;
		const status = doc.custom_sap_sync_status;
		if (doc.custom_from_sap) return;

		if (doc.docstatus === 2) {
			if (["Synced", "Cancel Failed", "Pending"].includes(status)) {
				frm.add_custom_button(__("Cancel in SAP"), () =>
					run(frm, "cancel_document", {}, __("Cancelling in SAP...")), __("SAP"));
			}
			return;
		}
		if (doc.docstatus !== 1 && frm.doctype !== "Field Expense") return;

		const send = (force) => run(frm, "push_document", { force }, __("Sending to SAP..."));
		if (["Synced", "Cancelled in SAP", "Cancelled"].includes(status)) {
			frm.add_custom_button(__("Resend to SAP"), () =>
				frappe.confirm(
					// A journal voucher is a draft over there, and SAP cannot be asked for it.
					frm.doctype === "Field Expense"
						? __("Sending {0} again makes a <b>second</b> journal voucher in SAP. Only do this if the first one was removed there. Continue?", [escape(doc.name)])
						: __("SAP is asked first whether it still has {0}. If it does, nothing is sent. If its copy was cancelled, a new one is made. Continue?", [escape(doc.name)]),
					() => send(1)
				), __("SAP"));
		} else if (status === "Check in SAP") {
			frm.add_custom_button(__("Found in SAP"), () =>
				run(frm, "mark_in_sap", {}, __("Saving...")), __("SAP"));
			frm.add_custom_button(__("Send to SAP"), () =>
				frappe.confirm(
					__("Have you looked for {0} in SAP? If it is there, sending it again makes a <b>second</b> one. Continue?", [escape(doc.name)]),
					() => send(0)
				), __("SAP"));
		} else {
			frm.add_custom_button(__("Send to SAP"), () => send(0), __("SAP")).addClass("btn-primary");
		}
	}

	Object.entries(GOES_TO_SAP).forEach(([doctype, goes]) => {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				if (frm.is_new() || !goes(frm.doc)) return;
				if (frm.doc.docstatus === 0 && doctype !== "Field Expense") return;
				show_state(frm);
				add_buttons(frm);
			},
		});
	});
})();
