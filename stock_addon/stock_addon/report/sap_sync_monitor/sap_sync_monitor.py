# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP Sync Monitor.

One screen for everything that goes to SAP or comes from it: where each
order, invoice, credit note, van stock request, payment and expense stands,
with its number in SAP — plus the 'Send Pending to SAP' and 'Pull From SAP
Now' actions in the report toolbar (see sap_sync_monitor.js).
"""

import frappe
from frappe import _

# Transaction, DocType, which of that doctype it means, its date, who it
# concerns, its amount
KINDS = (
    ("Sales Order", "Sales Order", {}, "transaction_date", "customer", "grand_total"),
    ("Sales Invoice", "Sales Invoice", {"is_return": 0}, "posting_date", "customer", "grand_total"),
    ("Credit Note", "Sales Invoice", {"is_return": 1}, "posting_date", "customer", "grand_total"),
    ("Van Stock Request", "Material Request", {"material_request_type": "Material Transfer"},
     "transaction_date", "set_warehouse", None),
    ("Incoming Payment", "Payment Entry", {"payment_type": "Receive", "party_type": "Customer"},
     "posting_date", "party", "paid_amount"),
    ("Expense Journal", "Field Expense", {"status": "Posted"}, "expense_date", "sales_person",
     "total_amount"),
)

NOT_SENT = "Not Sent"
COLOURS = {"Synced": "Green", "Failed": "Red", "Check in SAP": "Red", "Cancel Failed": "Red",
           "Cancelled in SAP": "Red", "Pending": "Orange", NOT_SENT: "Grey", "Cancelled": "Grey"}
HEX = {"Green": "#28a745", "Red": "#dc3545", "Orange": "#fd7e14", "Grey": "#adb5bd"}


def execute(filters=None):
    filters = frappe._dict(filters or {})
    data = get_rows(filters)
    return get_columns(), data, None, get_chart(data), get_summary(data)


def get_columns():
    return [
        {"fieldname": "posting_date", "label": _("Date"), "fieldtype": "Date", "width": 100},
        {"fieldname": "kind", "label": _("Transaction"), "fieldtype": "Data", "width": 150},
        {"fieldname": "document_type", "label": _("DocType"), "fieldtype": "Data",
         "width": 90, "hidden": 1},
        {"fieldname": "document", "label": _("Document"), "fieldtype": "Dynamic Link",
         "options": "document_type", "width": 200},
        {"fieldname": "party", "label": _("Party"), "fieldtype": "Data", "width": 180},
        {"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 130},
        {"fieldname": "sap_status", "label": _("SAP Status"), "fieldtype": "Data", "width": 130},
        {"fieldname": "sap_docnum", "label": _("SAP DocNum"), "fieldtype": "Data", "width": 100},
        {"fieldname": "sap_docentry", "label": _("SAP DocEntry"), "fieldtype": "Data", "width": 100},
    ]


def get_rows(filters):
    rows = []
    for kind, doctype, which, date, party, amount in KINDS:
        if filters.get("transaction") and filters.transaction != kind:
            continue
        wanted = dict(which, **{date: ["between", [filters.get("from_date"), filters.get("to_date")]]})
        fields = ["name", date, party, "custom_sap_sync_status", "custom_sap_docnum",
                  "custom_sap_docentry"] + ([amount] if amount else [])
        if doctype == "Field Expense":              # not a submittable document
            found = frappe.get_all(doctype, filters=wanted, fields=fields)
        else:
            found = frappe.get_all(doctype, filters=dict(wanted, docstatus=1), fields=fields)
            # Cancelled here, and SAP has not followed yet or refused to
            found += frappe.get_all(
                doctype, fields=fields, filters=dict(
                    wanted, docstatus=2, custom_sap_sync_status=["in", ["Cancel Failed", "Pending"]]))
        rows += [{
            "posting_date": d[date], "kind": kind, "document_type": doctype, "document": d.name,
            "party": d[party], "amount": d[amount] if amount else None,
            "sap_status": d.custom_sap_sync_status or NOT_SENT,
            "sap_docnum": d.custom_sap_docnum, "sap_docentry": d.custom_sap_docentry,
        } for d in found]

    if filters.get("sap_status"):
        rows = [r for r in rows if r["sap_status"] == filters.sap_status]

    rows.sort(key=lambda r: (str(r["posting_date"] or ""), r["document"]), reverse=True)
    return rows


def _counts(data):
    counts = {}
    for row in data:
        counts[row["sap_status"]] = counts.get(row["sap_status"], 0) + 1
    # in the order of COLOURS, so the same status keeps its place
    return {status: counts[status] for status in COLOURS if status in counts}


def get_chart(data):
    counts = _counts(data)
    if not counts:
        return None
    return {
        "data": {"labels": [_(status) for status in counts],
                 "datasets": [{"name": _("Documents"), "values": list(counts.values())}]},
        "type": "donut",
        "height": 220,
        "colors": [HEX[COLOURS[status]] for status in counts],
    }


def get_summary(data):
    counts = _counts(data)
    # The three that are always worth a glance, and any other there is.
    return [
        {"value": counts.get(status, 0), "label": _(status), "datatype": "Int",
         "indicator": COLOURS[status]}
        for status in COLOURS if status in ("Synced", "Failed", "Pending") or status in counts
    ]
