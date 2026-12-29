# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Money, both ways: what customers pay, what suppliers are paid, and van cash
that is taken to the bank.

    in SAP               here
    /IncomingPayments    Payment Entry, Receive      <DocEntry>
    /VendorPayments      Payment Entry, Pay          <DocEntry>
    /Deposits            Journal Entry from a cash to a bank account, or a
                         Payment Entry between the two    DEP-<AbsEntry>

A payment is applied to the invoices it was applied to over there, as far as
they are here, so that what each customer and supplier has open is the same.

Cash banked: the vans' money is banked here with a Journal Entry (the Van
Banking Report is made from those). SAP has a document for it, the Deposit,
which books the same two lines. One made in SAP comes in through its journal,
like every other deposit SAP knows — cheques and cards as well as cash — see
accounts.py. That way its cancellation, which SAP shows nowhere on the deposit
itself, arrives too: it is a journal of its own.
"""

from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import cint, flt

from stock_addon.stock_addon.sap_integration.accounts import (
    DEPOSIT,
    DEPOSIT_PREFIX,
    ENTITY,
    cash_banked,
    goes_as_deposit,
    of_kind,
    take_back,
)
from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    log_sap,
    odata_text,
    origin_reference,
    origin_text,
    pushed_from_here,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap, not_sent, switched_off, to_sap
from stock_addon.stock_addon.sap_integration.lookups import (
    account_for,
    company,
    dimension_for,
    party_for,
    refuse_unwanted,
    sap_currency,
)
from stock_addon.stock_addon.sap_integration.partners import card_code
from stock_addon.stock_addon.sap_integration.pulling import (
    Followed,
    Skip,
    Source,
    Stream,
    as_decided_in_sap,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.sending import SYNCED, Flow, goes_first, register
from stock_addon.stock_addon.sap_integration.transactions import _account_code, _sap_date


@dataclass(frozen=True)
class Way:
    """Money in, or money out."""

    entity: str
    payment_type: str
    account: str                          # the Payment Entry field with our own account
    usually: str                          # whose payment it is where SAP does not say


RECEIVED = Way("IncomingPayments", "Receive", "paid_to", "rCustomer")
PAID = Way("VendorPayments", "Pay", "paid_from", "rSupplier")

PARTIES = {"rCustomer": "Customer", "rSupplier": "Supplier"}

# What a payment of theirs is for: the doctype, what SAP calls an invoice and
# a credit note in a payment, and where SAP keeps the invoices.
INVOICES = {
    "Customer": ("Sales Invoice", "it_Invoice", "it_CredItnote", "Invoices"),
    "Supplier": ("Purchase Invoice", "it_PurchaseInvoice", "it_PurchaseCreditNote", "PurchaseInvoices"),
}


def _money_back(party_type, way):
    """Paid to a customer, or received from a supplier."""
    return (party_type == "Customer") != (way is RECEIVED)


# ------------------------------------------------------------- payments: in
def import_payment(row):
    """One SAP incoming payment as a submitted Payment Entry."""
    return _import(row, RECEIVED)


def import_paid(row):
    """One SAP outgoing payment, the same way."""
    return _import(row, PAID)


def _import(row, way):
    docentry = cint(row.get("DocEntry"))
    refuse_unwanted(row)
    party_type = PARTIES.get(row.get("DocType") or way.usually)
    if not party_type:
        # The rent, or a bank charge. SAP's journal of it is what comes in,
        # where that is wanted: see accounts.py.
        raise Skip(_("not the payment of a customer or supplier"))
    if way is RECEIVED and party_type == "Supplier" and not from_sap("supplier_payments"):
        raise Skip(_("not a customer payment"))
    if frappe.db.exists("Payment Entry", {
            "custom_sap_docentry": str(docentry), "payment_type": way.payment_type}):
        raise Skip(_("already here"))
    # A payment has no NumAtCard; the push names the ERPNext document in
    # Remarks, which is the only thing on the SAP side that says where it
    # came from.
    origin = origin_reference(row.get("Remarks"))
    if origin and frappe.db.exists("Payment Entry", origin):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here(way.entity, docentry, origin):
        raise Skip(_("sent from here a moment ago"))

    return "Payment Entry", _make_payment_entry(row, way, party_type, party_for(party_type, row.get("CardCode")))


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


def _payment_account(row, way):
    """The ERPNext account the money landed in or left: the one SAP posted it
    to, and for money received the settings fallback behind it. A payment made
    in several ways goes to the account that took the most of it."""
    for _amount, code in _instruments(row):
        account = account_for(code)
        if account:
            return account
    return account_for(get_settings().get("sap_cash_account")) if way is RECEIVED else None


def _make_payment_entry(row, way, party_type, party):
    amount = received(row)
    if amount <= 0:
        raise ValueError("payment has no cash, cheque, card or transfer amount")

    account = _payment_account(row, way)
    if not account:
        raise ValueError(
            "no ERPNext account carries the SAP G/L code this payment posted to — "
            "set 'SAP G/L Account' on the bank/cash account" + (
                ", or fill the fallback in SAP Integration Settings" if way is RECEIVED else ""))

    doc = frappe.new_doc("Payment Entry")
    doc.payment_type = way.payment_type
    doc.company = company()
    doc.posting_date = str(row.get("DocDate"))[:10]
    doc.party_type = party_type
    doc.party = party
    doc.set(way.account, account)
    doc.paid_amount = amount
    doc.received_amount = amount
    doc.reference_no = str(row.get("DocNum") or row.get("DocEntry"))
    doc.reference_date = str(row.get("DocDate"))[:10]

    # Allocate against the invoices SAP applied the money to, so what the
    # party owes here matches theirs. An unallocated payment would leave both
    # the invoice and the payment showing as open. Money that goes the other
    # way, back to a customer, is for a credit note.
    #
    # Never more than the invoice still owes here or the payment still has:
    # ERPNext refuses the whole payment for one shilling too much, and SAP
    # rounds in places we do not.
    back = _money_back(party_type, way)
    doctype, invoice_type, credit_type = INVOICES[party_type][:3]
    paid = {}
    for applied in row.get("PaymentInvoices") or []:
        # Not another kind of document, which can have the same number.
        if (applied.get("InvoiceType") or invoice_type) == (credit_type if back else invoice_type):
            # An invoice paid in instalments has a line for each; ERPNext
            # takes one line per invoice.
            entry = str(cint(applied.get("DocEntry")))
            paid[entry] = paid.get(entry, 0) + abs(flt(applied.get("SumApplied")))
    left = amount
    for entry, applied in paid.items():
        invoice = frappe.db.get_value(
            doctype, {"custom_sap_docentry": entry, "docstatus": 1, "is_return": int(back)},
            ["name", "outstanding_amount", "payment_terms_template"], as_dict=True)
        for term, owed in _still_owed(doctype, invoice) if invoice else ():
            allocated = flt(min(applied, owed, left), 6)
            if allocated <= 0:
                continue
            doc.append("references", {
                "reference_doctype": doctype,
                "reference_name": invoice.name,
                "payment_term": term,
                "allocated_amount": -allocated if back else allocated,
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
    with as_decided_in_sap(doc):
        doc.insert(ignore_permissions=True)
        certain = _amounts_certain(doc, row, amount)
        if certain:
            doc.submit()
    if not certain:
        log_sap("Pull", "Warning", way.entity, "Payment Entry", doc.name, message=(
            f"SAP payment {row.get('DocNum')} involves another currency than the company's. {doc.name} "
            "was left as a draft: check its amounts and exchange rate against SAP, then submit it."))
    return doc.name


def _still_owed(doctype, invoice):
    """What is open on an invoice, the way ERPNext wants it paid: [(payment
    term, amount)].

    Payment terms can say "Allocate Payment Based On Payment Terms". ERPNext
    then refuses a payment that does not name the instalment it is for.
    """
    open_amount = abs(flt(invoice.outstanding_amount))      # below zero on a credit note
    if not (invoice.payment_terms_template and frappe.db.get_value(
            "Payment Terms Template", invoice.payment_terms_template,
            "allocate_payment_based_on_payment_terms")):
        return [(None, open_amount)]

    parts = []
    for row in frappe.get_all(
            "Payment Schedule", filters={"parenttype": doctype, "parent": invoice.name},
            fields=["payment_term", "outstanding"], order_by="due_date asc, idx asc"):
        # A credit note lowers what the invoice owes, not its instalments.
        part = min(abs(flt(row.outstanding)), open_amount)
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


register_stream(Stream(
    source=Source("IncomingPayments"), on=lambda: integration_enabled("pull_sap_payments"),
    handle=import_payment, order=80, mark="last_payment_docentry"))
register_stream(Stream(
    source=Source("VendorPayments"), on=lambda: from_sap("supplier_payments"), handle=import_paid, order=82))
# Before the invoices: one with a payment on it cannot be cancelled.
register_followed(Followed(
    source=Source("IncomingPayments"), doctype="Payment Entry", which={"payment_type": "Receive"}, order=20))
register_followed(Followed(
    source=Source("VendorPayments"), doctype="Payment Entry", which={"payment_type": "Pay"}, order=21))


# ------------------------------------------------------------ payments: out
def _assert_local_currency(doc):
    """SAP takes a payment's amounts in local currency. Sent as they are, USD
    100 received would be booked there as 100 shillings, so a payment in
    another currency is left for a person to enter."""
    company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
    foreign = {doc.get("paid_from_account_currency"), doc.get("paid_to_account_currency")} \
        - {None, "", company_currency}
    if foreign:
        raise SAPError(
            f"{doc.name} is in {', '.join(sorted(foreign))}. Payments go to SAP in "
            f"{company_currency} only — enter this one in SAP by hand.")


def _sap_invoice_state(docentries, entity="Invoices"):
    """What SAP currently thinks of these invoices.

    Returns {DocEntry: {"closed": bool, "open": float}}. Amounts are in
    local currency (DocTotal / PaidToDate), which is what CashSum and
    SumApplied are in too.

    Worth the extra round trip: SAP rejects a whole payment with -10
    "Invoice is already closed or blocked" if ONE line names an invoice
    that has since been settled or cancelled there, and the rejection
    does not say which. Asking first turns that into a payment that
    posts, applying what can still be applied.
    """
    entries = sorted({cint(e) for e in docentries if cint(e)})
    if not entries:
        return {}

    state = {}
    client = SAPClient()
    for start in range(0, len(entries), 20):    # keep each $filter sane
        chunk = entries[start:start + 20]
        expression = " or ".join(f"DocEntry eq {entry}" for entry in chunk)
        rows = client.get_all(entity, params={
            "$select": "DocEntry,DocumentStatus,DocTotal,PaidToDate,Cancelled",
            "$filter": expression,
        })
        for row in rows:
            open_amount = flt(row.get("DocTotal")) - flt(row.get("PaidToDate"))
            state[cint(row.get("DocEntry"))] = {
                "closed": (row.get("DocumentStatus") == "bost_Close"
                           or row.get("Cancelled") == "tYES"),
                "open": open_amount,
            }
    return state


def build_payment(doc):
    way = PAID if doc.get("payment_type") == "Pay" else RECEIVED
    party_type = doc.get("party_type") or "Customer"
    _assert_local_currency(doc)

    # The account the money actually landed in — each route/van has its
    # own cash account and banking has its own bank account, so the SAP
    # posting must follow the ERPNext account rather than one global
    # code. The setting is only the fallback for accounts not yet mapped,
    # and only for money received: money paid out left the account it left.
    account = doc.get(way.account)
    account_code = (_account_code(account, required=way is PAID)
                    or get_settings().sap_cash_account)
    if not account_code:
        raise SAPError(
            f"Account '{account}' has no SAP G/L code, and no fallback "
            "is set in SAP Integration Settings (SAP Cash G/L Account Code)."
        )

    # SAP splits the payment by instrument: cash goes in CashAccount,
    # anything through a bank goes in TransferAccount with the date and
    # amount, or the document simply will not post.
    is_bank = frappe.db.get_value("Account", account, "account_type") == "Bank"
    payload = {
        "CardCode": card_code(party_type, doc.party),
        "DocDate": _sap_date(doc.posting_date),
        "Remarks": origin_text(doc.name)[:250],
    }
    recipient = next(kind for kind, each in PARTIES.items() if each == party_type)
    if way is PAID or recipient != way.usually:
        payload["DocType"] = recipient
    if is_bank:
        payload["TransferAccount"] = account_code
        payload["TransferSum"] = flt(doc.paid_amount)
        payload["TransferDate"] = _sap_date(doc.get("reference_date") or doc.posting_date)
        if doc.get("reference_no"):
            payload["TransferReference"] = str(doc.reference_no)[:27]
    else:
        payload["CashAccount"] = account_code
        payload["CashSum"] = flt(doc.paid_amount)

    # Which ERPNext references could point at a SAP invoice at all.
    # Credit notes (is_return) and invoices that never reached SAP cannot.
    # One line per invoice: ERPNext has a row for each of its instalments.
    doctype, invoice_type, _credit_type, entity = INVOICES[party_type]
    wanted, unmapped = {}, []
    for ref in doc.get("references", []):
        if ref.reference_doctype != doctype:
            unmapped.append(f"{ref.reference_doctype} {ref.reference_name}")
            continue
        docentry = goes_first(doctype, ref.reference_name)
        if not docentry or cint(frappe.db.get_value(doctype, ref.reference_name, "is_return")):
            unmapped.append(ref.reference_name)
            continue
        amount, _name = wanted.get(cint(docentry), (0, None))
        wanted[cint(docentry)] = (amount + flt(ref.allocated_amount), ref.reference_name)

    # Ask SAP what is still open before applying anything. A single line
    # naming a settled invoice makes SAP reject the ENTIRE payment.
    state = {}
    if wanted:
        try:
            state = _sap_invoice_state(wanted, entity)
        except Exception as e:
            # Reading failed — post the allocation as ERPNext has it
            # rather than silently changing where the money goes.
            log_sap("Push", "Warning", way.entity, doc.doctype, doc.name, message=(
                f"Could not read invoice status from SAP ({str(e)[:200]}); applying the "
                "ERPNext allocation unchecked. If SAP rejects it as closed or blocked, "
                "retry once the read works."))

    invoices, notes = [], list(unmapped and [f"not applied in SAP: {', '.join(unmapped)}"] or [])
    left = flt(doc.paid_amount)
    for entry, (amount, name) in wanted.items():
        info, applied = state.get(entry), amount            # no info: apply as asked
        if info and info["closed"]:
            notes.append(f"{name} (SAP {entry}) is closed or cancelled in SAP")
            continue
        if info and info["open"] < amount:
            applied = info["open"]
            if applied <= 0:
                notes.append(f"{name} (SAP {entry}) has nothing left owing in SAP")
                continue
            notes.append(f"{name} (SAP {entry}) capped to {applied} — only that much is "
                         f"still open in SAP")
        if applied > left:
            # A credit note set off here pays part of the invoice, and SAP
            # refuses a payment that applies more than was paid.
            notes.append(f"{name} (SAP {entry}) gets the {left} there is of {applied} — reconcile "
                         "the rest in SAP with the credit note it was set off against here")
            applied = left
        if applied > 0:
            invoices.append({"DocEntry": entry, "SumApplied": applied, "InvoiceType": invoice_type})
            left = flt(left - applied, 6)

    if invoices:
        payload["PaymentInvoices"] = invoices

    # Whatever is not applied — surplus, or an invoice SAP has already
    # settled — is deliberately left off. SAP then posts the difference
    # ON ACCOUNT of the party, which is what a customer paying
    # more than they were invoiced should produce. Say so, because the
    # SAP payment will not match the ERPNext allocation line for line.
    applied_total = sum(flt(line["SumApplied"]) for line in invoices)
    on_account = flt(doc.paid_amount) - applied_total
    if on_account > 0.005:
        notes.append(f"{on_account} left unapplied — SAP posts it on account for "
                     f"{payload['CardCode']}")
    if notes:
        log_sap("Push", "Warning", way.entity, doc.doctype, doc.name,
                message=("Payment {0}: ".format(doc.name) + "; ".join(notes)))

    return payload


def _by_remarks(doc):
    return f"Remarks eq {odata_text(origin_text(doc.name))}"


register(Flow(
    doctype="Payment Entry",
    label="Incoming Payment",
    endpoint=lambda doc: "IncomingPayments",
    build=build_payment,
    applies=lambda doc: doc.get("payment_type") == "Receive" and doc.get("party_type") == "Customer",
    automatic=lambda doc: integration_enabled("push_incoming_payments"),
    blocked=lambda doc: switched_off("push_incoming_payments", doc.doctype),
    filters={"docstatus": 1, "payment_type": "Receive", "party_type": "Customer"},
    find=_by_remarks,
))

# What a supplier is paid, and money that goes the other way than usual: back
# to a customer, or back from a supplier.
for payment_type, party_type, way in (
        ("Pay", "Supplier", PAID), ("Pay", "Customer", PAID), ("Receive", "Supplier", RECEIVED)):
    register(Flow(
        doctype="Payment Entry",
        label="Outgoing Payment" if way is PAID else "Incoming Payment",
        endpoint=lambda doc, way=way: way.entity,
        build=build_payment,
        applies=lambda doc, kind=(payment_type, party_type): (
            doc.get("payment_type"), doc.get("party_type")) == kind,
        automatic=lambda doc: to_sap("supplier_payments"),
        blocked=lambda doc: not_sent("supplier_payments"),
        filters={"docstatus": 1, "payment_type": payment_type, "party_type": party_type},
        find=_by_remarks,
    ))


# ------------------------------------------------------- cash taken to the bank
def build_deposit(doc):
    cash, bank, amount, centre = cash_banked(doc)
    payload = {
        "DepositType": "dtCash",
        "DepositDate": _sap_date(doc.posting_date),
        "DepositCurrency": sap_currency(frappe.get_cached_value("Company", doc.company, "default_currency")),
        "AllocationAccount": _account_code(cash),
        "DepositAccount": _account_code(bank),
        "TotalLC": amount,
        "JournalRemarks": origin_text(doc.name),
    }
    slip = (doc.get("cheque_no") or doc.get("reference_no") or "").strip()
    if slip:
        payload["BankReference"] = slip[:11]
    for field, code in dimension_for(centre).items():
        payload[field.replace("CostingCode", "DistributionRule")] = code
    return payload


def _by_journal_remarks(doc):
    return f"JournalRemarks eq {odata_text(origin_text(doc.name))}"


def take_deposit_back(doc):
    client = SAPClient()
    entry = cint((doc.get("custom_sap_docentry") or "").rsplit("-", 1)[-1])
    if not entry:
        # A send whose answer was lost may still have arrived.
        rows = client.get("Deposits", params={
            "$select": "AbsEntry", "$filter": _by_journal_remarks(doc), "$top": 1}).get("value")
        if not rows:
            return
        entry = cint(rows[0]["AbsEntry"])

    def booked():
        return next(iter(client.get_all(ENTITY, params={
            "$filter": f"({of_kind(DEPOSIT)}) and Original eq {entry}", "$orderby": "JdtNum asc", "$top": 1})), None)
    take_back(doc, client, "Deposits", entry, "CancelDeposit", booked, DEPOSIT)


for doctype, which in (("Journal Entry", {}), ("Payment Entry", {"payment_type": "Internal Transfer"})):
    register(Flow(
        doctype=doctype,
        label="Deposit",
        endpoint=lambda doc: "Deposits",
        build=build_deposit,
        applies=goes_as_deposit,
        automatic=lambda doc: to_sap("deposits"),
        blocked=lambda doc: not_sent("deposits"),
        filters=dict({"docstatus": 1}, **which),
        find=_by_journal_remarks,
        find_fields="AbsEntry,DepositNumber",   # nothing on it says cancelled
        key="AbsEntry",
        number="DepositNumber",
        prefix=DEPOSIT_PREFIX,
        undo=take_deposit_back,
    ))
