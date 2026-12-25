# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""What SAP sells, copied here:

    SAP /DeliveryNotes  -> Delivery Note            takes the goods out here
    SAP /Returns        -> Delivery Note (return)   brings them back
    SAP /Invoices       -> Sales Invoice
    SAP /CreditNotes    -> Sales Invoice (return)

Goods leave once. In SAP a delivery note takes them out, and so does an
invoice that was not drawn from one. With deliveries copied here it is the
same here: the invoice for a delivery moves nothing. Without them, the setting
"Pulled Invoices Move Stock" decides whether invoices do.

A credit note takes goods back in SAP unless they came back on a return
before it. They come back here the way they left: by the credit note where the
invoice took them out, by a return of the delivery note where that did. That
second document carries the credit note's number with CN- before it, and is
cancelled along with it.
"""

from dataclasses import replace

from frappe import _
from frappe.utils import cint

from stock_addon.stock_addon.sap_integration.connection import (
    get_settings,
    integration_enabled,
    log_sap,
)
from stock_addon.stock_addon.sap_integration.pulling import (
    Followed,
    Skip,
    Source,
    Stream,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.trade import (
    DELIVERY,
    INVOICE,
    ORDER,
    RETURN,
    Base,
    Kind,
    bring_in,
    bring_in_credit_note,
    goods_lines,
    kept_here,
    lower_the_invoice,
)

# What the row of a delivery note knows of its order, and what an invoice row
# calls that.
_ORDER_OF_DELIVERY = (("against_sales_order", "against_sales_order"), ("so_detail", "so_detail"))
_ORDER_FOR_INVOICE = (("against_sales_order", "sales_order"), ("so_detail", "so_detail"))

_DELIVERED = Base("Delivery Note", "dn_detail", further=_ORDER_OF_DELIVERY, is_return=0)

DELIVERIES = Kind("DeliveryNotes", "Delivery Note", "delivery", "Customer", {
    ORDER: Base("Sales Order", "so_detail", "against_sales_order"),
    # An invoice made out before the goods went: SAP's reserve invoice.
    INVOICE: Base("Sales Invoice", "si_detail", "against_sales_invoice", is_return=0),
})
RETURNS = Kind("Returns", "Delivery Note", "return", "Customer", {DELIVERY: _DELIVERED}, is_return=1)
INVOICES = Kind("Invoices", "Sales Invoice", "invoice", "Customer", {
    ORDER: Base("Sales Order", "so_detail", "sales_order"),
    DELIVERY: Base("Delivery Note", "dn_detail", "delivery_note", _ORDER_FOR_INVOICE, 0, "DeliveryNotes"),
})
CREDIT_NOTES = Kind("CreditNotes", "Sales Invoice", "credit note", "Customer", {
    INVOICE: Base("Sales Invoice", "sales_invoice_item", further=tuple(
        (name, name) for name in ("sales_order", "so_detail", "delivery_note", "dn_detail")), is_return=0),
    RETURN: Base("Delivery Note", "dn_detail", "delivery_note", _ORDER_FOR_INVOICE, 1),
}, is_return=1, header=lambda doc, row: lower_the_invoice(doc))
GOODS_BACK = Kind("CreditNotes", "Delivery Note", "credit note", "Customer", {
    # The invoice here knows the delivery, or else SAP's does.
    INVOICE: replace(_DELIVERED, entity="Invoices", via=("Sales Invoice", "dn_detail", "delivery_note")),
    DELIVERY: _DELIVERED,
}, is_return=1, prefix="CN-")


# --------------------------------------------------------------- goods
def _follows_deliveries():
    return integration_enabled("pull_sap_deliveries")


def import_delivery(row):
    return _goods(DELIVERIES, row)


def import_return(row):
    return _goods(RETURNS, row)


def _goods(kind, row):
    if row.get("DocType") == "dDocument_Service":
        raise Skip(_("a service: no goods on it"))
    return bring_in(kind, row, moves_stock=True)


# --------------------------------------------------------------- money
def import_invoice(row):
    """One SAP invoice as a submitted Sales Invoice."""
    # NumAtCard carries the ERPNext name on anything sent from here.
    return bring_in(INVOICES, row, _named(row), _invoice_moves_goods)


def _named(row):
    return (row.get("NumAtCard") or "").strip()


def _invoices_move_goods():
    """Whether a pulled invoice can take goods out at all."""
    return _follows_deliveries() or bool(cint(get_settings().get("pull_invoice_updates_stock")))


def _invoice_moves_goods(row):
    if not _invoices_move_goods():
        return False
    lines = goods_lines(row)
    if _follows_deliveries():
        delivered = [line for line in lines if cint(line.get("BaseType")) == DELIVERY]
        if row.get("ReserveInvoice") == "tYES" or len(delivered) == len(lines):
            return False
        if delivered:
            log_sap("Pull", "Warning", "Invoices", message=(
                f"SAP invoice {row.get('DocNum')} bills a delivery and also takes goods out itself. ERPNext "
                "cannot do both with one invoice: put those goods right with a Stock Entry."))
            return False
    return kept_here(lines)


def import_credit_note(row):
    """One SAP credit note as a submitted return, with the goods on it."""
    return bring_in_credit_note(CREDIT_NOTES, GOODS_BACK, row, _named(row),
                                by_invoices=_invoices_move_goods(), by_notes=_follows_deliveries())


# --------------------------------------------------------------- registered
# A delivery before its invoice, an invoice before its credit note.
for _order, _entity, _on, _handle, _mark in (
        (60, "DeliveryNotes", "pull_sap_deliveries", import_delivery, ""),
        (65, "Returns", "pull_sap_deliveries", import_return, ""),
        (70, "Invoices", "pull_sap_invoices", import_invoice, "last_invoice_docentry"),
        (75, "CreditNotes", "pull_sap_credit_notes", import_credit_note, "")):
    register_stream(Stream(source=Source(_entity), on=lambda flag=_on: integration_enabled(flag),
                           handle=_handle, order=_order, mark=_mark))

# Cancelled the other way round.
for _order, _kind in ((29, GOODS_BACK), (30, CREDIT_NOTES), (31, INVOICES), (32, RETURNS), (33, DELIVERIES)):
    register_followed(Followed(
        source=Source(_kind.entity), doctype=_kind.doctype, which={"is_return": _kind.is_return},
        order=_order, prefix=_kind.prefix))
