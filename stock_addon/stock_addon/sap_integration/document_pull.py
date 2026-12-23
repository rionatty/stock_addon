# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP B1 → ERPNext document pull: invoices and customer payments.

Order selling runs the opposite way round from van selling. The order is
pushed to SAP, SAP raises the delivery note against it, and SAP raises
the invoice and takes the money. ERPNext still has to show what each
customer owes and what they have paid, so those two documents come back:

    SAP /Invoices          -> Sales Invoice  (submitted)
    SAP /IncomingPayments  -> Payment Entry  (submitted, and allocated
                              against the invoices SAP says it paid)

Nothing that started here is pulled back. An invoice sent from ERPNext
carries its ERPNext name in NumAtCard, a payment carries it in Remarks,
and both carry their SAP DocEntry on the ERPNext document; any of these is
enough to recognise a round trip. Every pulled document is stamped with
its DocEntry, so the next run skips it, and sending.in_sap() stops that
stamp from being sent back, which would otherwise close the loop into an
endless pair of duplicates.

A document cancelled in SAP is cancelled here too (cancel_what_sap_did).
SAP cancels an invoice by raising a second, opposite document; that one is
not an invoice of its own and is never imported.

Finding what is new, trying again and never importing half a document is
the same for every stream and lives in pulling.py. Documents older than the
Pull Documents From date are dropped here.

Stock is NOT moved by a pulled invoice unless asked for. In this flow
SAP's delivery note is what takes the goods out; mirroring both the
delivery note and the invoice would relieve the same stock twice.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    DATABASE_BUSY,
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    is_cancelled,
    log_sap,
    origin_reference,
    pushed_from_here,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.pulling import SETTINGS, Skip, poll, scan
from stock_addon.stock_addon.sap_integration.sending import (
    CANCELLED,
    CANCELLED_THERE,
    SYNCED,
    entered_in_sap,
    flow_for,
    leave_to_the_other,
    link_to_sap,
)


# ------------------------------------------------------------- lookups
def _since(settings):
    """Oldest document date worth importing.

    Falls back to the go-live date so switching this on does not drag in
    years of SAP history on the first run.
    """
    value = (settings.get("document_pull_from_date")
             or settings.get("go_live_date")
             or nowdate())
    return getdate(value)


def _item_for(sap_code):
    """One definition of "which ERPNext item is this", shared with the
    pricing sync — see masters.resolve_item."""
    from stock_addon.stock_addon.sap_integration.masters import resolve_item
    return resolve_item(sap_code)


def _item_group_filter_note():
    """Why an item might never have arrived, in the words of the setting
    that decided it."""
    groups = (get_settings().get("sap_item_group_codes") or "").strip()
    if groups:
        return (f"'Sync Items' only brings SAP items that are sales items AND in item "
                f"group(s) {groups} — an item outside that filter never arrives. Widen "
                "'SAP Item Group Codes' in SAP Integration Settings, or create the item here")
    return ("'Sync Items' only brings SAP items flagged as sales items — one that is not "
            "will never arrive. Flag it in SAP, or create the item here")


def _customer_for(card_code):
    code = (card_code or "").strip()
    if not code:
        return None
    return (frappe.db.get_value("Customer", {"custom_sap_cardcode": code}, "name")
            or frappe.db.get_value("Customer", code, "name"))


def _warehouse_for(sap_code):
    """ERPNext warehouse for a SAP warehouse code, from the mapping table."""
    code = (sap_code or "").strip()
    if not code:
        return None
    for row in get_settings().get("warehouse_mappings") or []:
        if (row.sap_warehouse_code or "").strip() == code:
            return row.erpnext_warehouse
    return None


def _account_for(sap_code):
    """ERPNext account for a SAP G/L code — the reverse of _account_code."""
    code = (sap_code or "").strip()
    if not code:
        return None
    return (frappe.db.get_value("Account", {"custom_sap_gl_account": code}, "name")
            or frappe.db.get_value("Account", {"account_number": code}, "name"))


def _tax_template_for(vat_group):
    code = (vat_group or "").strip()
    if not code:
        return None
    for row in get_settings().get("tax_mappings") or []:
        if (row.sap_tax_code or "").strip() == code:
            return row.erpnext_tax_template
    return None


def _company():
    return (frappe.defaults.get_user_default("Company")
            or frappe.db.get_single_value("Global Defaults", "default_company")
            or frappe.db.get_value("Company", {}, "name"))


def _too_old(row, since):
    date = str(row.get("DocDate") or "")[:10]
    if not date:
        return False
    try:
        return getdate(date) < since
    except Exception:
        return False


def _refuse_unwanted(row):
    """The reasons that hold for every kind of document."""
    if _too_old(row, _since(get_settings())):
        raise Skip(_("older than the Pull Documents From date"))
    if is_cancelled(row):
        raise Skip(_("cancelled in SAP"))


# ------------------------------------------------------------ invoices
def import_invoice(row):
    """One SAP invoice as a submitted Sales Invoice."""
    docentry = cint(row.get("DocEntry"))
    _refuse_unwanted(row)
    if frappe.db.exists("Sales Invoice", {"custom_sap_docentry": str(docentry), "is_return": 0}):
        raise Skip(_("already here"))
    # NumAtCard carries the ERPNext name on anything sent from here
    origin = (row.get("NumAtCard") or "").strip()
    if origin and frappe.db.exists("Sales Invoice", origin):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here("Invoices", docentry, origin):
        raise Skip(_("sent from here a moment ago"))

    customer = _customer_for(row.get("CardCode"))
    if not customer:
        raise ValueError(_("no ERPNext customer has CardCode {0} — run Sync Customers").format(row.get("CardCode")))

    moves_stock = cint(get_settings().get("pull_invoice_updates_stock"))
    frappe.db.savepoint("sap_invoice")
    try:
        name = _make_sales_invoice(row, customer, moves_stock)
    except SAPError:
        raise                       # SAP went away halfway: tried again later
    except frappe.ValidationError:
        # ERPNext holds an invoice drawn from an order to that order: not
        # more than was ordered, the same unit, the same currency. SAP's
        # invoice stands whether it agrees or not, so take it on its own.
        frappe.db.rollback(save_point="sap_invoice")
        name = _make_sales_invoice(row, customer, moves_stock, link_orders=False)
    _check_total(name, row)
    return "Sales Invoice", name


def _make_sales_invoice(row, customer, moves_stock, link_orders=True):
    doc = frappe.new_doc("Sales Invoice")
    doc.customer = customer
    doc.company = _company()
    doc.posting_date = str(row.get("DocDate"))[:10]
    doc.set_posting_time = 1

    # SAP has settled the price and the due date already. Left to itself
    # ERPNext would work out its own, from the pricing rules and from the
    # customer's payment terms, and refuse a due date later than those give.
    doc.ignore_pricing_rule = 1
    doc.ignore_default_payment_terms_template = 1
    doc.due_date = max(str(row.get("DocDueDate") or "")[:10], doc.posting_date)
    doc.append("payment_schedule", {"due_date": doc.due_date, "invoice_portion": 100})

    currency = (row.get("DocCurrency") or "").strip()
    if currency and len(currency) == 3:
        doc.currency = currency
        if flt(row.get("DocRate")):
            doc.conversion_rate = flt(row.get("DocRate"))

    # SAP's delivery note is what relieves stock in this flow; moving it
    # again here would take the same goods out twice.
    doc.update_stock = 1 if moves_stock else 0

    # The discount SAP gave on the whole document, on top of its lines.
    if flt(row.get("DiscountPercent")):
        doc.apply_discount_on = "Net Total"
        doc.additional_discount_percentage = flt(row.get("DiscountPercent"))

    lines = row.get("DocumentLines") or []
    template = _tax_template_for(next(
        (line.get("VatGroup") for line in lines if (line.get("VatGroup") or "").strip()), None))
    # SAP's price with the tax in it, and the tax rows marked as included, so
    # the invoice comes to SAP's own figure however the template is set up.
    # Without a template there is no tax to be inside.
    price_field = "PriceAfterVAT" if template else "Price"

    orders = _OrderLinks() if link_orders else None
    for line in lines:
        if row.get("DocType") == "dDocument_Service":
            doc.append("items", _service_line(line, doc, with_tax=bool(template)))
            continue
        code = (line.get("ItemCode") or "").strip()
        item = _item_for(code)
        if not item:
            raise ValueError(
                f"item '{code}' is not in ERPNext. {_item_group_filter_note()}")
        doc.append("items", {
            "item_code": item,
            "warehouse": _warehouse_for(line.get("WarehouseCode")),
            **_quantity_and_rate(line, item, price_field),
            **(orders.for_line(line, item) if orders else {}),
        })

    if not doc.get("items"):
        raise ValueError("no usable lines")

    if template:
        doc.taxes_and_charges = template
        for tax in frappe.get_doc("Sales Taxes and Charges Template", template).taxes:
            doc.append("taxes", {
                "charge_type": tax.charge_type,
                "account_head": tax.account_head,
                "description": tax.description,
                "rate": tax.rate,
                "included_in_print_rate": 0 if tax.charge_type == "Actual" else 1,
                "cost_center": tax.cost_center,
            })

    doc.custom_sap_docentry = str(cint(row.get("DocEntry")))
    doc.custom_sap_docnum = str(row.get("DocNum") or "")
    doc.custom_sap_sync_status = SYNCED
    doc.custom_from_sap = 1
    doc.remarks = _("From SAP invoice #{0}").format(row.get("DocNum") or row.get("DocEntry"))

    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    # What ERPNext gives every new invoice, and this one does not have.
    doc.payment_terms_template = None
    if not template and not flt(row.get("VatSum")):
        doc.taxes_and_charges = None
        doc.set("taxes", [])
    doc.submit()
    return doc.name


def _service_line(line, doc, with_tax):
    """A line of a SAP service invoice: a description and an account, no item."""
    amount = flt(line.get("LineTotal")) + (flt(line.get("TaxTotal")) if with_tax else 0)
    if doc.get("currency") and doc.currency != frappe.get_cached_value(
            "Company", doc.company, "default_currency"):
        amount /= flt(doc.conversion_rate) or 1         # SAP totals are in its own currency
    text = (line.get("ItemDescription") or "").strip() or _("Service")
    return {
        "item_name": text[:140],
        "description": text,
        "qty": 1,
        "uom": _ensure_uom("Nos"),
        "conversion_factor": 1,
        "price_list_rate": amount,
        "rate": amount,
        "income_account": (_account_for(line.get("AccountCode"))
                           or frappe.get_cached_value("Company", doc.company, "default_income_account")),
    }


def _ensure_uom(name):
    from stock_addon.stock_addon.sap_integration.masters import _ensure_uom
    return _ensure_uom(name)


def _quantity_and_rate(line, item, price_field):
    """The line's quantity and price in a unit this item has here. Both of
    SAP's prices are after the line's own discount."""
    quantity, rate = flt(line.get("Quantity")), flt(line.get(price_field))
    stock_uom = frappe.get_cached_value("Item", item, "stock_uom")
    unit = {}

    named = (line.get("UoMCode") or "").strip()
    factor = flt(frappe.db.get_value(
        "UOM Conversion Detail", {"parent": item, "parenttype": "Item", "uom": named},
        "conversion_factor")) if named and named != stock_uom else 0
    in_stock_units = flt(line.get("InventoryQuantity"))
    if factor:
        unit = {"uom": named, "conversion_factor": factor}
    elif in_stock_units and in_stock_units != quantity:
        # A unit ERPNext does not have on this item: count it in stock units,
        # or five cartons arrive as five pieces.
        rate = rate * quantity / in_stock_units
        quantity = in_stock_units
        unit = {"uom": stock_uom}
    # The list price is given as well, or ERPNext looks one up and charges it
    # for a line SAP gave away free.
    return {"qty": quantity, "rate": rate, "price_list_rate": rate, **unit}


# SAP's object numbers, as a line's BaseType gives them
SAP_ORDER, SAP_DELIVERY = 17, 15


class _OrderLinks:
    """Finds the ERPNext order behind a SAP invoice line.

    The invoice was drawn from a delivery and the delivery from the order,
    or straight from the order; each line in SAP says which line it came
    from. Linked, the ERPNext order shows as billed and can be closed.
    Without it every order sent to SAP stays "To Deliver and Bill" for good.
    """

    def __init__(self):
        self._deliveries = {}

    def for_line(self, line, item):
        entry, number = self._order_line(line)
        if entry is None:
            return {}
        order = frappe.db.get_value(
            "Sales Order", {"custom_sap_docentry": str(entry), "docstatus": 1},
            ["name", "status"], as_dict=True)
        # ERPNext refuses an invoice against a closed or held order. The
        # invoice matters more than the link.
        if not order or order.status in ("Closed", "On Hold"):
            return {}
        # SAP numbers lines from 0 in the order they were sent.
        so_detail = frappe.db.get_value(
            "Sales Order Item", {"parent": order.name, "idx": cint(number) + 1, "item_code": item}, "name")
        return {"sales_order": order.name, "so_detail": so_detail} if so_detail else {}

    def _order_line(self, line):
        base, entry = cint(line.get("BaseType")), line.get("BaseEntry")
        if entry is None:
            return None, None
        if base == SAP_ORDER:
            return cint(entry), line.get("BaseLine")
        if base == SAP_DELIVERY:
            source = self._delivery(cint(entry)).get(cint(line.get("BaseLine"))) or {}
            if cint(source.get("BaseType")) == SAP_ORDER and source.get("BaseEntry") is not None:
                return cint(source.get("BaseEntry")), source.get("BaseLine")
        return None, None

    def _delivery(self, entry):
        """{line number: line} of a SAP delivery note, read once per invoice."""
        if entry not in self._deliveries:
            try:
                note = SAPClient().get(f"DeliveryNotes({entry})")
            except SAPError as e:
                if not e.refused:
                    raise
                # Not ours to read. An invoice without its order link beats
                # no invoice.
                note = {}
            self._deliveries[entry] = {
                cint(row.get("LineNum")): row for row in note.get("DocumentLines") or []}
        return self._deliveries[entry]


def _check_total(name, row):
    """Say so when the ERPNext total or VAT does not match SAP's.

    A missing or wrong tax mapping produces a perfectly valid invoice for
    the wrong money, and nothing else would ever mention it.
    """
    sap_total, sap_vat = flt(row.get("DocTotal")), flt(row.get("VatSum"))
    ours, our_vat = (flt(value) for value in frappe.db.get_value(
        "Sales Invoice", name, ["base_grand_total", "base_total_taxes_and_charges"]))
    if abs(ours - sap_total) <= 1 and abs(our_vat - sap_vat) <= 1:
        return
    log_sap("Pull", "Warning", "Invoices",
            reference_doctype="Sales Invoice", reference_name=name, message=(
                f"{name} totals {ours:,.2f} with {our_vat:,.2f} VAT, but SAP invoice "
                f"{row.get('DocNum')} totals {sap_total:,.2f} with {sap_vat:,.2f} VAT. Usually a line's "
                "VAT group has no entry in the Tax Mapping table — run 'Sync Taxes' and link the code "
                "to a Sales Taxes template — or the lines have different VAT groups, and only the "
                "first is used here."))


# ------------------------------------------------------------ payments
def import_payment(row):
    """One SAP incoming payment as a submitted Payment Entry."""
    docentry = cint(row.get("DocEntry"))
    _refuse_unwanted(row)
    if (row.get("DocType") or "rCustomer") != "rCustomer":
        raise Skip(_("not a customer payment"))
    if frappe.db.exists("Payment Entry", {"custom_sap_docentry": str(docentry), "payment_type": "Receive"}):
        raise Skip(_("already here"))
    # A payment has no NumAtCard; the push names the ERPNext document in
    # Remarks, which is the only thing on the SAP side that says where it
    # came from.
    origin = origin_reference(row.get("Remarks"))
    if origin and frappe.db.exists("Payment Entry", origin):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here("IncomingPayments", docentry, origin):
        raise Skip(_("sent from here a moment ago"))

    customer = _customer_for(row.get("CardCode"))
    if not customer:
        raise ValueError(_("no ERPNext customer has CardCode {0} — run Sync Customers").format(row.get("CardCode")))
    return "Payment Entry", _make_payment_entry(row, customer)


def _instruments(row):
    """How a SAP payment was paid: [(amount, SAP account)], largest first.

    Cash and transfer are figures on the payment; cheques and cards are
    lists of their own underneath it.
    """
    parts = [
        (flt(row.get("CashSum")), row.get("CashAccount")),
        (flt(row.get("TransferSum")), row.get("TransferAccount")),
    ]
    parts += [(flt(cheque.get("CheckSum")), cheque.get("CheckAccount") or row.get("CheckAccount"))
              for cheque in row.get("PaymentChecks") or []]
    parts += [(flt(card.get("CreditSum")), card.get("CreditAcct"))
              for card in row.get("PaymentCreditCards") or []]
    return sorted((part for part in parts if part[0]), key=lambda part: part[0], reverse=True)


def received(row):
    """What a SAP payment brought in altogether."""
    return sum(amount for amount, _account in _instruments(row))


def _payment_account(row, settings):
    """The ERPNext account the money landed in: the one SAP posted it to,
    with the settings fallback behind it. A payment made in several ways
    goes to the account that took the most of it."""
    for _amount, code in _instruments(row):
        account = _account_for(code)
        if account:
            return account
    return _account_for(settings.get("sap_cash_account"))


def _make_payment_entry(row, customer):
    settings = get_settings()
    amount = received(row)
    if amount <= 0:
        raise ValueError("payment has no cash, cheque, card or transfer amount")

    account = _payment_account(row, settings)
    if not account:
        raise ValueError(
            "no ERPNext account carries the SAP G/L code this payment posted to — "
            "set 'SAP G/L Account' on the bank/cash account, or fill the fallback "
            "in SAP Integration Settings")

    doc = frappe.new_doc("Payment Entry")
    doc.payment_type = "Receive"
    doc.company = _company()
    doc.posting_date = str(row.get("DocDate"))[:10]
    doc.party_type = "Customer"
    doc.party = customer
    doc.paid_to = account
    doc.paid_amount = amount
    doc.received_amount = amount
    doc.reference_no = str(row.get("DocNum") or row.get("DocEntry"))
    doc.reference_date = str(row.get("DocDate"))[:10]

    # Allocate against the invoices SAP applied the money to, so the
    # customer's outstanding here matches theirs. An unallocated payment
    # would leave both the invoice and the payment showing as open.
    #
    # Never more than the invoice still owes here or the payment still has:
    # ERPNext refuses the whole payment for one shilling too much, and SAP
    # rounds in places we do not.
    paid = {}
    for applied in row.get("PaymentInvoices") or []:
        if (applied.get("InvoiceType") or "it_Invoice") == "it_Invoice":    # not a credit note's number
            # An invoice paid in instalments has a line for each; ERPNext
            # takes one line per invoice.
            entry = str(cint(applied.get("DocEntry")))
            paid[entry] = paid.get(entry, 0) + flt(applied.get("SumApplied"))
    left = amount
    for entry, applied in paid.items():
        invoice = frappe.db.get_value(
            "Sales Invoice", {"custom_sap_docentry": entry, "docstatus": 1, "is_return": 0},
            ["name", "outstanding_amount", "payment_terms_template"], as_dict=True)
        for term, owed in _still_owed(invoice) if invoice else ():
            allocated = flt(min(applied, owed, left), 6)
            if allocated <= 0:
                continue
            doc.append("references", {
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice.name,
                "payment_term": term,
                "allocated_amount": allocated,
            })
            applied -= allocated
            left -= allocated

    doc.custom_sap_docentry = str(cint(row.get("DocEntry")))
    doc.custom_sap_docnum = str(row.get("DocNum") or "")
    doc.custom_sap_sync_status = SYNCED
    doc.custom_from_sap = 1
    doc.custom_remarks = 1              # or ERPNext writes its own over this one
    doc.remarks = _("From SAP payment #{0}").format(row.get("DocNum") or row.get("DocEntry"))

    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    if _amounts_certain(doc, row, amount):
        doc.submit()
    else:
        log_sap("Pull", "Warning", "IncomingPayments", "Payment Entry", doc.name, message=(
            f"SAP payment {row.get('DocNum')} involves another currency than the company's. {doc.name} "
            "was left as a draft: check its amounts and exchange rate against SAP, then submit it."))
    return doc.name


def _still_owed(invoice):
    """What is open on an invoice, the way ERPNext wants it paid: [(payment
    term, amount)].

    Payment terms can say "Allocate Payment Based On Payment Terms". ERPNext
    then refuses a payment that does not name the instalment it is for.
    """
    open_amount = flt(invoice.outstanding_amount)
    if not (invoice.payment_terms_template and frappe.db.get_value(
            "Payment Terms Template", invoice.payment_terms_template,
            "allocate_payment_based_on_payment_terms")):
        return [(None, open_amount)]

    parts = []
    for row in frappe.get_all(
            "Payment Schedule", filters={"parenttype": "Sales Invoice", "parent": invoice.name},
            fields=["payment_term", "outstanding"], order_by="due_date asc, idx asc"):
        # A credit note lowers what the invoice owes, not its instalments.
        part = min(flt(row.outstanding), open_amount)
        if part > 0:
            parts.append((row.payment_term, part))
            open_amount -= part
    return parts


def _amounts_certain(doc, row, amount):
    """Whether the payment is worth here exactly what it is worth in SAP.

    With another currency in play that takes a rate, and SAP does not say
    outright which currency the parts of a payment are in. A guess books the
    wrong money.
    """
    company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
    currency = (row.get("DocCurrency") or "").strip()
    if currency and currency != company_currency and flt(row.get("DocRate")) not in (0, 1):
        return False
    return all(abs(flt(doc.get(field)) - amount) <= 1 for field in ("base_paid_amount", "base_received_amount"))


# ------------------------------------------------------- live and by hand
# What the minute tick polls: (switch, SAP entity, how far it has got, how
# one is imported). Invoices before payments, so the payments that settle
# them have something to allocate against.
STREAMS = (
    ("pull_sap_invoices", "Invoices", "last_invoice_docentry", import_invoice),
    ("pull_sap_payments", "IncomingPayments", "last_payment_docentry", import_payment),
)


def _alone(entity):
    """One pull of a kind at a time: the tick, the button and a second click."""
    return single_flight(f"pull:{entity}")


def poll_documents():
    """What is new in SAP since the last time. Returns how many came in."""
    created = 0
    for switch, entity, mark, handle in STREAMS:
        if not integration_enabled(switch):
            continue
        with _alone(entity) as lock:
            if lock.acquired:
                created += poll(entity, mark, handle)
    return created


# --------------------------------------------- cancelled or closed in SAP
#
# Neither shows up in the poll above: cancelling or closing a document in
# SAP changes the one that is there, and its DocEntry is long past the mark.
# These ask the opposite question, "which of the recent ones are cancelled",
# and act on those still standing here. One small read each, every few
# minutes.

RECENT = 200                         # how far back a cancellation is noticed

CANCELLABLE = (
    # SAP entity, ERPNext doctype, which of that doctype it means. Payments
    # first: an invoice with a payment on it cannot be cancelled.
    ("IncomingPayments", "Payment Entry", {"payment_type": "Receive"}),
    ("CreditNotes", "Sales Invoice", {"is_return": 1}),
    ("Invoices", "Sales Invoice", {"is_return": 0}),
    ("Orders", "Sales Order", {}),
)


def cancel_what_sap_did(everything=False):
    """Cancel here what was cancelled in SAP. Returns how many.

    The very first run only marks what it finds ("Cancelled in SAP"). Those
    were cancelled over there before anything carried it over, and somebody
    may have put them right here in another way since. `everything` — the
    pull button — cancels them too.
    """
    client = SAPClient()
    started = frappe.db.get_single_value(SETTINGS, "cancellations_from", cache=False)
    done = marked = 0
    for entity, doctype, which in CANCELLABLE:
        rows = client.get_all(entity, params={
            "$select": "DocEntry,DocNum",
            "$filter": "Cancelled eq 'tYES'",
            "$orderby": "DocEntry desc",
            "$top": RECENT,
        })
        numbers = {str(cint(row.get("DocEntry"))): row.get("DocNum") for row in rows}
        if not numbers:
            continue
        for doc in frappe.get_all(
                doctype, filters=dict(which, docstatus=1, custom_sap_docentry=("in", list(numbers))),
                fields=["name", "custom_sap_docentry", "custom_sap_sync_status"]):
            if doc.custom_sap_sync_status == CANCELLED:
                continue                        # an order, closed for that reason
            if everything or (started and doc.custom_sap_sync_status != CANCELLED_THERE):
                done += _cancel_here(doctype, doc.name, entity, numbers[doc.custom_sap_docentry])
            elif not started:
                _mark_cancelled_there(doctype, doc.name)
                marked += 1
    if not started:
        frappe.db.set_single_value(SETTINGS, "cancellations_from", now_datetime(), update_modified=False)
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        if marked:
            log_sap("Pull", "Warning", "Cancellations", message=(
                f"{marked} document(s) were cancelled in SAP earlier and still stand here. They are "
                "marked 'Cancelled in SAP' and left alone; see them in the SAP Sync Monitor. 'Pull "
                "SAP Documents' cancels them all. From now on this happens by itself."))
        frappe.db.commit()
    return done


def _mark_cancelled_there(doctype, name):
    frappe.db.set_value(doctype, name, "custom_sap_sync_status", CANCELLED_THERE, update_modified=False)


def _cancel_here(doctype, name, entity, docnum):
    doc = frappe.get_doc(doctype, name)
    # Sent twice in the past, and somebody cancelled one of the two: the
    # other still stands for this document.
    if not entered_in_sap(doc):
        flow = flow_for(doc)
        if flow and link_to_sap(doc, flow, entity):
            frappe.db.commit()
            return 0

    doc.flags.cancelled_in_sap = True           # do not send the cancellation back
    doc.flags.ignore_permissions = True
    # Not logged under the entity itself, where a failure means a document
    # that could not be brought in.
    endpoint = f"{entity}/Cancel"
    frappe.db.savepoint("sap_cancel")
    try:
        doc.cancel()
    except DATABASE_BUSY:
        raise
    except Exception as e:
        frappe.db.rollback(save_point="sap_cancel")
        frappe.clear_messages()
        if doctype == "Sales Order" and _close_order(name, docnum, endpoint):
            return 1
        # Marked, so that it is not tried again every few minutes.
        _mark_cancelled_there(doctype, name)
        log_sap("Pull", "Failed", endpoint, doctype, name, doc.custom_sap_docentry, message=(
            f"Document {docnum} was cancelled in SAP, but {name} could not be cancelled here: "
            f"{str(e)[:500]}. Cancel it by hand, or whatever is holding it first."))
        frappe.db.commit()
        return 0
    doc.db_set("custom_sap_sync_status", CANCELLED, update_modified=False)
    log_sap("Pull", "Success", endpoint, doctype, name, doc.custom_sap_docentry,
            f"{name} cancelled here, because SAP cancelled document {docnum}")
    frappe.db.commit()
    return 1


def _close_order(name, docnum, endpoint):
    """An order invoiced in part cannot be cancelled here. What SAP cancelled
    is the rest of it, and closing does the same."""
    order = frappe.get_doc("Sales Order", name)
    if not flt(order.per_billed):
        return False
    order.flags.ignore_permissions = True
    frappe.db.savepoint("sap_close")
    try:
        order.update_status("Closed")
    except DATABASE_BUSY:
        raise
    except Exception:
        frappe.db.rollback(save_point="sap_close")
        frappe.clear_messages()
        return False
    frappe.db.set_value("Sales Order", name, "custom_sap_sync_status", CANCELLED, update_modified=False)
    log_sap("Pull", "Success", endpoint, "Sales Order", name, order.custom_sap_docentry,
            f"SAP cancelled what was left of document {docnum}. {name} has been invoiced in part, "
            "so it was closed here")
    frappe.db.commit()
    return True


CLOSED_WITHIN = 14                   # days back a closed order is noticed


def close_finished_orders():
    """Close the orders SAP has finished with. Returns how many.

    SAP delivers them, so nothing here would ever mark them delivered and
    they would sit in "To Deliver" for good. An invoice cannot be drawn from
    a closed order, so one still short of its invoices is given a day for
    them to arrive.
    """
    rows = SAPClient().get_all("Orders", params={
        "$select": "DocEntry,Cancelled,UpdateDate",
        "$filter": ("DocumentStatus eq 'bost_Close' and "
                    f"UpdateDate ge '{add_days(nowdate(), -CLOSED_WITHIN)}'"),
    })
    closed_on = {str(cint(row.get("DocEntry"))): getdate(str(row.get("UpdateDate"))[:10])
                 for row in rows if row.get("Cancelled") != "tYES"}
    if not closed_on:
        return 0

    done = 0
    for doc in frappe.get_all(
            "Sales Order",
            filters={"docstatus": 1, "custom_sap_docentry": ("is", "set"),
                     "status": ("not in", ["Closed", "Completed", "On Hold"])},
            fields=["name", "custom_sap_docentry", "per_billed"]):
        when = closed_on.get(doc.custom_sap_docentry)
        if not when or (flt(doc.per_billed) < 99.9 and when >= getdate(nowdate())):
            continue
        order = frappe.get_doc("Sales Order", doc.name)
        order.flags.ignore_permissions = True
        order.update_status("Closed")
        done += 1
    if done:
        frappe.db.commit()
    return done


# --------------------------------------------------------------- entry
@frappe.whitelist()
def pull_documents():
    """Both pulls, in order: invoices first so the payments that settle
    them have something to allocate against."""
    frappe.only_for(("System Manager", "Administrator"))
    parts = []
    for switch, entity, _mark, handle in STREAMS:
        if not integration_enabled(switch):
            continue
        with _alone(entity) as lock:
            parts.append(scan(entity, handle) if lock.acquired else
                         _("{0} are being pulled right now — try again in a moment.").format(entity))
    if integration_enabled("pull_cancellations"):
        parts.append(_("Cancelled here because SAP cancelled them: {0}. Orders closed: {1}.").format(
            cancel_what_sap_did(everything=True), close_finished_orders()))
    if not parts:
        return _("Neither invoice nor payment pull is switched on in SAP Integration Settings.")
    return "\n".join(parts)


def mark_entered_in_sap():
    """after_migrate: tick "Entered in SAP" on what was pulled before that
    field existed, or cancelling one of them here would cancel it in SAP.

    A pulled invoice says so in its remarks. ERPNext wrote its own remarks
    over the payments', but only the pull puts SAP's number in both fields.

    And where one of two copies was cancelled before this looked after it,
    settle that the same way.
    """
    pulled = {
        "Sales Invoice": "remarks LIKE 'From SAP invoice #%'",
        "Payment Entry": "payment_type = 'Receive' AND reference_no = custom_sap_docnum",
    }
    for doctype, condition in pulled.items():
        if frappe.db.has_column(doctype, "custom_from_sap"):
            frappe.db.sql(f"""
                UPDATE `tab{doctype}` SET custom_from_sap = 1
                WHERE IFNULL(custom_from_sap, 0) = 0 AND {condition}
                  AND IFNULL(custom_sap_docentry, '') != '' AND IFNULL(custom_sap_docnum, '') != ''
                """)
            for (name,) in frappe.db.sql(f"""
                    SELECT DISTINCT gone.name FROM `tab{doctype}` gone
                    JOIN `tab{doctype}` other ON other.custom_sap_docentry = gone.custom_sap_docentry
                    WHERE gone.docstatus = 2 AND other.docstatus = 1
                      AND IFNULL(gone.custom_sap_docentry, '') != ''
                    """):
                leave_to_the_other(frappe.get_doc(doctype, name))


def scheduled_document_pull():
    """Kept as an entry point. Invoices and payments are now polled by
    realtime_sync.tick along with transfers, so a stale scheduler entry
    pointing here lands in the same place rather than running a second,
    heavier scan beside it."""
    from stock_addon.stock_addon.sap_integration.realtime_sync import tick
    tick()
