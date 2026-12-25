# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Buying, both ways.

    in SAP                    here
    /PurchaseOrders           Purchase Order
    /PurchaseDeliveryNotes    Purchase Receipt             brings the goods in
    /PurchaseReturns          Purchase Receipt (return)    sends them back
    /PurchaseInvoices         Purchase Invoice
    /PurchaseCreditNotes      Purchase Invoice (return)
    /LandedCosts              Landed Cost Voucher          see landed_costs.py

Goods come in once. In SAP a goods receipt brings them in, and so does a
supplier's invoice that was not drawn from one, unless it is a reserve invoice.
Here it is the same, both ways: an invoice for goods that have been received
names their receipt over there, and one for goods still to come goes as a
reserve invoice. One that cannot say so waits, rather than bring them in twice.

NumAtCard has the supplier's own number, as SAP means it to. What was sent
from here is recognised by its remark.
"""

from collections import Counter
from dataclasses import replace

import frappe
from frappe import _
from frappe.utils import cint, flt

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    log_sap,
    odata_text,
    origin_reference,
    origin_text,
)
from stock_addon.stock_addon.sap_integration.directions import (
    OFF,
    direction,
    from_sap,
    not_sent,
    to_sap,
)
from stock_addon.stock_addon.sap_integration.lookups import dimension_for
from stock_addon.stock_addon.sap_integration.partners import card_code
from stock_addon.stock_addon.sap_integration.pulling import (
    Followed,
    Skip,
    Source,
    Stream,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.sending import Flow, is_in_sap, register
from stock_addon.stock_addon.sap_integration.stock_moves import _in_step, _with_dates
from stock_addon.stock_addon.sap_integration.trade import (
    GOODS_RECEIPT,
    GOODS_RETURN,
    PURCHASE_ORDER,
    SUPPLIER_INVOICE,
    Base,
    Kind,
    bring_in,
    bring_in_credit_note,
    goods_lines,
    kept_here,
    lower_the_invoice,
    numbering,
)
from stock_addon.stock_addon.sap_integration.transactions import (
    DOCUMENT_FIELDS,
    _account_code,
    _assert_items_in_sap,
    _batch_numbers_for_row,
    _document_discount,
    _in_sap_units,
    _sap_date,
    _sap_warehouse,
    _set_currency,
    _verify_total,
)


# ------------------------------------------------------------- coming in
def _their_order(doc, row):
    if doc.meta.has_field("order_confirmation_no"):
        doc.order_confirmation_no = _their_number(row)


def _their_note(doc, row):
    doc.supplier_delivery_note = _their_number(row)


def _their_bill(doc, row):
    doc.bill_no = _their_number(row)
    # ERPNext takes no invoice dated after it was entered.
    doc.bill_date = min(str(row.get("TaxDate") or doc.posting_date)[:10], str(doc.posting_date))
    if doc.meta.has_field("apply_tds"):
        doc.apply_tds = 0                       # what is to be withheld, SAP has worked out
    if doc.is_return:
        lower_the_invoice(doc)


def _their_number(row):
    return (row.get("NumAtCard") or "").strip() or None


# What the row of a goods receipt knows of its order, and what an invoice row
# calls that.
_ORDER_OF_RECEIPT = (("purchase_order", "purchase_order"), ("purchase_order_item", "purchase_order_item"))
_ORDER_FOR_INVOICE = (("purchase_order", "purchase_order"), ("purchase_order_item", "po_detail"))
_RECEIVED = Base("Purchase Receipt", "purchase_receipt_item", further=_ORDER_OF_RECEIPT, is_return=0)

ORDERS = Kind("PurchaseOrders", "Purchase Order", "purchase order", "Supplier",
              date="transaction_date", of_goods=True, header=_their_order)
RECEIPTS = Kind("PurchaseDeliveryNotes", "Purchase Receipt", "goods receipt", "Supplier", {
    PURCHASE_ORDER: Base("Purchase Order", "purchase_order_item", "purchase_order"),
    # An invoice that came before the goods: SAP's reserve invoice.
    SUPPLIER_INVOICE: Base("Purchase Invoice", "purchase_invoice_item", "purchase_invoice", is_return=0),
}, header=_their_note)
RETURNS = Kind("PurchaseReturns", "Purchase Receipt", "goods return", "Supplier", {
    GOODS_RECEIPT: _RECEIVED,
}, is_return=1, header=_their_note)
INVOICES = Kind("PurchaseInvoices", "Purchase Invoice", "supplier invoice", "Supplier", {
    PURCHASE_ORDER: Base("Purchase Order", "po_detail", "purchase_order"),
    GOODS_RECEIPT: Base("Purchase Receipt", "pr_detail", "purchase_receipt", _ORDER_FOR_INVOICE, 0,
                        "PurchaseDeliveryNotes"),
}, header=_their_bill)
CREDIT_NOTES = Kind("PurchaseCreditNotes", "Purchase Invoice", "supplier credit note", "Supplier", {
    SUPPLIER_INVOICE: Base("Purchase Invoice", "purchase_invoice_item", further=tuple(
        (name, name) for name in ("purchase_order", "po_detail", "purchase_receipt", "pr_detail")), is_return=0),
    GOODS_RETURN: Base("Purchase Receipt", "pr_detail", "purchase_receipt", _ORDER_FOR_INVOICE, 1),
}, is_return=1, header=_their_bill)
GOODS_BACK = Kind("PurchaseCreditNotes", "Purchase Receipt", "supplier credit note", "Supplier", {
    # The invoice here knows the receipt, or else SAP's does.
    SUPPLIER_INVOICE: replace(_RECEIVED, entity="PurchaseInvoices",
                              via=("Purchase Invoice", "pr_detail", "purchase_receipt")),
    GOODS_RECEIPT: _RECEIVED,
}, is_return=1, prefix="CN-", header=_their_note)


def _goods(kind, row, **more):
    if row.get("DocType") == "dDocument_Service":
        raise Skip(_("a service: no goods on it"))
    return bring_in(kind, row, origin_reference(row.get("Comments")), **more)


def import_order(row):
    return _goods(ORDERS, row)


def import_receipt(row):
    return _goods(RECEIPTS, row, moves_stock=True)


def import_return(row):
    return _goods(RETURNS, row, moves_stock=True)


def import_invoice(row):
    """One SAP supplier invoice as a submitted Purchase Invoice."""
    return bring_in(INVOICES, row, origin_reference(row.get("Comments")), _brings_goods)


def _brings_goods(row):
    """Whether the goods came with this invoice, over there and so here."""
    if not from_sap("goods_receipts") or row.get("ReserveInvoice") == "tYES":
        return False
    lines = goods_lines(row)
    received = [line for line in lines if cint(line.get("BaseType")) == GOODS_RECEIPT]
    if received and len(received) < len(lines):
        log_sap("Pull", "Warning", INVOICES.entity, message=(
            f"SAP supplier invoice {row.get('DocNum')} is for a goods receipt and also brings goods in itself. "
            "ERPNext cannot do both with one invoice: put those goods right with a Stock Entry."))
    return not received and kept_here(lines)


def import_credit_note(row):
    """One SAP supplier credit note, with the goods that went back with it."""
    followed = from_sap("goods_receipts")
    return bring_in_credit_note(CREDIT_NOTES, GOODS_BACK, row, origin_reference(row.get("Comments")),
                                by_invoices=followed, by_notes=followed)


# An order before its receipt, a receipt before its invoice.
for _order, _kind, _field, _handle in (
        (10, ORDERS, "purchase_orders", import_order),
        (20, RECEIPTS, "goods_receipts", import_receipt),
        (25, RETURNS, "goods_receipts", import_return),
        (76, INVOICES, "supplier_invoices", import_invoice),
        (78, CREDIT_NOTES, "supplier_invoices", import_credit_note)):
    register_stream(Stream(source=Source(_kind.entity), on=lambda field=_field: from_sap(field),
                           handle=_handle, order=_order))

# Cancelled the other way round.
for _order, _kind in ((34, GOODS_BACK), (34, CREDIT_NOTES), (35, INVOICES), (36, RETURNS), (37, RECEIPTS)):
    register_followed(Followed(
        source=Source(_kind.entity), doctype=_kind.doctype, which={"is_return": _kind.is_return},
        order=_order, prefix=_kind.prefix))
register_followed(Followed(source=Source(ORDERS.entity), doctype=ORDERS.doctype, order=51))


# ------------------------------------------------------------- going out
ENTITY_OF = {SUPPLIER_INVOICE: INVOICES.entity, GOODS_RECEIPT: RECEIPTS.entity, GOODS_RETURN: RETURNS.entity,
             PURCHASE_ORDER: ORDERS.entity}


class Papers:
    """Documents that are in SAP, line by line, each read once."""

    def __init__(self):
        self._read, self._rows = {}, {}

    def lines(self, number, entry):
        """{line number: line} of SAP's document. `number`: what kind it is."""
        return self._there(number, entry)["lines"]

    def is_reserve(self, entry):
        return self._there(SUPPLIER_INVOICE, entry)["reserve"]

    def _there(self, number, entry):
        if (number, entry) not in self._read:
            row = SAPClient().get_one(ENTITY_OF[number], entry, "DocEntry,ReserveInvoice,DocumentLines") or {}
            self._read[number, entry] = {
                "reserve": row.get("ReserveInvoice") == "tYES",
                "lines": {cint(line.get("LineNum")): line for line in row.get("DocumentLines") or []}}
        return self._read[number, entry]

    def of_row(self, number, doctype, name, entry, child):
        """The numbers of the lines there that a row here is."""
        if (doctype, name) not in self._rows:
            rows = frappe.get_all(f"{doctype} Item", filters={"parent": name},
                                  fields=["name", "idx", "custom_sap_line"], order_by="idx asc")
            self._rows[doctype, name] = numbering(doctype, name, rows)
        first, last = self._rows[doctype, name].get(child, (0, -1))
        if last is None:
            last = max(self.lines(number, entry), default=first)
        return list(range(first, last + 1))


def _open(line):
    """What nothing was drawn from yet, in stock units."""
    left = line.get("RemainingOpenInventoryQuantity")
    return flt(line.get("InventoryQuantity") if left is None else left)


class _Drawn:
    """What the rows of a document are drawn from in SAP.

    A row here knows what it was made from, which is not always the paper SAP
    wants to hear of. An invoice made from the order, for goods that have come
    since, has to name their receipt: drawn from the order, it would bring them
    in a second time. How much of each is still open, SAP is asked.
    """

    def __init__(self, doc):
        self.doc = doc
        self.returning = cint(doc.get("is_return"))
        self.papers = Papers()
        self.taken = Counter()            # {(number, entry, line): stock units, by the rows before}

    def parts(self, row):
        """[(quantity in stock units, base)]. One row can be for goods that
        came in two lots, and for some that were never on any paper."""
        left, parts = flt(abs(flt(row.qty)) * (flt(row.get("conversion_factor")) or 1), 6), []
        for number, doctype, name, child, named in self._behind(row):
            entry = left > 0 and name and child and is_in_sap(doctype, name)
            if not entry:
                continue
            lines = self.papers.of_row(number, doctype, name, entry, child)
            if named and self.doc.doctype == "Purchase Receipt" and number == SUPPLIER_INVOICE \
                    and not self.papers.is_reserve(entry):
                raise SAPError(f"SAP took the goods on {self.doc.name} in with {name}, the invoice for them.")
            for line in lines:
                there = self._left(number, entry, line, named)
                # The row names this one. If that is more than it has left, SAP says so.
                take = left if named and line == lines[-1] else min(left, there)
                if number == PURCHASE_ORDER and take > there:
                    take -= min(take - there, _went_back(child))
                if take <= 0:
                    continue
                self.taken[number, entry, line] += take
                left = flt(left - take, 6)
                parts.append((take, {"BaseType": number, "BaseEntry": entry, "BaseLine": line}))
        return parts + ([(left, {})] if left > 0 else [])

    def _left(self, number, entry, number_of_line, named):
        line = self.papers.lines(number, entry).get(number_of_line) or {}
        if number != SUPPLIER_INVOICE and line.get("LineStatus") == "bost_Close":
            return 0
        if number == GOODS_RECEIPT and cint(line.get("BaseType")) == SUPPLIER_INVOICE:
            return 0                            # billed before it came
        if not named:
            if number == SUPPLIER_INVOICE and not self.papers.is_reserve(entry):
                return 0                        # its goods have come
            if number == GOODS_RETURN and cint(line.get("BaseType")) == GOODS_RECEIPT:
                return 0                        # went back before they were billed: there is nothing to credit
        return flt(_open(line) - self.taken[number, entry, number_of_line], 6)

    def _behind(self, row):
        """(SAP's number for it, doctype, name, row, whether the row here names
        it itself), the surest first."""
        against, billed_only = self.doc.get("return_against"), not cint(self.doc.get("update_stock"))
        if self.doc.doctype == "Purchase Receipt" and self.returning:
            # SAP is done with a receipt that has been billed. What goes back
            # after that goes on its own, and the credit note is drawn from it.
            yield GOODS_RECEIPT, "Purchase Receipt", against, row.get("purchase_receipt_item"), False
        elif self.doc.doctype == "Purchase Receipt":
            yield (SUPPLIER_INVOICE, "Purchase Invoice", row.get("purchase_invoice"),
                   row.get("purchase_invoice_item"), True)
            # Billed before it came: the invoice has used up the order.
            for name, child in self._before("Purchase Invoice", "po_detail", row.get("purchase_order_item"),
                                            "AND paper.update_stock = 0 AND IFNULL(item.pr_detail, '') = ''"):
                yield SUPPLIER_INVOICE, "Purchase Invoice", name, child, False
            yield PURCHASE_ORDER, "Purchase Order", row.get("purchase_order"), row.get("purchase_order_item"), True
        elif self.doc.doctype == "Purchase Invoice" and self.returning:
            receipt = row.get("purchase_receipt")
            if receipt and cint(frappe.db.get_value("Purchase Receipt", receipt, "is_return")):
                yield GOODS_RETURN, "Purchase Receipt", receipt, row.get("pr_detail"), True
            for name, child in self._before("Purchase Receipt", "purchase_receipt_item",
                                            billed_only and row.get("pr_detail"), is_return=1):
                yield GOODS_RETURN, "Purchase Receipt", name, child, False
            yield SUPPLIER_INVOICE, "Purchase Invoice", against, row.get("purchase_invoice_item"), True
        elif self.doc.doctype == "Purchase Invoice":
            yield GOODS_RECEIPT, "Purchase Receipt", row.get("purchase_receipt"), row.get("pr_detail"), True
            for name, child in self._before("Purchase Receipt", "purchase_order_item",
                                            billed_only and not row.get("pr_detail") and row.get("po_detail")):
                yield GOODS_RECEIPT, "Purchase Receipt", name, child, False
            yield PURCHASE_ORDER, "Purchase Order", row.get("purchase_order"), row.get("po_detail"), True

    def _before(self, doctype, field, value, more="", is_return=0):
        """[(name, row)] of the other papers for the same goods, oldest first.
        Only those made before this one: a later one looks at this one, and
        each would wait for the other."""
        return frappe.db.sql(
            f"""SELECT item.parent, item.name FROM `tab{doctype} Item` item
                JOIN `tab{doctype}` paper ON paper.name = item.parent
                WHERE item.`{field}` = %(value)s AND paper.docstatus = 1 AND paper.is_return = %(is_return)s
                  AND paper.creation < %(before)s {more}
                ORDER BY paper.creation, item.idx""",
            {"value": value, "is_return": is_return, "before": self.doc.creation}) if value else ()

    def never_came(self, line):
        """Whether this credits goods that were billed and never received:
        then there is nothing that could go back."""
        if line.get("BaseType") != SUPPLIER_INVOICE or not self.papers.is_reserve(line["BaseEntry"]):
            return False
        return _open(self.papers.lines(SUPPLIER_INVOICE, line["BaseEntry"]).get(line["BaseLine"]) or {}) > 0


def _went_back(child):
    """How much of an order's row was returned, in stock units.

    ERPNext takes that much in again on the same order. SAP does not open an
    order again for it: what replaces those goods has no order there."""
    row = frappe.db.get_value("Purchase Order Item", child, ["returned_qty", "conversion_factor"], as_dict=True)
    return flt(row.returned_qty) * (flt(row.conversion_factor) or 1) if row else 0


def _receipts_are_known():
    """Whether goods receipts go over at all, one way or the other. Where not,
    SAP takes goods in with the invoice for them."""
    return direction("goods_receipts") != OFF


def _lines(doc, drawn):
    """[(row here, line there)]"""
    sap_items = _assert_items_in_sap(doc)
    gross = any(cint(tax.get("included_in_print_rate")) for tax in doc.get("taxes") or [])
    vat_group = _vat_group(doc)
    moving = doc.doctype != "Purchase Invoice" or cint(doc.get("update_stock"))
    pairs = []
    for row in doc.get("items"):
        batches = _batches(doc, row)
        quantity, per_unit, unit = _in_sap_units(row, sap_items[row.item_code], bool(batches))
        warehouse = _sap_warehouse(row.get("warehouse"), required=bool(_is_stock(row) and moving),
                                   context="receiving")
        parts = drawn.parts(row)
        whole = sum(part for part, _base in parts)
        for part, base in parts:
            line = {
                "ItemCode": row.item_code,
                "Quantity": quantity if len(parts) == 1 else flt(quantity * part / whole, 6),
                "PriceAfterVAT" if gross else "UnitPrice": flt(row.rate) / per_unit,
                **unit,
                **base,
                **dimension_for(row.get("cost_center")),
            }
            if vat_group:
                line["VatGroup"] = vat_group
            if warehouse:
                line["WarehouseCode"] = warehouse
            if row.get("schedule_date") and doc.doctype == "Purchase Order":
                line["ShipDate"] = _sap_date(row.schedule_date)
            held = _off(batches, part)
            if held and (moving or base.get("BaseType") not in (GOODS_RECEIPT, GOODS_RETURN)):
                line["BatchNumbers"] = _with_dates(held, row)
            pairs.append((row, line))
    _number_the_rows(doc, pairs)
    return pairs


def _number_the_rows(doc, pairs):
    """Where a row goes as more than one line, or as none, the rows have to
    keep which are theirs: what is drawn from them later names a line."""
    first = {}
    for number, (row, _line) in enumerate(pairs, 1):
        first.setdefault(row.name, number)
    one_each = len(pairs) == len(first) == len(doc.get("items"))
    wrong = {row: number for row in doc.get("items")
             if cint(row.get("custom_sap_line")) != (number := 0 if one_each else first.get(row.name, 0))}
    for row, number in wrong.items():
        frappe.db.set_value(row.doctype, row.name, "custom_sap_line", number, update_modified=False)
        row.custom_sap_line = number
    if wrong:
        frappe.db.commit()                      # before it goes: an answer can get lost


def _is_stock(row):
    return cint(frappe.get_cached_value("Item", row.item_code, "is_stock_item"))


def _batches(doc, row):
    """The batches of a row. An invoice here need not name them. Where it moves
    the goods over there, it is told those of the receipt."""
    batches = _batch_numbers_for_row(row)
    if batches or doc.doctype != "Purchase Invoice" or cint(doc.get("update_stock")) or _receipts_are_known():
        return batches
    moved = _moved_with(doc, row)
    return _batch_numbers_for_row(moved) if moved else []


def _moved_with(doc, row):
    """The row of the goods receipt, or return, that an invoice row is for."""
    which = {"purchase_receipt_item" if cint(doc.get("is_return")) else "name": row.get("pr_detail"), "docstatus": 1}
    name = row.get("pr_detail") and frappe.db.get_value("Purchase Receipt Item", which, "name")
    return frappe.get_doc("Purchase Receipt Item", name) if name else None


def _off(batches, quantity):
    """Take this many stock units off a row's batches."""
    taken = []
    for batch in batches:
        part = min(batch["Quantity"], quantity)
        if part > 0:
            taken.append({**batch, "Quantity": part})
            batch["Quantity"] = flt(batch["Quantity"] - part, 6)
            quantity = flt(quantity - part, 6)
    return taken


def _vat_group(doc):
    """SAP's input VAT group for the template on a buying document, or None:
    then SAP takes the one of the item or the supplier."""
    template = doc.get("taxes_and_charges")
    return next((code for code, name in _vat_templates() if name == template), None) if template else None


def _vat_templates():
    """[(VAT group, the template mapped to it)] for buying."""
    return [((row.sap_tax_code or "").strip(), row.erpnext_purchase_tax_template)
            for row in get_settings().get("tax_mappings") or []
            if row.get("erpnext_purchase_tax_template") and row.get("category") != "bovcOutputTax"]


def _header(doc, date, due, number):
    payload = {
        "CardCode": card_code("Supplier", doc.supplier),
        "DocDate": _sap_date(date),
        "DocDueDate": _sap_date(due or date),
        "Comments": origin_text(doc.name)[:254],
    }
    if number:
        payload["NumAtCard"] = str(number)[:100]
    _set_currency(payload, doc)
    discount = _document_discount(doc)
    if discount:
        payload["DiscountPercent"] = discount
    return payload


def build_order(doc):
    return {**_header(doc, doc.transaction_date, doc.get("schedule_date"), doc.get("order_confirmation_no")),
            "DocumentLines": [line for _row, line in _lines(doc, _Drawn(doc))]}


def _verify_invoice(doc, result):
    if cint(doc.get("is_paid")) and flt(doc.get("paid_amount")):
        log_sap("Push", "Warning", INVOICES.entity, doc.doctype, doc.name, result.get("DocEntry"), message=(
            f"{doc.name} was paid on the spot, and an invoice in SAP has no payment on it. Invoice "
            f"{result.get('DocNum')} stands open there until one is entered."))
    _verify_total(doc, result)


def _verify_receipt(doc, result):
    if any(flt(row.get("rejected_qty")) for row in doc.get("items")):
        log_sap("Push", "Warning", RECEIPTS.entity, doc.doctype, doc.name, result.get("DocEntry"), message=(
            f"Some of the goods on {doc.name} were rejected. SAP was told of what was accepted only."))
    _verify_total(doc, result)


def build_receipt(doc):
    return {**_header(doc, doc.posting_date, None, doc.get("supplier_delivery_note")),
            "DocumentLines": [line for _row, line in _lines(doc, _Drawn(doc))]}


def build_invoice(doc):
    header = _header(doc, doc.posting_date, doc.get("due_date"), doc.get("bill_no"))
    header["TaxDate"] = _sap_date(doc.get("bill_date") or doc.posting_date)
    if _only_charges(doc) or not any(row.item_code for row in doc.get("items")):
        return {**header, "DocType": "dDocument_Service", "DocumentLines": _service_lines(doc)}
    if not all(row.item_code for row in doc.get("items")):
        raise SAPError(f"{doc.name} has items on it and also lines without one. In SAP an invoice is for "
                       "one or the other: make two of it.")
    drawn = _Drawn(doc)
    pairs = _lines(doc, drawn)
    if not cint(doc.get("update_stock")):
        header.update(_without_goods(doc, pairs, drawn))
    return {**header, "DocumentLines": [line for _row, line in pairs]}


def _without_goods(doc, pairs, drawn):
    """Goods do not move here with this invoice, and must not over there."""
    pairs = [(row, line) for row, line in pairs if _is_stock(row)]
    if cint(doc.get("is_return")):
        for row, line in pairs:
            if line.get("BaseType") == GOODS_RETURN or drawn.never_came(line):
                continue
            # Where SAP hears of no returns, this is what tells it of one.
            if _receipts_are_known() or not _moved_with(doc, row):
                line["WithoutInventoryMovement"] = "tYES"
        return {}
    if not _receipts_are_known():
        return {}
    waiting = [row for row, line in pairs if line.get("BaseType") != GOODS_RECEIPT]
    if not waiting:
        return {}
    unknown = list(dict.fromkeys(row.purchase_receipt for row in waiting if row.get("purchase_receipt")))
    if unknown:
        raise SAPError(f"The goods on {doc.name} came with {', '.join(unknown)}, which SAP does not have. It "
                       "would take them in a second time with this invoice: it has to have that receipt first.")
    if len(waiting) < len(pairs):
        raise SAPError(f"{doc.name} is for goods that have come and for goods that have not. In SAP that "
                       "takes two invoices.")
    return {"ReserveInvoice": "tYES"}


# ------------------------------------------- invoices for a service or charge
def _only_charges(doc):
    """What a Landed Cost Voucher makes for each supplier of its charges: the
    goods at no price, and the charges as taxes."""
    return bool(doc.get("taxes")) and not cint(doc.get("update_stock")) and not any(
        flt(row.amount) or row.get("pr_detail") or row.get("po_detail") for row in doc.get("items"))


def _service_lines(doc):
    """A line for each amount, with the account it goes to."""
    if _only_charges(doc):
        # SAP works the VAT out itself, from the group on each line.
        vat = {tax.account_head: code for code, template in reversed(_vat_templates())
               for tax in frappe.get_cached_doc("Purchase Taxes and Charges Template", template).taxes}
        vat_group = next((vat[tax.account_head] for tax in doc.taxes if tax.account_head in vat), None)
        rows = [(tax.description, tax.account_head, tax.tax_amount, tax.get("cost_center"), {})
                for tax in doc.taxes if flt(tax.tax_amount) and tax.account_head not in vat]
    else:
        vat_group = _vat_group(doc)
        rows = [(row.get("item_name") or row.get("description"), row.expense_account, row.amount,
                 row.get("cost_center"), _billed_as(doc, row)) for row in doc.get("items")]
    base = frappe.get_cached_value("Company", doc.company, "default_currency")
    amount_field = "LineTotal" if (doc.get("currency") or base) == base else "RowTotalFC"
    lines = []
    for text, account, amount, cost_center, before in rows:
        line = {
            "ItemDescription": " ".join((text or account or "").split())[:100],
            "AccountCode": _account_code(account),
            amount_field: abs(flt(amount)),
            **before,
            **dimension_for(cost_center),
        }
        if vat_group:
            line["VatGroup"] = vat_group
        lines.append(line)
    if not lines:
        raise SAPError(f"There are no amounts on {doc.name}.")
    return lines


def _billed_as(doc, row):
    """The line of the invoice that a line of a credit note takes back."""
    against, before = doc.get("return_against"), row.get("purchase_invoice_item")
    entry = cint(doc.get("is_return")) and against and before and is_in_sap("Purchase Invoice", against)
    lines = Papers().of_row(SUPPLIER_INVOICE, "Purchase Invoice", against, entry, before) if entry else []
    return {"BaseType": SUPPLIER_INVOICE, "BaseEntry": entry, "BaseLine": lines[0]} if lines else {}


# ------------------------------------------------------------- registered
def _by_remark(doc):
    return f"Comments eq {odata_text(origin_text(doc.name))}"


def _ours(doc):
    """Not the two sides of one company, nor goods made by somebody else from
    our materials: SAP has other papers for those."""
    return not cint(doc.get("is_subcontracted")) and not cint(doc.get("is_internal_supplier"))


def _of_goods(doc):
    stores = {row.get("warehouse") for row in doc.get("items") if row.get("warehouse")}
    return _ours(doc) and (not stores or _in_step(stores))


for _doctype, _label, _entity, _return, _build, _field, _applies, _verify in (
        ("Purchase Order", "Purchase Order", ORDERS.entity, "", build_order, "purchase_orders", _of_goods,
         _verify_total),
        ("Purchase Receipt", "Goods Receipt", RECEIPTS.entity, RETURNS.entity, build_receipt, "goods_receipts",
         _of_goods, _verify_receipt),
        ("Purchase Invoice", "Supplier Invoice", INVOICES.entity, CREDIT_NOTES.entity, build_invoice,
         "supplier_invoices", lambda doc: _ours(doc) and doc.get("is_opening") != "Yes", _verify_invoice)):
    register(Flow(
        doctype=_doctype,
        label=_label,
        endpoint=lambda doc, one=_entity, back=_return: back if cint(doc.get("is_return")) else one,
        build=_build,
        applies=_applies,
        automatic=lambda doc, field=_field: to_sap(field),
        blocked=lambda doc, field=_field: not_sent(field),
        find=_by_remark,
        find_fields=DOCUMENT_FIELDS + (",DocumentStatus" if _doctype == "Purchase Order" else ""),
        closes=_doctype == "Purchase Order",
        verify=_verify,
    ))
