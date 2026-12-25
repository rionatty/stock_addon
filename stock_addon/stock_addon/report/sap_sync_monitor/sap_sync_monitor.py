# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP Sync Monitor.

One screen for everything that goes to SAP or comes from it: where each
document stands, with its number in SAP — plus the 'Send Pending to SAP' and
'Pull From SAP Now' actions in the report toolbar (see sap_sync_monitor.js).
"""

from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import cint, getdate

from stock_addon.stock_addon.sap_integration.directions import to_sap

ALWAYS, WITH_A_STATUS = "always", "with a status"
# What was open when ERPNext was started: SAP has the real one.
NEW = {"is_opening": ["!=", "Yes"]}


@dataclass(frozen=True)
class Kind:
    label: str
    doctype: str
    which: dict                         # which of that doctype
    date: str
    party: str                          # who or what it concerns
    amount: str = ""                    # in the company's currency
    # When to list one that never went to SAP: ALWAYS, while this setting sends
    # them, or not at all where only the document can tell if it should have.
    unsent: str = WITH_A_STATUS


KINDS = (
    Kind("Sales Order", "Sales Order", {}, "transaction_date", "customer", "base_grand_total", ALWAYS),
    Kind("Delivery Note", "Delivery Note", {}, "posting_date", "customer", "base_grand_total"),
    Kind("Sales Invoice", "Sales Invoice", {"is_return": 0, **NEW}, "posting_date", "customer",
         "base_grand_total", ALWAYS),
    Kind("Credit Note", "Sales Invoice", {"is_return": 1, **NEW}, "posting_date", "customer",
         "base_grand_total", ALWAYS),
    Kind("Van Stock Request", "Material Request", {"material_request_type": "Material Transfer"},
         "transaction_date", "set_warehouse", unsent=ALWAYS),
    Kind("Incoming Payment", "Payment Entry", {"payment_type": "Receive", "party_type": "Customer"},
         "posting_date", "party", "base_paid_amount", ALWAYS),
    Kind("Customer Refund", "Payment Entry", {"payment_type": "Pay", "party_type": "Customer"},
         "posting_date", "party", "base_paid_amount", "supplier_payments"),
    Kind("Expense Journal", "Field Expense", {"status": "Posted"}, "expense_date", "sales_person",
         "total_amount", ALWAYS),
    Kind("Purchase Order", "Purchase Order", {}, "transaction_date", "supplier", "base_grand_total",
         "purchase_orders"),
    Kind("Goods Receipt", "Purchase Receipt", {"is_return": 0}, "posting_date", "supplier",
         "base_grand_total", "goods_receipts"),
    Kind("Goods Return", "Purchase Receipt", {"is_return": 1}, "posting_date", "supplier",
         "base_grand_total", "goods_receipts"),
    Kind("Supplier Invoice", "Purchase Invoice", {"is_return": 0, **NEW}, "posting_date", "supplier",
         "base_grand_total", "supplier_invoices"),
    Kind("Supplier Credit Note", "Purchase Invoice", {"is_return": 1, **NEW}, "posting_date", "supplier",
         "base_grand_total", "supplier_invoices"),
    Kind("Landed Costs", "Landed Cost Voucher", {}, "posting_date", "company", "total_taxes_and_charges"),
    Kind("Supplier Payment", "Payment Entry", {"party_type": "Supplier"}, "posting_date", "party",
         "base_paid_amount", "supplier_payments"),
    Kind("Money Moved", "Payment Entry", {"payment_type": "Internal Transfer"}, "posting_date", "paid_to",
         "base_paid_amount"),
    Kind("Journal Entry", "Journal Entry", {}, "posting_date", "title", "total_debit"),
    Kind("Stock Entry", "Stock Entry", {}, "posting_date", "purpose", "total_amount"),
    Kind("Stock Count", "Stock Reconciliation", {}, "posting_date", "purpose", "difference_amount"),
    Kind("Bill of Materials", "BOM", {}, "creation", "item", "base_total_cost"),
    Kind("Production Order", "Work Order", {}, "planned_start_date", "production_item"),
    # Not documents: only one that is waiting, or was refused, is worth a line.
    Kind("Customer", "Customer", {"custom_sap_sync_status": ["in", ["Pending", "Failed", "Check in SAP"]]},
         "modified", "customer_name"),
    Kind("Supplier", "Supplier", {"custom_sap_sync_status": ["in", ["Pending", "Failed", "Check in SAP"]]},
         "modified", "supplier_name"),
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
        {"fieldname": "party", "label": _("Concerns"), "fieldtype": "Data", "width": 180},
        {"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 130},
        {"fieldname": "sap_status", "label": _("SAP Status"), "fieldtype": "Data", "width": 130},
        {"fieldname": "sap_docnum", "label": _("SAP DocNum"), "fieldtype": "Data", "width": 100},
        {"fieldname": "sap_docentry", "label": _("SAP DocEntry"), "fieldtype": "Data", "width": 100},
    ]


def get_rows(filters):
    rows = []
    for kind in KINDS:
        if not filters.get("transaction") or filters.transaction == kind.label:
            rows += _rows_of(kind, filters)

    if filters.get("sap_status"):
        rows = [r for r in rows if r["sap_status"] == filters.sap_status]

    rows.sort(key=lambda r: (str(r["posting_date"] or ""), r["document"]), reverse=True)
    return rows


def _rows_of(kind, filters):
    meta = frappe.get_meta(kind.doctype)
    # A partner has its CardCode, the rest has the two numbers of a document.
    entry, number = ("custom_sap_docentry", "custom_sap_docnum") if meta.has_field("custom_sap_docentry") else (
        "custom_sap_cardcode", "custom_sap_cardcode")
    fields = list(dict.fromkeys(filter(None, (
        "name", kind.date, kind.party, kind.amount, "custom_sap_sync_status", entry, number))))
    wanted = dict(kind.which, **{kind.date: ["between", [filters.get("from_date"), filters.get("to_date")]]})
    known = {} if kind.unsent == ALWAYS or kind.unsent != WITH_A_STATUS and to_sap(kind.unsent) else {
        "custom_sap_sync_status": ["is", "set"]}

    def ask(**more):
        return frappe.get_all(kind.doctype, filters={**known, **wanted, **more}, fields=fields)

    found = ask(docstatus=1) if cint(meta.is_submittable) else ask()
    # Cancelled here, and SAP has not followed yet or refused to
    gone = {"docstatus": 2} if cint(meta.is_submittable) else {"status": "Cancelled"} if "status" in kind.which else None
    if gone:
        found += ask(**gone, custom_sap_sync_status=["in", ["Cancel Failed", "Pending"]])
    return [{
        "posting_date": getdate(d[kind.date]) if d[kind.date] else None, "kind": kind.label,
        "document_type": kind.doctype, "document": d.name, "party": d[kind.party],
        "amount": d[kind.amount] if kind.amount else None,
        "sap_status": d.custom_sap_sync_status or NOT_SENT, "sap_docnum": d[number], "sap_docentry": d[entry],
    } for d in found]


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
