// Stock Addon — where a document stands with SAP, and the buttons to act on it.
//
// Documents go to SAP by themselves on submit, and what fails is sent again by
// itself. The buttons are for not waiting: after correcting a mapping, or for a
// document submitted before the integration was switched on. The headline says
// how it stands either way, so nobody has to open the log to find out.

(function () {
	if (typeof frappe === "undefined") return;

	const METHODS = "stock_addon.stock_addon.sap_integration.transactions.";

	// Whatever can have something to do with SAP. Which of them go there, and
	// whether that is switched on, comes with the document from the server
	// (sending.show_on_form).
	const PARTNERS = ["Customer", "Supplier"];
	const DOCTYPES = [
		...PARTNERS,
		"Sales Order", "Delivery Note", "Sales Invoice", "Material Request", "Payment Entry", "Field Expense",
		"Purchase Order", "Purchase Receipt", "Purchase Invoice", "Landed Cost Voucher",
		"Stock Entry", "Stock Reconciliation",
		"BOM", "Work Order",
		"Journal Entry",
	];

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
		if (!failed) return frm.dashboard.set_headline(text);
		const why = ((frm.doc.__onload || {}).sap || {}).why;
		const log = `/app/sap-integration-log?reference_name=${encodeURIComponent(frm.doc.name)}`;
		frm.dashboard.set_headline(
			`<span style="color:var(--red-600,#dc3545)">${text}${why ? ` ${escape(why)}` : ""}</span>` +
			` <a href="${log}">${why ? __("Details") : __("See why")}</a>`
		);
	}

	function show_state(frm) {
		const doc = frm.doc;
		const status = doc.custom_sap_sync_status;
		const partner = PARTNERS.includes(frm.doctype);
		const expense = frm.doctype === "Field Expense";
		// An expense is not submitted: it goes with its Journal Entry.
		const cancelled = doc.docstatus === 2 || (expense && doc.status === "Cancelled");
		const number = doc.custom_sap_docnum || doc.custom_sap_docentry;
		const there = partner
			? __("business partner {0}", [escape(doc.custom_sap_cardcode || "?")])
			// A voucher is a draft over there, and SAP does not number those.
			: expense && !number ? __("a journal voucher") : __("document {0}", [escape(number || "?")]);

		if (status === "Synced" && partner) return;         // its code says it all
		if (status === "Synced" && frm.doctype === "BOM")
			// SAP has one for an item, and it is no document.
			return headline(frm, cancelled
				? __("Cancelled here only. SAP keeps this bill of materials for {0} until another BOM is the default here.", [escape(doc.item)])
				: __("This is SAP's bill of materials for {0}.", [escape(doc.item)]));

		switch (status) {
			case "Pending":
				return headline(frm, cancelled ? __("Being cancelled in SAP.") : __("On its way to SAP."));
			case "Synced":
				if (cancelled && doc.custom_from_sap)
					return headline(frm, __("Cancelled here only. It was entered in SAP as {0} and has to be cancelled there.", [there]));
				if (cancelled)
					return headline(frm, __("Cancelled here only. It still stands in SAP as {0}.", [there]));
				if (doc.custom_from_sap)
					return headline(frm, __("Entered in SAP as {0} and copied here.", [there]));
				return headline(frm, __("In SAP as {0}", [there]));
			case "Failed":
				if (cancelled) return;
				return headline(frm, partner || frm.doctype === "BOM"
					? __("SAP does not have this as it is here: the last try to send it failed. It is sent again by itself for about a week.")
					: __("Not in SAP yet: the last try failed. It is sent again by itself for about a week."), true);
			case "Check in SAP":
				return headline(frm, __("This may be in SAP already: the connection was lost before SAP answered. Look for {0} there before sending it again.", [escape(doc.name)]), true);
			case "Cancelled":
				return headline(frm, __("Cancelled, and nothing of it is left open in SAP."));
			case "Cancel Failed":
				return headline(frm, __("Cancelled here, but still standing in SAP as {0}.", [there]), true);
			case "Cancelled in SAP":
				return headline(frm, __("SAP has cancelled its {0}, but this one still stands.", [there]), true);
		}
	}

	function add_buttons(frm) {
		const doc = frm.doc;
		const status = doc.custom_sap_sync_status;
		const sap = (doc.__onload || {}).sap;
		// What SAP entered is SAP's. A BOM from there is ours again once it was
		// changed here, and then it can fail like any other.
		if (!sap || (doc.custom_from_sap && status !== "Failed")) return;

		if (sap.remove) {
			frm.add_custom_button(__("Removed in SAP"), () =>
				frappe.confirm(
					__("Has the journal voucher for {0} been removed in SAP or, if it was posted there, its journal entry reversed?", [escape(doc.name)]),
					() => run(frm, "mark_removed", {}, __("Saving..."))
				), __("SAP"));
			return;
		}
		if (doc.docstatus === 2) {
			if (sap.cancel && ["Synced", "Cancel Failed", "Pending"].includes(status)) {
				frm.add_custom_button(__("Cancel in SAP"), () =>
					run(frm, "cancel_document", {}, __("Cancelling in SAP...")), __("SAP"));
			}
			return;
		}
		if (!sap.send) return;

		const send = (force) => run(frm, "push_document", { force }, __("Sending to SAP..."));
		if (["Synced", "Cancelled in SAP", "Cancelled"].includes(status)) {
			frm.add_custom_button(__("Resend to SAP"), () =>
				frappe.confirm(
					// A journal voucher is a draft over there, and SAP cannot be asked for it.
					sap.asks
						? __("SAP is asked first what it has of {0}. Only what is missing there, or was cancelled there, is sent. Continue?", [escape(doc.name)])
						: __("Sending {0} again makes a <b>second</b> one in SAP. Only do this if the first one was removed there. Continue?", [escape(doc.name)]),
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

	DOCTYPES.forEach((doctype) => {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				if (frm.is_new() || (frm.meta.is_submittable && frm.doc.docstatus === 0)) return;
				show_state(frm);
				add_buttons(frm);
			},
			after_cancel(frm) {
				// The answer to a cancellation does not say what the form may offer.
				if (frm.doc.custom_sap_sync_status) frm.reload_doc();
			},
		});
	});
})();
