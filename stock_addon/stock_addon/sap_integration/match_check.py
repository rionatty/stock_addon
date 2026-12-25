# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Does SAP agree with ERPNext? Compared every night, and on demand.

Everything else in this package moves documents. This asks whether it
worked, by looking at both sides and listing what differs:

  Invoices, credit  every one of the last days: is it on both sides, for the
  notes, payments   same amount, standing or cancelled on both, and only once
                    on each?
  Customer balances what each customer owes
  The same for what is bought: supplier invoices and credit notes, payments
  made, and supplier balances, each where it is kept in step
  Stock             how much of each item is on each van, or in every mapped
                    warehouse where they are all kept in step
  Stock by batch    the same for each batch
  Cash and bank     the balance of every such account with a SAP G/L code
  Other accounts    the same for all the rest, where that is asked for

Each run is a "SAP Match Check": totals per area, and a line per difference,
the largest first. It only reads, in both systems.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_link_to_form, getdate, now_datetime, nowdate

from stock_addon.stock_addon.sap_integration.banking import received
from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    is_cancelled,
    log_sap,
    odata_text,
    origin_reference,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.directions import OFF, direction
from stock_addon.stock_addon.sap_integration.lookups import company as _company
from stock_addon.stock_addon.sap_integration.lookups import warehouse_for
from stock_addon.stock_addon.sap_integration.stock_moves import (
    batch_levels,
    count_differences,
    keeps_all_stores,
    stocked_batches,
    stocked_items,
)

from stock_addon.stock_addon.sap_integration.transactions import _sap_batch_number

RESULT = "SAP Match Check"
KEEP_DIFFERENCES = 500               # lines listed per run; the totals count all
KEEP_DAYS = 60


# ------------------------------------------------------------- running it
@frappe.whitelist()
def start():
    """The "Compare With SAP" button. Returns the run to open."""
    frappe.only_for(("System Manager", "Administrator"))
    if not integration_enabled():
        frappe.throw(_("SAP integration is off — enable it in SAP Integration Settings first."))
    return _queue()


def nightly():
    if not integration_enabled("match_check"):
        return
    _delete_old()
    _queue(notify=True)


def _queue(notify=False):
    check = frappe.get_doc({"doctype": RESULT, "status": "Running", "checked_on": now_datetime()})
    check.insert(ignore_permissions=True)
    # Reading every balance takes minutes on a large customer list: too long
    # for a web request, and no reason to keep anybody waiting.
    frappe.enqueue(
        "stock_addon.stock_addon.sap_integration.match_check.run",
        queue="long", timeout=1800, enqueue_after_commit=True,
        check_name=check.name, notify=notify)
    return check.name


def run(check_name, notify=False):
    with single_flight("match_check", seconds=1800) as lock:
        if not lock.acquired:
            _failed(check_name, _("Another comparison was running."))
            return
        try:
            check = _compare(check_name)
        except Exception:
            frappe.db.rollback()
            frappe.log_error(frappe.get_traceback(), RESULT)
            _failed(check_name, _("Stopped by an error — see the Error Log."))
            return
    if notify and check.status != "Matched":
        try:
            _email(check)
        except Exception:
            frappe.log_error(frappe.get_traceback(), f"{RESULT}: email")


def _failed(check_name, why):
    check = frappe.get_doc(RESULT, check_name)
    check.db_set({"status": "Failed", "result": why}, notify=True)
    frappe.db.commit()


def _compare(check_name):
    settings, client = get_settings(), SAPClient()
    areas, failed = [], 0
    for title, compare, *when in AREAS:
        if when and not when[0](settings):
            continue                            # this is not kept in step, so it cannot agree
        area = _Area(_(title), flt(settings.get("match_check_tolerance")) or 1.0)
        try:
            compare(area, client, settings)
        except Exception as e:
            # One area SAP will not answer for must not hide the others.
            failed += 1
            area.note = _("could not be compared: {0}").format(str(e)[:300])
            log_sap("Masters", "Failed", "match_check",
                    message=f"{title}: {frappe.get_traceback()[-2000:]}")
        areas.append(area)

    differences = sorted((row for area in areas for row in area.differences),
                         key=lambda row: abs(row["difference"]), reverse=True)
    check = frappe.get_doc(RESULT, check_name)
    check.set("areas", [area.as_row() for area in areas])
    check.set("differences", differences[:KEEP_DIFFERENCES])
    check.status = "Differences" if differences else ("Failed" if failed else "Matched")
    check.result = (
        _("{0} differences; the {1} largest are listed.").format(len(differences), KEEP_DIFFERENCES)
        if len(differences) > KEEP_DIFFERENCES else
        _("{0} differences.").format(len(differences)))
    if failed:
        check.result += " " + _("{0} of the areas could not be compared.").format(failed)
    check.save(ignore_permissions=True)
    frappe.db.commit()
    return check


class _Area:
    """One thing being compared: its totals, and what does not agree."""

    def __init__(self, title, tolerance):
        self.title, self.tolerance = title, tolerance
        self.compared, self.here, self.sap = 0, 0.0, 0.0
        self.differences, self.note = [], ""

    def compare(self, label, here, sap, doctype=None, name=None, reason=""):
        """Two figures for the same thing. A reason makes it a difference
        whatever the figures say."""
        here, sap = flt(here), flt(sap)
        self.compared += 1
        self.here += here
        self.sap += sap
        if reason or abs(here - sap) > self.tolerance:
            self.differences.append({
                "area": self.title,
                "label": str(label)[:140],
                "reference_doctype": doctype if name else None,
                "reference_name": name,
                "in_erpnext": here,
                "in_sap": sap,
                "difference": flt(here - sap, 3),
                "reason": reason or _("not the same figure"),
            })

    def as_row(self):
        return {
            "area": self.title, "compared": self.compared, "different": len(self.differences),
            "in_erpnext": self.here, "in_sap": self.sap, "difference": flt(self.here - self.sap, 3),
            "note": self.note,
        }


# --------------------------------------------------------------- documents
@dataclass(frozen=True)
class Kind:
    title: str
    entity: str                           # in SAP
    select: str                           # what to read of it, besides its keys
    doctype: str
    which: dict                           # which of that doctype
    amount: str                           # the field with its amount here
    sap_amount: Callable                  # SAP's row -> its amount there
    sent_from: Callable                   # SAP's row -> the document here it names
    whose: tuple = ("rCustomer",)         # of a payment: whose, as SAP calls them


def _total(row):
    return flt(row.get("DocTotal"))


def _reference(row):
    return (row.get("NumAtCard") or "").strip()


def _remark(row):
    """On what a supplier sends, NumAtCard is the supplier's own number."""
    return origin_reference(row.get("Comments"))


# What was open when ERPNext was started is not something either has to tell
# the other.
NEW = {"is_opening": ("!=", "Yes")}

INVOICES = Kind(
    "Invoice", "Invoices", "DocTotal,CancelStatus,NumAtCard", "Sales Invoice",
    {"is_return": 0, **NEW}, "base_grand_total", _total, _reference)
CREDIT_NOTES = Kind(
    "Credit Note", "CreditNotes", "DocTotal,CancelStatus,NumAtCard", "Sales Invoice",
    {"is_return": 1, **NEW}, "base_grand_total", _total, _reference)
PAYMENTS = Kind(
    "Payment", "IncomingPayments", "DocType,CashSum,TransferSum,PaymentChecks,PaymentCreditCards,Remarks",
    "Payment Entry", {"payment_type": "Receive", "party_type": "Customer"}, "base_received_amount",
    received, lambda row: origin_reference(row.get("Remarks")))
SUPPLIER_INVOICES = Kind(
    "Supplier Invoice", "PurchaseInvoices", "DocTotal,CancelStatus,Comments", "Purchase Invoice",
    {"is_return": 0, "is_internal_supplier": 0, **NEW}, "base_grand_total", _total, _remark)
SUPPLIER_CREDIT_NOTES = Kind(
    "Supplier Credit Note", "PurchaseCreditNotes", "DocTotal,CancelStatus,Comments", "Purchase Invoice",
    {"is_return": 1, "is_internal_supplier": 0, **NEW}, "base_grand_total", _total, _remark)
# To suppliers, and back to customers.
PAYMENTS_MADE = Kind(
    "Payment", "VendorPayments", "DocType,CashSum,TransferSum,PaymentChecks,PaymentCreditCards,Remarks",
    "Payment Entry", {"payment_type": "Pay", "party_type": ("in", ("Supplier", "Customer"))}, "base_paid_amount",
    received, lambda row: origin_reference(row.get("Remarks")), ("rSupplier", "rCustomer"))


def compare_documents(kind, area, client, settings):
    since = getdate(add_days(nowdate(), -(cint(settings.get("match_check_days")) or 7)))
    if settings.get("go_live_date"):
        since = max(since, getdate(settings.go_live_date))
    area.note = _("dated {0} or later").format(since)

    select = f"DocEntry,DocNum,CardCode,Cancelled,{kind.select}"

    def in_sap(condition):
        return {str(cint(row.get("DocEntry"))): row
                for row in client.get_all(kind.entity, params={"$select": select, "$filter": condition})
                if (row.get("DocType") or kind.whose[0]) in kind.whose}

    theirs = in_sap(f"DocDate ge '{since}'")
    ours = frappe.get_all(
        kind.doctype,
        filters=dict(kind.which, posting_date=(">=", since), docstatus=(">", 0), company=_company()),
        fields=["name", "docstatus", "custom_sap_docentry", "custom_sap_sync_status", kind.amount],
        order_by="creation asc")

    # A document dated a day apart on the two sides falls inside the window
    # on one only. Look the other half up before calling it missing.
    absent = sorted({doc.custom_sap_docentry for doc in ours if doc.custom_sap_docentry} - set(theirs))
    for start in range(0, len(absent), 20):
        theirs.update(in_sap(" or ".join(f"DocEntry eq {cint(entry)}" for entry in absent[start:start + 20])))

    # Who has each of SAP's numbers here, by docstatus and whatever its date.
    # Older versions could bring one of ours back in, so it may be two.
    here = {}
    for doc in frappe.get_all(
            kind.doctype, filters=dict(kind.which, custom_sap_docentry=("in", sorted(theirs) or ["-"])),
            fields=["name", "docstatus", "custom_sap_docentry"], order_by="creation asc"):
        here.setdefault(doc.custom_sap_docentry, {}).setdefault(cint(doc.docstatus), doc.name)
    spare = _sent_twice(kind, theirs)

    for doc in ours:
        entry = doc.custom_sap_docentry
        stands = here.get(entry, {}).get(1)
        amount = abs(flt(doc.get(kind.amount)))
        reason, sap = _document_state(doc, theirs.get(entry) if entry else None, kind.sap_amount)
        if cint(doc.docstatus) == 2:
            if stands or not reason:
                continue            # cancelled on both sides, never sent, or SAP's is another's
            amount = 0
        elif stands and stands != doc.name:
            reason, sap = _("a second copy of {0}: SAP has one document for both").format(stands), 0
        elif entry in spare and not reason:
            reason = _("SAP has {0} twice, and this is the second").format(spare[entry])
        area.compare(f"{_(kind.title)} {doc.name}", amount, sap, kind.doctype, doc.name, reason)

    for entry, row in theirs.items():
        found = here.get(entry, {})
        if found.get(1) or found.get(2) or is_cancelled(row):
            continue
        if found:
            reason = _("still a draft here ({0})").format(found[0])
        elif entry in spare:
            reason = _("a second copy of {0} in SAP").format(spare[entry])
        else:
            reason = _("in SAP, not in ERPNext")
        area.compare(f"{_(kind.title)} {row.get('DocNum')} ({row.get('CardCode')})", 0, kind.sap_amount(row),
                     kind.doctype, found.get(0), reason)


def _document_state(doc, row, sap_amount):
    """(what is wrong or "", the amount standing in SAP)"""
    standing = cint(doc.docstatus) == 1
    if row is None:
        if not standing:
            return "", 0
        if doc.custom_sap_docentry:
            return _("SAP no longer has it"), 0
        return _("not in SAP ({0})").format(doc.custom_sap_sync_status or _("never sent")), 0
    if is_cancelled(row):
        return (_("cancelled in SAP only") if standing else ""), 0
    return ("" if standing else _("cancelled in ERPNext only")), sap_amount(row)


def _sent_twice(kind, theirs):
    """{SAP number: the document here that it is a second copy of}.

    Older versions could send one document twice, then take the second for a
    new one and bring it in. Both sides add up, and both are wrong.
    """
    named = {}
    for entry in sorted(theirs, key=cint):
        name = kind.sent_from(theirs[entry])
        if name and not is_cancelled(theirs[entry]):
            named.setdefault(name, []).append(entry)
    spare = {}
    for name, entries in named.items():
        # People type numbers of their own there; only ours counts.
        if len(entries) > 1 and frappe.db.exists(kind.doctype, name):
            ours = frappe.db.get_value(kind.doctype, name, "custom_sap_docentry")
            entries.remove(ours if ours in entries else entries[0])
            spare.update(dict.fromkeys(entries, name))
    return spare


# ----------------------------------------------------- customers, suppliers
def compare_partners(doctype, area, client, settings):
    """What is owed: by a customer it is above nothing, to a supplier below."""
    here = dict(frappe.db.sql(
        """
        SELECT party, SUM(debit) - SUM(credit) FROM `tabGL Entry`
        WHERE party_type = %s AND company = %s AND is_cancelled = 0
        GROUP BY party
        """, (doctype, _company())))
    called = f"{doctype.lower()}_name"
    partners = {p.custom_sap_cardcode: p for p in frappe.get_all(
        doctype, filters={"custom_sap_cardcode": ("is", "set")}, fields=["name", called, "custom_sap_cardcode"])}
    without, unknown = {
        "Customer": (_("customer has no SAP CardCode"), _("customer is not in ERPNext")),
        "Supplier": (_("supplier has no SAP CardCode"), _("supplier is not in ERPNext")),
    }[doctype]

    owing = {row.get("CardCode"): flt(row.get("CurrentAccountBalance")) for row in _balances(client, doctype)}
    for code, partner in partners.items():
        ours, theirs = flt(here.pop(partner.name, 0)), owing.pop(code, 0)
        if ours or theirs:
            area.compare(f"{code} {partner.get(called)}", ours, theirs, doctype, partner.name)
    for party, balance in here.items():
        if abs(flt(balance)) > area.tolerance:
            area.compare(party, balance, 0, doctype, party, without)
    for code, balance in owing.items():
        if abs(balance) > area.tolerance:
            area.compare(code, 0, balance, reason=unknown)


def _balances(client, doctype):
    select = {"$select": "CardCode,CurrentAccountBalance"}
    kind = f"CardType eq 'c{doctype}'"
    try:
        # Only those with something open: a fraction of a long list.
        return client.get_all("BusinessPartners", params=dict(
            select, **{"$filter": f"{kind} and CurrentAccountBalance ne 0"}))
    except SAPError as e:
        if not e.refused:
            raise
        return client.get_all("BusinessPartners", params=dict(select, **{"$filter": kind}))


# ------------------------------------------------------------------- stock
def _kept(settings):
    """{warehouse here: its code in SAP} of those whose stock is in step: the
    vans only, unless the other stores are kept here as well."""
    everything = keeps_all_stores(settings)
    return {row.erpnext_warehouse: row.sap_warehouse_code
            for row in settings.warehouse_mappings or []
            if everything or cint(row.is_van_warehouse)}


def compare_stock(area, client, settings):
    area.tolerance = 0.001                              # pieces, not money
    # Several warehouses here can be one in SAP: their stock counts together.
    in_sap = _kept(settings)
    if not in_sap:
        area.note = _("no van warehouse is mapped")
        return
    warehouses = {}
    for warehouse, code in in_sap.items():
        warehouses.setdefault(code, []).append(warehouse)
    here = {}
    for row in frappe.get_all(
            "Bin", filters={"warehouse": ("in", list(in_sap)), "actual_qty": ("!=", 0)},
            fields=["item_code", "warehouse", "actual_qty"]):
        key = (row.item_code, in_sap[row.warehouse])
        here[key] = here.get(key, 0) + flt(row.actual_qty)

    places = {}

    def label(item_code, code):
        name = f"{item_code} — {', '.join(warehouses[code])}"
        places[name[:140]] = item_code, warehouses[code]
        return name

    for item in stocked_items(client):
        code = item.get("ItemCode")
        for stock in item.get("ItemWarehouseInfoCollection") or []:
            warehouse = stock.get("WarehouseCode")
            if warehouse not in warehouses:
                continue
            ours, theirs = here.pop((code, warehouse), 0), flt(stock.get("InStock"))
            if ours or theirs:
                known = frappe.db.exists("Item", code)
                area.compare(label(code, warehouse), ours, theirs, "Item", known,
                             "" if known else _("item is not in ERPNext"))
    for (code, warehouse), quantity in here.items():
        if quantity:
            area.compare(label(code, warehouse), quantity, 0, "Item", code, _("SAP has none of it"))
    _blame_the_counts(area, places)


COUNTS_LOOKED_AT = 60                       # days


def _blame_the_counts(area, places):
    """Say so where a count here is the reason.

    A Stock Reconciliation fixes how much there is from then on. What is dated
    before it, and entered or cancelled after it, is in that figure already as
    ERPNext sees it. SAP was sent the difference the count made, and adds up.
    Which of the two is right, only the shelf can tell."""
    reconciled = {row.name: row for row in frappe.get_all(
        "Stock Reconciliation", fields=["name", "docstatus", "custom_from_sap"], filters={
            "docstatus": (">", 0), "posting_date": (">=", add_days(nowdate(), -COUNTS_LOOKED_AT))})
        if row.docstatus == 1 or not cint(row.custom_from_sap)} if area.differences else {}
    if not reconciled:
        return
    counts = {}
    for row in frappe.get_all(
            "Stock Ledger Entry",
            filters={"voucher_no": ("in", list(reconciled)),
                     "warehouse": ("in", list({name for _item, names in places.values() for name in names}))},
            fields=["item_code", "warehouse", "voucher_no", "creation", "posting_date", "posting_time", "is_cancelled"],
            order_by="creation asc"):
        known = counts.setdefault((row.item_code, row.warehouse), {})
        if cint(reconciled[row.voucher_no].custom_from_sap):
            known.clear()                       # with SAP's own balance put in, what was before it is settled
        if known.setdefault(row.voucher_no, row) is not row and row.is_cancelled:
            known[row.voucher_no].until = row.creation
    for difference in area.differences:
        item, names = places[difference["label"]]
        late, last = {}, None
        for warehouse in names:
            told = _still_told(counts.get((item, warehouse), {}).values())
            late.update(_left_out(item, warehouse, told))
            last = max([*told, *filter(None, [last])], key=_dated, default=None)
        if late and abs(difference["difference"] + sum(late.values())) <= area.tolerance:
            difference["reason"] = _("counted here ({0}). Dated before that, but entered or cancelled after it, "
                                     "and so moved in SAP only: {1}").format(
                last.voucher_no, ", ".join(late))
            area.note = _("Where a count here is the reason: if it was right, put SAP right with goods in or out. "
                          "If SAP is, 'Take Stock Balances From SAP' puts ERPNext right.")


def _dated(row):
    return row.posting_date, row.posting_time


def _still_told(counts):
    """The counts that show in the level today. One that is cancelled does as
    well, if a later one had been entered on top of it by then: that one says
    how far it was from the figure of the first."""
    found = []
    for count in sorted(counts, key=_dated, reverse=True):
        if not count.until or any(later.creation < count.until for later in found):
            found.append(count)
    return found


def _left_out(item, warehouse, counts):
    """{document: quantity} that a count here was not told of."""
    if not counts:
        return {}
    late, here = {}, {"item_code": item, "warehouse": warehouse}
    fields = ["voucher_no", "actual_qty", "creation", "posting_date", "posting_time", "is_cancelled"]

    def was_late(row):
        return any(row.creation > count.creation and _dated(row) < _dated(count) for count in counts)

    for row in frappe.get_all("Stock Ledger Entry", fields=fields, filters={
            **here, "creation": (">", min(count.creation for count in counts)), "voucher_type": ("!=", "Stock Reconciliation")}):
        if was_late(row):
            late[row.voucher_no] = late.get(row.voucher_no, 0) + flt(row.actual_qty)

    # Another count. Its ledger entries tell when it was entered and when it
    # was cancelled, but not by how much it was out.
    entries = {}
    for row in frappe.get_all("Stock Ledger Entry", fields=fields, order_by="creation asc", filters={
            **here, "voucher_type": "Stock Reconciliation"}):
        entries.setdefault(row.voucher_no, []).append(row)
    for name, rows in entries.items():
        moved = was_late(rows[0]) - (rows[-1].is_cancelled and was_late(rows[-1]))
        if moved:
            late[name] = moved * _counted_out(name, item, warehouse)
    return {name: quantity for name, quantity in late.items() if flt(quantity, 6)}


def _counted_out(name, item, warehouse):
    """By how much a count changed the stock of an item, as SAP was told."""
    count = frappe.get_doc("Stock Reconciliation", name)
    if count.get("purpose") == "Opening Stock":
        return 0                                # SAP was not told of it
    return sum(difference for row, _batch, difference in count_differences(count)
               if (row.item_code, row.warehouse) == (item, warehouse))


def compare_batches(area, client, settings):
    """Which batch is where. The total can be right and this wrong: then the
    app sells, and SAP refuses, a batch that is not there."""
    area.tolerance = 0.001
    in_sap = _kept(settings)
    if not in_sap:
        area.note = _("no van warehouse is mapped")
        return
    theirs = stocked_batches(client)
    if theirs is None:
        area.note = _("SAP does not say how much there is of each batch: its SQL queries are not available")
        return
    here = {}
    for (item, warehouse, batch), quantity in batch_levels(list(in_sap)).items():
        number = _sap_batch_number(batch)
        key = (item, in_sap[warehouse], number)
        here[key] = here.get(key, 0) + quantity
    kept = set(in_sap.values())
    for key in sorted({*here, *(key for key in theirs if key[1] in kept)}, key=str):
        item, code, number = key
        there = flt((theirs.get(key) or {}).get("Quantity"))
        area.compare(f"{item} — {number} — {warehouse_for(code)}", here.get(key, 0), there, "Item",
                     frappe.db.exists("Item", item))


# ---------------------------------------------------------------- accounts
def _accounts(money):
    """{G/L code in SAP: [the accounts here]}: of cash and bank, or of the
    rest. Every van can have a cash account here and all of them one in SAP."""
    accounts = {}
    for account in frappe.get_all(
            "Account", filters={"company": _company(), "is_group": 0},
            fields=["name", "account_type", "account_number", "custom_sap_gl_account"], order_by="name asc"):
        if (account.account_type in ("Cash", "Bank")) != money:
            continue
        code = (account.custom_sap_gl_account or "").strip()
        if not code and not money:
            code = (account.account_number or "").strip()       # as everywhere else: lookups.account_for
        if code:
            accounts.setdefault(code, []).append(account.name)
    return accounts


def _booked(accounts):
    """{account: its balance}, a debit above nothing."""
    names = tuple(name for names in accounts.values() for name in names)
    return dict(frappe.db.sql(
        """
        SELECT account, SUM(debit) - SUM(credit) FROM `tabGL Entry`
        WHERE account IN %(accounts)s AND is_cancelled = 0 GROUP BY account
        """, {"accounts": names})) if names else {}


def compare_accounts(area, client, settings):
    accounts = _accounts(money=True)
    if not accounts:
        area.note = _("no cash or bank account has a SAP G/L Account set")
        return
    if cint(settings.get("push_expense_journals")):
        area.note = _("an expense sent to SAP as a journal voucher counts there once somebody posts it")
    here = _booked(accounts)
    codes, theirs = list(accounts), {}
    for start in range(0, len(codes), 20):
        wanted = " or ".join(f"Code eq {odata_text(code)}" for code in codes[start:start + 20])
        for row in client.get_all("ChartOfAccounts", params={
                "$select": "Code,Balance", "$filter": wanted}):
            theirs[row.get("Code")] = flt(row.get("Balance"))
    for code, names in accounts.items():
        area.compare(", ".join(names), sum(flt(here.get(name)) for name in names), theirs.get(code, 0),
                     "Account", names[0], "" if code in theirs else _("SAP has no account {0}").format(code))


def compare_other_accounts(area, client, settings):
    """All but cash and bank. They agree once everything booked in one of the
    two reaches the other, and what was there before both began is the same."""
    accounts, money = _accounts(money=False), _accounts(money=True)
    here = _booked(accounts)
    theirs = {row.get("Code"): row for row in client.get_all("ChartOfAccounts", params={
        "$select": "Code,Name,Balance", "$filter": "ActiveAccount eq 'tYES'"})}
    for code, names in accounts.items():
        ours, row = sum(flt(here.get(name)) for name in names), theirs.pop(code, None)
        there = flt(row.get("Balance")) if row else 0
        if ours or there:
            area.compare(", ".join(names), ours, there, "Account", names[0],
                         "" if row else _("SAP has no account {0}").format(code))
    for code, row in theirs.items():
        if code not in money and abs(flt(row.get("Balance"))) > area.tolerance:
            area.compare(f"{code} {row.get('Name')}", 0, row.get("Balance"),
                         reason=_("no account here has this code"))


def _kept_in_step(*fields):
    """Whether all of these travel, whichever way."""
    return lambda settings: all(direction(field) != OFF for field in fields)


AREAS = (
    ("Invoices", partial(compare_documents, INVOICES)),
    ("Credit Notes", partial(compare_documents, CREDIT_NOTES)),
    ("Payments", partial(compare_documents, PAYMENTS)),
    ("Customer Balances", partial(compare_partners, "Customer")),
    ("Supplier Invoices", partial(compare_documents, SUPPLIER_INVOICES), _kept_in_step("supplier_invoices")),
    ("Supplier Credit Notes", partial(compare_documents, SUPPLIER_CREDIT_NOTES), _kept_in_step("supplier_invoices")),
    ("Payments Made", partial(compare_documents, PAYMENTS_MADE), _kept_in_step("supplier_payments")),
    # Nobody's balance is right with only half of what makes it.
    ("Supplier Balances", partial(compare_partners, "Supplier"),
     _kept_in_step("supplier_invoices", "supplier_payments")),
    ("Stock", compare_stock),
    ("Stock by Batch", compare_batches),
    ("Cash and Bank", compare_accounts),
    ("Other Accounts", compare_other_accounts, lambda settings: cint(settings.get("match_all_accounts"))),
)


# -------------------------------------------------------------- afterwards
def _email(check):
    recipients = [line.strip() for line in
                  (get_settings().get("match_check_emails") or "").replace(",", "\n").splitlines()
                  if line.strip()]
    if not recipients:
        return
    rows = "".join(
        "<tr><td>{0}</td><td align='right'>{1}</td><td align='right'>{2}</td><td align='right'>{3}</td></tr>".format(
            frappe.utils.escape_html(row.area), row.compared, row.different,
            frappe.utils.fmt_money(row.difference))
        for row in check.areas)
    frappe.sendmail(
        recipients=recipients,
        subject=_("SAP and ERPNext: {0}").format(check.result),
        message=(
            "<table border='1' cellpadding='6' style='border-collapse:collapse'>"
            f"<tr><th>{_('Compared')}</th><th>{_('Records')}</th><th>{_('Different')}</th>"
            f"<th>{_('ERPNext less SAP')}</th></tr>{rows}</table>"
            f"<p>{get_link_to_form(RESULT, check.name)}</p>"),
        reference_doctype=RESULT, reference_name=check.name)


def _delete_old():
    for name in frappe.get_all(
            RESULT, filters={"creation": ("<", add_days(nowdate(), -KEEP_DAYS))}, pluck="name"):
        frappe.delete_doc(RESULT, name, ignore_permissions=True, force=True)
