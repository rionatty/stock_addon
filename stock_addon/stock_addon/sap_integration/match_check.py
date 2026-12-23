# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Does SAP agree with ERPNext? Compared every night, and on demand.

Everything else in this package moves documents. This asks whether it
worked, by looking at both sides and listing what differs:

  Invoices, credit  every one of the last days: is it on both sides, for the
  notes, payments   same amount, standing or cancelled on both, and only once
                    on each?
  Customer balances what each customer owes
  Van stock         how much of each item is on each van
  Cash and bank     the balance of every such account with a SAP G/L code

Each run is a "SAP Match Check": totals per area, and a line per difference,
the largest first. It only reads, in both systems.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_link_to_form, getdate, now_datetime, nowdate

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
from stock_addon.stock_addon.sap_integration.document_pull import _company, received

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
    for title, compare in AREAS:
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


def _total(row):
    return flt(row.get("DocTotal"))


def _reference(row):
    return (row.get("NumAtCard") or "").strip()


INVOICES = Kind(
    "Invoice", "Invoices", "DocTotal,CancelStatus,NumAtCard", "Sales Invoice",
    {"is_return": 0}, "base_grand_total", _total, _reference)
CREDIT_NOTES = Kind(
    "Credit Note", "CreditNotes", "DocTotal,CancelStatus,NumAtCard", "Sales Invoice",
    {"is_return": 1}, "base_grand_total", _total, _reference)
PAYMENTS = Kind(
    "Payment", "IncomingPayments", "DocType,CashSum,TransferSum,PaymentChecks,PaymentCreditCards,Remarks",
    "Payment Entry", {"payment_type": "Receive", "party_type": "Customer"}, "base_received_amount",
    received, lambda row: origin_reference(row.get("Remarks")))


def compare_documents(kind, area, client, settings):
    since = getdate(add_days(nowdate(), -(cint(settings.get("match_check_days")) or 7)))
    if settings.get("go_live_date"):
        since = max(since, getdate(settings.go_live_date))
    area.note = _("dated {0} or later").format(since)

    select = f"DocEntry,DocNum,CardCode,Cancelled,{kind.select}"

    def in_sap(condition):
        return {str(cint(row.get("DocEntry"))): row
                for row in client.get_all(kind.entity, params={"$select": select, "$filter": condition})
                if (row.get("DocType") or "rCustomer") == "rCustomer"}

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


# --------------------------------------------------------------- customers
def compare_customers(area, client, settings):
    here = dict(frappe.db.sql(
        """
        SELECT party, SUM(debit) - SUM(credit) FROM `tabGL Entry`
        WHERE party_type = 'Customer' AND company = %s AND is_cancelled = 0
        GROUP BY party
        """, (_company(),)))
    customers = {c.custom_sap_cardcode: c for c in frappe.get_all(
        "Customer", filters={"custom_sap_cardcode": ("is", "set")},
        fields=["name", "customer_name", "custom_sap_cardcode"])}

    owing = {row.get("CardCode"): flt(row.get("CurrentAccountBalance")) for row in _balances(client)}
    for code, customer in customers.items():
        ours, theirs = flt(here.pop(customer.name, 0)), owing.pop(code, 0)
        if ours or theirs:
            area.compare(f"{code} {customer.customer_name}", ours, theirs, "Customer", customer.name)
    for party, balance in here.items():
        if abs(flt(balance)) > area.tolerance:
            area.compare(party, balance, 0, "Customer", party, _("customer has no SAP CardCode"))
    for code, balance in owing.items():
        if abs(balance) > area.tolerance:
            area.compare(code, 0, balance, reason=_("customer is not in ERPNext"))


def _balances(client):
    select = {"$select": "CardCode,CurrentAccountBalance"}
    customer = "CardType eq 'cCustomer'"
    try:
        # Only those who owe something: a fraction of a long customer list.
        return client.get_all("BusinessPartners", params=dict(
            select, **{"$filter": f"{customer} and CurrentAccountBalance ne 0"}))
    except SAPError as e:
        if not e.refused:
            raise
        return client.get_all("BusinessPartners", params=dict(select, **{"$filter": customer}))


# --------------------------------------------------------------- van stock
def compare_stock(area, client, settings):
    """Vans only, unless the main warehouse is kept in step as well."""
    area.tolerance = 0.001                              # pieces, not money
    keeps_all = settings.receipt_mode == "Material Transfer"
    # Several warehouses here can be one in SAP: their stock counts together.
    in_sap = {row.erpnext_warehouse: row.sap_warehouse_code
              for row in settings.warehouse_mappings or []
              if keeps_all or cint(row.is_van_warehouse)}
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

    def label(item_code, code):
        return f"{item_code} — {', '.join(warehouses[code])}"

    for item in _stocked_items(client):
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


def _stocked_items(client):
    """What SAP has in stock, and where."""
    select = {"$select": "ItemCode,ItemWarehouseInfoCollection"}
    try:
        # Each item comes with a line for every warehouse there is, so ask
        # only for those there is any of.
        return client.get_all("Items", params=dict(select, **{"$filter": "QuantityOnStock ne 0"}))
    except SAPError as e:
        if not e.refused:
            raise
        return client.get_all("Items", params=select)


# ----------------------------------------------------------- cash and bank
def compare_accounts(area, client, settings):
    # Every van can have a cash account here and all of them one in SAP.
    accounts = {}
    for account in frappe.get_all(
            "Account",
            filters={"company": _company(), "is_group": 0, "account_type": ("in", ["Cash", "Bank"]),
                     "custom_sap_gl_account": ("is", "set")},
            fields=["name", "custom_sap_gl_account"], order_by="name asc"):
        accounts.setdefault(account.custom_sap_gl_account.strip(), []).append(account.name)
    if not accounts:
        area.note = _("no cash or bank account has a SAP G/L Account set")
        return
    if cint(settings.get("push_expense_journals")):
        area.note = _("an expense sent to SAP as a journal voucher counts there once somebody posts it")
    here = dict(frappe.db.sql(
        """
        SELECT account, SUM(debit) - SUM(credit) FROM `tabGL Entry`
        WHERE account IN %(accounts)s AND is_cancelled = 0 GROUP BY account
        """, {"accounts": tuple(name for names in accounts.values() for name in names)}))
    codes, theirs = list(accounts), {}
    for start in range(0, len(codes), 20):
        wanted = " or ".join(f"Code eq {odata_text(code)}" for code in codes[start:start + 20])
        for row in client.get_all("ChartOfAccounts", params={
                "$select": "Code,Balance", "$filter": wanted}):
            theirs[row.get("Code")] = flt(row.get("Balance"))
    for code, names in accounts.items():
        area.compare(", ".join(names), sum(flt(here.get(name)) for name in names), theirs.get(code, 0),
                     "Account", names[0], "" if code in theirs else _("SAP has no account {0}").format(code))


AREAS = (
    ("Invoices", partial(compare_documents, INVOICES)),
    ("Credit Notes", partial(compare_documents, CREDIT_NOTES)),
    ("Payments", partial(compare_documents, PAYMENTS)),
    ("Customer Balances", compare_customers),
    ("Van Stock", compare_stock),
    ("Cash and Bank", compare_accounts),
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
