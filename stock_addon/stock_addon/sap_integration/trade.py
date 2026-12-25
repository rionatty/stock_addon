# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Documents with lines, copied from SAP: orders, deliveries, goods receipts,
invoices, returns and credit notes, on the selling and the buying side.

They differ in whom they are with, what they are drawn from and whether goods
move; each says so with a Kind (sales_pull.py, purchasing.py). The rest is the
same for all of them and is here:

  * SAP has settled the price, the VAT and the due date. Nothing of that is
    worked out again: no price list, no pricing rule, no payment terms.

  * Every line in SAP says which document and line it was drawn from. The copy
    is linked to the copy of that one, so an order here shows what has been
    delivered and billed over there. ERPNext holds a linked document to the
    one before it — not more than was ordered, the same unit, the same rate of
    exchange. SAP's document stands whether it agrees or not, so where ERPNext
    refuses the links, the copy comes in without them: first without those to
    the orders, which are what it checks most, then without any.

  * A line with several batches becomes a row for each. Every row keeps the
    number of the SAP line it came from (custom_sap_line), which is how the
    next document finds it.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate, nowtime

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    log_sap,
    pushed_from_here,
)
from stock_addon.stock_addon.sap_integration.lookups import (
    account_for,
    company,
    cost_centre_for,
    item_for,
    need_warehouse,
    party_for,
    refuse_unwanted,
    tax_is_in_prices,
    tax_template_for,
    warehouse_for,
)
from stock_addon.stock_addon.sap_integration.pulling import Skip, as_decided_in_sap
from stock_addon.stock_addon.sap_integration.sending import SYNCED

# SAP's object numbers, as a line's BaseType gives them
INVOICE, CREDIT_NOTE, DELIVERY, RETURN, ORDER = 13, 14, 15, 16, 17
SUPPLIER_INVOICE, SUPPLIER_CREDIT, GOODS_RECEIPT, GOODS_RETURN, PURCHASE_ORDER = 18, 19, 20, 21, 22

ORDERS = ("Sales Order", "Purchase Order")


@dataclass(frozen=True)
class Base:
    """A document that this kind can be drawn from."""

    doctype: str
    # Our fields that say so: for the row, and for the document. A return has
    # one document behind it and names it in its header (return_against).
    row: str
    parent: str = ""
    # What its rows know of the documents before it: (its field, ours).
    further: tuple = ()
    is_return: int | None = None
    # Where it is not here, or does not know, SAP's own copy of it says what it
    # was drawn from.
    entity: str = ""
    # The row is the one that a row of another document points to: (that
    # doctype, its field for the row, and for the document).
    via: tuple = ()


@dataclass(frozen=True)
class Kind:
    entity: str                           # what SAP calls it
    doctype: str
    called: str                           # what people call it
    party_type: str
    bases: dict = field(default_factory=dict)       # {SAP object number: Base}
    is_return: int = 0
    date: str = "posting_date"
    # Always goods from or to a warehouse, whatever else is said.
    of_goods: bool = False
    header: Callable | None = None        # (doc, row): what only this kind has
    prefix: str = ""                      # see sending.Flow

    @property
    def buying(self):
        return self.party_type == "Supplier"

    @property
    def sign(self):
        return -1 if self.is_return else 1


# ------------------------------------------------------------ bringing it in
def already_here(kind, docentry):
    which = {"custom_sap_docentry": f"{kind.prefix}{cint(docentry)}"}
    if frappe.get_meta(kind.doctype).has_field("is_return"):
        which["is_return"] = kind.is_return
    return frappe.db.exists(kind.doctype, which)


def refuse_known(kind, row, origin=None):
    """`origin`: the document here that SAP's one names as its source. SAP
    copies such a reference from an order to its delivery and from an invoice
    to its credit note, so it counts only where it names one of this kind."""
    docentry = cint(row.get("DocEntry"))
    if already_here(kind, docentry):
        raise Skip(_("already here"))
    if origin:
        returns = ["is_return"] if frappe.get_meta(kind.doctype).has_field("is_return") else []
        ours = frappe.db.get_value(kind.doctype, origin, ["name", *returns], as_dict=True)
        if ours and cint(ours.get("is_return")) == kind.is_return:
            raise Skip(_("originated in ERPNext"))
    if pushed_from_here(kind.entity, docentry, origin):
        raise Skip(_("sent from here a moment ago"))


def bring_in(kind, row, origin=None, moves_stock=False):
    """One SAP document as a submitted one here. Returns (doctype, name).

    `moves_stock`: whether goods move here along with it, or how to tell."""
    refuse_unwanted(row)
    refuse_known(kind, row, origin)
    party = party_for(kind.party_type, row.get("CardCode"))
    if callable(moves_stock):
        moves_stock = moves_stock(row)

    links, refused = Links(kind), None
    while True:
        frappe.db.savepoint("sap_document")
        try:
            name = _make(kind, row, party, links, moves_stock)
            break
        except SAPError:
            raise                       # SAP went away halfway: tried again later
        except frappe.ValidationError as refusal:
            if not links or not links.names:
                raise
            frappe.db.rollback(save_point="sap_document")
            frappe.clear_messages()
            links, refused = links.without_orders(), (sorted(links.names | links.orders), str(refusal)[:400])
    if refused:
        log_sap("Pull", "Warning", kind.entity, kind.doctype, name, message=(
            f"{name} {'is not linked to the order' if links else 'stands on its own'}. SAP's {kind.called} "
            f"{row.get('DocNum')} was drawn from {', '.join(refused[0])}, but ERPNext would not link them: "
            f"{refused[1]}"))
    check_total(kind, name, row)
    return kind.doctype, name


def bring_in_credit_note(kind, goods, row, origin, by_invoices, by_notes):
    """A credit note, and the goods that go back with it.

    They go the way they came: with the credit note where the invoice moved
    them, and where a delivery or goods receipt did, with a return of that
    one. That is a second document here, of the Kind `goods`.

    `by_invoices`: whether invoices move stock here, where the one it is for
    does not say. `by_notes`: whether deliveries, or receipts, are copied."""
    invoiced = next(number for number, base in goods.bases.items() if base.via)
    went_before = set(kind.bases) - {invoiced}
    lines = goods_lines(row)
    moved = [line for line in lines if cint(line.get("BaseType")) not in went_before
             and line.get("WithoutInventoryMovement") != "tYES"]
    entries = {str(cint(line.get("BaseEntry"))) for line in moved
               if cint(line.get("BaseType")) == invoiced and line.get("BaseEntry") is not None}
    invoices = frappe.get_all(
        kind.doctype, fields=["name", "update_stock"],
        filters={"custom_sap_docentry": ("in", list(entries)), "docstatus": 1, "is_return": 0}) if entries else []
    with_it = all(cint(invoice.update_stock) for invoice in invoices) if invoices else by_invoices

    made = bring_in(kind, row, origin, with_it and len(moved) == len(lines) and kept_here(moved))
    if moved and not with_it and by_notes and invoices and Links(goods).lead_to_any(moved):
        bring_in(goods, dict(row, DocumentLines=moved), moves_stock=True)
    elif with_it and moved and len(moved) < len(lines) and kept_here(moved):
        log_sap("Pull", "Warning", kind.entity, *made, message=(
            f"SAP {kind.called} {row.get('DocNum')} is for a return and also moves goods itself. ERPNext "
            "cannot do both with one document: put those goods right with a Stock Entry."))
    return made


def goods_lines(row):
    """The lines of a SAP document that are for items."""
    return [] if row.get("DocType") == "dDocument_Service" else [
        line for line in row.get("DocumentLines") or [] if (line.get("ItemCode") or "").strip()]


def kept_here(lines):
    """Whether the stock of these warehouses is kept here at all."""
    return bool(lines) and all(warehouse_for(line.get("WarehouseCode")) for line in lines)


def numbering(doctype, name, rows):
    """{row: (first, last)}: which lines of SAP's document each row of this one
    is, counted from 0. A last of None is as far as they go.

    `rows`: its rows, in order. In a copy of SAP's document every row has the
    number of the line it was made of. One that was sent has a line for each
    row, unless a row took several or none (see purchasing._Drawn): each has
    the number of its first line then."""
    numbered = [row for row in rows if cint(row.get("custom_sap_line"))]
    if not numbered:
        return {row.name: (row.idx - 1, row.idx - 1) for row in rows}
    copied, found = cint(frappe.db.get_value(doctype, name, "custom_from_sap")), {}
    for row, following in zip(numbered, [*numbered[1:], None]):
        first = cint(row.custom_sap_line) - 1
        found[row.name] = (first, first if copied else cint(following.custom_sap_line) - 2 if following else None)
    return found


def lower_the_invoice(doc):
    """SAP takes a credit note off the invoice it was drawn from. ERPNext
    leaves both open unless told otherwise."""
    if doc.meta.has_field("update_outstanding_for_self"):
        doc.update_outstanding_for_self = 0 if doc.return_against else 1


def _make(kind, row, party, links, moves_stock):
    doc = frappe.new_doc(kind.doctype)
    doc.set(kind.party_type.lower(), party)
    doc.company = company()
    doc.set(kind.date, str(row.get("DocDate"))[:10])
    # SAP has settled the price already.
    doc.ignore_pricing_rule = 1
    _currency(doc, row)
    if doc.meta.has_field("is_return"):
        doc.is_return = kind.is_return
    if doc.meta.has_field("set_posting_time"):
        doc.set_posting_time = 1
    if doc.meta.has_field("update_stock"):
        doc.update_stock = 1 if moves_stock else 0
    if doc.meta.has_field("due_date") and not kind.is_return:
        _due_date(doc, row)

    # The discount SAP gave on the whole document, on top of its lines.
    if flt(row.get("DiscountPercent")):
        doc.apply_discount_on = "Net Total"
        doc.additional_discount_percentage = flt(row.get("DiscountPercent"))

    tax = _Tax(kind, row, doc, links)
    for line in row.get("DocumentLines") or []:
        if row.get("DocType") == "dDocument_Service":
            doc.append("items", _service_line(kind, line, doc, tax.included))
            continue
        for item_row in _item_rows(kind, line, links, tax.price_field, moves_stock):
            if kind.doctype == "Purchase Order":
                item_row["schedule_date"] = not_before(line.get("ShipDate") or row.get("DocDueDate"),
                                                       doc.transaction_date)
            doc.append("items", item_row)
    if not doc.get("items"):
        raise ValueError("no usable lines")
    for tax_row in tax.rows():
        doc.append("taxes", tax_row)
    doc.taxes_and_charges = tax.template
    if kind.is_return and links:
        _return_against(kind, doc, links)

    if kind.header:
        kind.header(doc, row)
    doc.custom_sap_docentry = f"{kind.prefix}{cint(row.get('DocEntry'))}"
    doc.custom_sap_docnum = str(row.get("DocNum") or "")
    doc.custom_sap_sync_status = SYNCED
    doc.custom_from_sap = 1
    if doc.meta.has_field("remarks"):
        doc.remarks = _("From SAP {0} #{1}").format(kind.called, row.get("DocNum") or row.get("DocEntry"))

    doc.flags.ignore_permissions = True
    with as_decided_in_sap(doc):
        doc.insert(ignore_permissions=True)
        # What ERPNext gives every new document of these, and this one does not have.
        if doc.meta.has_field("payment_terms_template"):
            doc.payment_terms_template = None
        if not tax.charged:
            doc.taxes_and_charges = None
            doc.set("taxes", [])
        doc.submit()
    return doc.name


def _currency(doc, row):
    currency = (row.get("DocCurrency") or "").strip()
    if currency and len(currency) == 3:
        doc.currency = currency
        if flt(row.get("DocRate")):
            doc.conversion_rate = flt(row.get("DocRate"))


def _rate_of(doc):
    """What one of the document's currency is worth, 1 for the company's own."""
    if doc.get("currency") and doc.currency != frappe.get_cached_value(
            "Company", doc.company, "default_currency"):
        return flt(doc.conversion_rate) or 1
    return 1


def _due_date(doc, row):
    # Left to itself ERPNext would take the party's payment terms, and refuse
    # a due date later than those give.
    doc.ignore_default_payment_terms_template = 1
    doc.due_date = max(str(row.get("DocDueDate") or "")[:10], str(doc.posting_date))
    doc.append("payment_schedule", {"due_date": doc.due_date, "invoice_portion": 100})


def _return_against(kind, doc, links):
    """A return is against one document, or else against none."""
    if len(links.returned) != 1:
        for item in doc.get("items"):
            for base in kind.bases.values():
                if not base.parent:
                    item.set(base.row, None)
        return
    doc.return_against = next(iter(links.returned))
    before = frappe.db.get_value(
        kind.doctype, doc.return_against, ["posting_date", "posting_time"], as_dict=True)
    doc.posting_time = nowtime()
    if before and getdate(before.posting_date) == getdate(doc.posting_date):
        # Goods cannot come back before they went, not by a minute either.
        doc.posting_time = max(_clock(doc.posting_time), _clock(before.posting_time, later=1))


def _clock(time, later=0):
    """hh:mm:ss, `later` seconds on but still the same day."""
    clock = datetime.strptime(str(time).split(".")[0].zfill(8), "%H:%M:%S")
    return max(clock, min(clock + timedelta(seconds=later), clock.replace(hour=23, minute=59, second=59))
               ).strftime("%H:%M:%S")


# ----------------------------------------------------------------- the lines
def _item_rows(kind, line, links, price_field, moves_stock):
    """The rows of one SAP line: one, or one for each batch and for each row
    it was drawn from."""
    item = item_for(line.get("ItemCode"))
    unit = quantity_and_rate(line, item, price_field)
    if not unit.qty:
        return
    goods = cint(frappe.get_cached_value("Item", item, "is_stock_item"))
    find = need_warehouse if goods and (moves_stock or kind.of_goods) else warehouse_for
    batches = _batches(line, item, unit) if goods and moves_stock else [(None, unit.qty)]

    shared = {
        "item_code": item,
        "warehouse": find(line.get("WarehouseCode")),
        "uom": unit.uom,
        "conversion_factor": unit.factor,
        "rate": unit.rate,
        # The list price is given as well, or ERPNext looks one up and charges
        # it for a line SAP gave away free.
        "price_list_rate": unit.rate,
        "custom_sap_line": cint(line.get("LineNum")) + 1,
    }
    cost_centre = cost_centre_for(line)
    if cost_centre:
        shared["cost_center"] = cost_centre
    if moves_stock:
        # What came here without a cost has none to give when it leaves.
        shared["allow_zero_valuation_rate"] = 1

    for batch, quantity in batches:
        held = {"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}
        parts = links.parts(line, item, batch, quantity, unit) if links else [(quantity, {})]
        for part, link in parts:
            yield {**shared, **held, **link, "qty": kind.sign * part}


def quantity_and_rate(line, item, price_field):
    """The line's quantity and price in a unit this item has here: qty, rate,
    uom, factor. SAP's prices are after the line's own discount."""
    quantity, rate = flt(line.get("Quantity")), flt(line.get(price_field))
    stock_uom = frappe.get_cached_value("Item", item, "stock_uom")

    named = (line.get("UoMCode") or "").strip()
    factor = flt(frappe.db.get_value(
        "UOM Conversion Detail", {"parent": item, "parenttype": "Item", "uom": named},
        "conversion_factor")) if named and named != stock_uom else 0
    if factor:
        return frappe._dict(qty=quantity, rate=rate, uom=named, factor=factor, stock_uom=stock_uom)
    in_stock_units = flt(line.get("InventoryQuantity"))
    if in_stock_units and in_stock_units != quantity:
        # A unit ERPNext does not have on this item: count it in stock units,
        # or five cartons arrive as five pieces.
        rate = rate * quantity / in_stock_units
        quantity = in_stock_units
    # Always said: a line without a unit gets the item's selling or buying one.
    return frappe._dict(qty=quantity, rate=rate, uom=stock_uom, factor=1, stock_uom=stock_uom)


def _batches(line, item, unit):
    """[(batch, quantity)] in the unit of the line, which is changed to the
    stock unit where a batch does not come to whole ones of it."""
    from stock_addon.stock_addon.sap_integration.stock_pull import _ensure_batch
    held = [batch for batch in line.get("BatchNumbers") or [] if flt(batch.get("Quantity"))]
    if not held or not cint(frappe.get_cached_value("Item", item, "has_batch_no")):
        return [(None, unit.qty)]

    # SAP counts batches in the stock unit.
    if any(abs(flt(batch["Quantity"]) / unit.factor - round(flt(batch["Quantity"]) / unit.factor)) > 1e-6
           for batch in held):
        unit.update(qty=unit.qty * unit.factor, rate=unit.rate / unit.factor, uom=unit.stock_uom, factor=1)
    client = SAPClient()
    return [(_ensure_batch(item, batch, client), flt(batch["Quantity"]) / unit.factor) for batch in held]


def _service_line(kind, line, doc, with_tax):
    """A line of a SAP service document: a description and an account, no item."""
    amount = flt(line.get("LineTotal")) + (flt(line.get("TaxTotal")) if with_tax else 0)
    amount /= _rate_of(doc)                             # SAP totals are in its own currency
    text = (line.get("ItemDescription") or "").strip() or _("Service")
    account, default = (("expense_account", "default_expense_account") if kind.buying
                        else ("income_account", "default_income_account"))
    row = {
        "item_name": text[:140],
        "description": text,
        "qty": kind.sign,
        "uom": _ensure_uom("Nos"),
        "conversion_factor": 1,
        "price_list_rate": amount,
        "rate": amount,
        account: (account_for(line.get("AccountCode"))
                  or frappe.get_cached_value("Company", doc.company, default)),
        "custom_sap_line": cint(line.get("LineNum")) + 1,
    }
    cost_centre = cost_centre_for(line)
    return {**row, "cost_center": cost_centre} if cost_centre else row


def _ensure_uom(name):
    from stock_addon.stock_addon.sap_integration.masters import _ensure_uom
    return _ensure_uom(name)


# ------------------------------------------------------------ what it is from
class Links:
    """Finds the rows here that a SAP document was drawn from, line by line.

    `to_orders`: whether it is linked to the orders behind it as well."""

    def __init__(self, kind, to_orders=True):
        self.kind, self.to_orders = kind, to_orders
        self.names = set()                # every document its rows were drawn from
        self.orders = set()               # every order it is linked to
        self.returned = set()             # what a return is against
        self._rows, self._there, self._open = {}, {}, {}

    def without_orders(self):
        """To try again without the orders. None where that was tried already,
        or where nothing else is linked."""
        again = self.to_orders and self.orders and self.names - self.orders
        return Links(self.kind, to_orders=False) if again else None

    def lead_to_any(self, lines):
        """Whether any of SAP's lines was drawn from something that is here."""
        return any(self._behind(line, item_for(line.get("ItemCode")))[1] for line in lines)

    def have_tax_on_top(self, lines):
        """Whether the document here that these lines were drawn from has its
        prices without the tax."""
        for line in lines:
            code = (line.get("ItemCode") or "").strip()
            base, rows = self._behind(line, item_for(code)) if code else (None, [])
            if rows:
                return not tax_is_in_prices(frappe.get_doc(base.doctype, rows[0].parent))
        return False

    def parts(self, line, item, batch, quantity, unit):
        """[(quantity, link)]: which rows this quantity was drawn from, and
        what is left over with no link at all."""
        base, rows = self._behind(line, item)
        rows = [row for row in rows if self.kind.is_return or row.uom == unit.uom]
        # The same batch first: that is the one that comes back.
        rows.sort(key=lambda row: (bool(batch) and row.get("batch_no") != batch, row.idx))

        left, parts = flt(quantity * unit.factor, 6), []
        for row in rows:
            take = min(left, row.left)
            if take <= 0:
                continue
            row.left, left = flt(row.left - take, 6), flt(left - take, 6)
            parts.append((take, self._link(base, row)))
        if left > 0 and parts and left < 0.01:
            # Two thirds of a carton, rounded in two different places.
            parts[-1] = (parts[-1][0] + left, parts[-1][1])
        elif left > 0:
            parts.append((left, {}))
        if len(parts) == 1:
            return [(quantity, parts[0][1])]
        return [(flt(take / unit.factor, 6), link) for take, link in parts]

    def _link(self, base, row):
        self.names.add(row.parent)
        if not base.parent:
            self.returned.add(row.parent)
        link = {base.row: row.name, **({base.parent: row.parent} if base.parent else {})}
        further = {ours: row.get(theirs) for theirs, ours in base.further if row.get(theirs)}
        order = "purchase_order" if self.kind.buying else (
            "against_sales_order" if "against_sales_order" in further else "sales_order")
        # A closed order would keep out what was delivered on it before.
        if order in further and not (self.to_orders and self._is_open(
                "Purchase Order" if self.kind.buying else "Sales Order", further[order])):
            for name in (order, "so_detail", "po_detail", "purchase_order_item"):
                further.pop(name, None)
        self.orders.update(filter(None, [further.get(order), row.parent if base.doctype in ORDERS else None]))
        return {**link, **further}

    def _is_open(self, doctype, name):
        if name not in self._open:
            status = frappe.db.get_value(doctype, name, "status")
            self._open[name] = status not in ("Closed", "On Hold")
        return self._open[name]

    def _behind(self, line, item):
        """(base, the rows here of the line this one was drawn from)."""
        base, entry = self.kind.bases.get(cint(line.get("BaseType"))), line.get("BaseEntry")
        if not base or entry is None:
            return None, []
        rows = self._rows_of(base, cint(entry), cint(line.get("BaseLine")), item)
        if rows is None and base.entity:
            before = self._in_sap(base.entity, cint(entry)).get(cint(line.get("BaseLine")))
            return self._behind(before, item) if before else (None, [])
        return base, rows or []

    def _rows_of(self, base, entry, number, item):
        """The rows with what is left of each, or None where that document is
        not here, or does not say what was before it."""
        found = base.via[0] if base.via else base.doctype
        parent = self._document(found, entry, base.is_return)
        if not parent:
            return None
        rows = self._children(base, found, parent)
        lines = numbering(found, parent, rows)
        rows = [row for row in rows if row.item_code == item and row.name in lines
                and lines[row.name][0] <= number <= (number if lines[row.name][1] is None else lines[row.name][1])]
        if base.via:
            _doctype, row_field, paper = base.via
            if not any(row.get(paper) for row in rows):
                return None
            wanted = {row.get(row_field) for row in rows}
            rows = [row for name in dict.fromkeys(row.get(paper) for row in rows if row.get(paper))
                    for row in self._children(base, base.doctype, name) if row.name in wanted]
        return rows

    def _document(self, doctype, entry, is_return):
        which = {"custom_sap_docentry": str(entry), "docstatus": 1}
        if is_return is not None:
            which["is_return"] = is_return
        name = frappe.db.get_value(doctype, which, "name")
        # ERPNext draws nothing from a closed or held order. The document
        # matters more than the link.
        if not name or (doctype in ORDERS and not (self.to_orders and self._is_open(doctype, name))):
            return None
        return name

    def _children(self, base, doctype, parent):
        if parent in self._rows:
            return self._rows[parent]
        meta = frappe.get_meta(f"{doctype} Item")
        fields = ["name", "idx", "parent", "item_code", "uom", "stock_qty"]
        fields += [name for name in dict.fromkeys(
            ("custom_sap_line", "batch_no", *base.via[1:],
             *(theirs for theirs, _ours in base.further))) if meta.has_field(name)]
        rows = frappe.get_all(f"{doctype} Item", filters={"parent": parent}, fields=fields, order_by="idx asc")
        drawn = self._drawn(base, [row.name for row in rows]) if doctype == base.doctype else {}
        for row in rows:
            row.left = flt(abs(flt(row.stock_qty)) - drawn.get(row.name, 0), 6)
        self._rows[parent] = rows
        return rows

    def _drawn(self, base, names):
        """How much of each row the documents before this one have taken."""
        table = f"{self.kind.doctype} Item"
        if not names:
            return {}
        rows = frappe.db.sql(
            f"""SELECT `{base.row}`, SUM(stock_qty) FROM `tab{table}`
                WHERE docstatus = 1 AND `{base.row}` IN %(names)s GROUP BY `{base.row}`""",
            {"names": tuple(names)})
        return {name: self.kind.sign * flt(quantity) for name, quantity in rows}

    def _in_sap(self, entity, entry):
        """{line number: line} of a document in SAP, read once per document."""
        if (entity, entry) not in self._there:
            try:
                there = SAPClient().get(f"{entity}({entry})")
            except SAPError as e:
                if not e.refused:
                    raise
                # Not ours to read. The document without its link beats no
                # document.
                there = {}
            self._there[entity, entry] = {
                cint(row.get("LineNum")): row for row in there.get("DocumentLines") or []}
        return self._there[entity, entry]


# ------------------------------------------------------------------- the VAT
class _Tax:
    """The VAT of one SAP document as tax rows here.

    Where all its lines have the same VAT, they are the rows of the template
    mapped to it. Selling prices are taken with the tax in them and the rows
    marked as included, so that the document comes to SAP's own figure however
    the template is set up; buying prices are entered without it.

    But what was sold on an order with the VAT on top has it on top as well.
    ERPNext compares amounts as they stand on the rows: with the tax in them
    more would be billed than was ordered, or credited than was billed.

    Lines with different VAT — soap at 18% and salt at none — have no one
    template that is right for all. Then the rows carry the amounts SAP worked
    out, on the account of the template mapped to each.
    """

    def __init__(self, kind, row, doc, links):
        self.kind, self.row, self.doc = kind, row, doc
        self.groups = {}                                # {VAT group: its VAT}
        for line in row.get("DocumentLines") or []:
            group = (line.get("VatGroup") or "").strip()
            if group:
                self.groups[group] = self.groups.get(group, 0) + flt(line.get("TaxTotal"))
        self.templates = {group: tax_template_for(group, kind.buying) for group in self.groups}
        mapped = set(self.templates.values())
        self.template = next(iter(mapped)) if len(mapped) == 1 else None
        self.mixed = len(mapped) > 1
        self.included = bool(self.template) and not kind.buying and not (
            links and links.have_tax_on_top(row.get("DocumentLines") or []))
        # Without a template there is no tax to be inside.
        self.price_field = "PriceAfterVAT" if self.included else "Price"

    @property
    def charged(self):
        return bool(self.template or flt(self.row.get("VatSum")))

    def rows(self):
        if self.template:
            for tax in self._template(self.template):
                yield {**self._account(tax), "charge_type": tax.charge_type, "rate": tax.rate,
                       "included_in_print_rate": cint(self.included and tax.charge_type != "Actual")}
            return
        if not self.mixed:
            return
        amounts = {}
        for group, amount in self.groups.items():
            template = self.templates[group]
            if amount and template:
                tax = next(iter(self._template(template)), None)
                if tax:
                    amounts.setdefault(tax.account_head, [tax, 0])[1] += amount
        # The document's own figure, shared out as the lines have it: theirs
        # may be from before the discount on the whole.
        whole = sum(self.groups.values())
        total = flt(self.row.get("VatSum")) / _rate_of(self.doc)
        for tax, amount in amounts.values() if whole else ():
            yield {**self._account(tax), "charge_type": "Actual",
                   "tax_amount": self.kind.sign * total * amount / whole}

    def _template(self, name):
        doctype = "Purchase" if self.kind.buying else "Sales"
        return frappe.get_doc(f"{doctype} Taxes and Charges Template", name).taxes

    def _account(self, tax):
        row = {"account_head": tax.account_head, "description": tax.description, "cost_center": tax.cost_center}
        if self.kind.buying:
            row.update(category=tax.category, add_deduct_tax=tax.add_deduct_tax)
        return row


def check_total(kind, name, row):
    """Say so when the ERPNext total or VAT does not match SAP's.

    A missing or wrong tax mapping produces a perfectly valid document for
    the wrong money, and nothing else would ever mention it.
    """
    sap_total, sap_vat = flt(row.get("DocTotal")), flt(row.get("VatSum"))
    ours, our_vat = (abs(flt(value)) for value in frappe.db.get_value(
        kind.doctype, name, ["base_grand_total", "base_total_taxes_and_charges"]))
    if abs(ours - sap_total) <= 1 and abs(our_vat - sap_vat) <= 1:
        return
    side = "Purchase" if kind.buying else "Sales"
    log_sap("Pull", "Warning", kind.entity,
            reference_doctype=kind.doctype, reference_name=name, message=(
                f"{name} totals {ours:,.2f} with {our_vat:,.2f} VAT, but SAP {kind.called} "
                f"{row.get('DocNum')} totals {sap_total:,.2f} with {sap_vat:,.2f} VAT. Usually a line's "
                f"VAT group has no entry in the Tax Mapping table — run 'Sync Taxes' and link the code "
                f"to a {side} Taxes template — or SAP added freight, which is not copied."))


def not_before(date, earliest):
    """A date as ERPNext accepts it: never before the document's own."""
    return max(str(date or "")[:10], str(earliest or nowdate()))
