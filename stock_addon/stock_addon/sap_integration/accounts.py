# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""The general ledger: chart of accounts, cost centres and rates of exchange
from SAP, and the journals people enter, both ways.

SAP is the master of the first three. An account or cost centre that is here
already is left as it is: it is found by its SAP code and never renamed or
moved, because people arrange the chart they report from. Only what is missing
is made, in the place it has in SAP.

Journals: the ones somebody typed in, and those of what has no document of its
own here: a deposit, and a payment to an account instead of to a supplier. All
others belong to a document, which is copied as itself.

    in SAP             here
    /JournalEntries    Journal Entry                              <JdtNum>
                       Payment Entry between accounts of ours     JE-<JdtNum>

A journal of ours is recognised by its Reference 2, which holds its number
here, and by the number SAP gave it. SAP cancels a journal with a second one
the other way round, and that one comes in like any other.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    log_left_out,
    log_sap,
    note_pushed,
    odata_text,
    pushed_from_here,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap, not_sent, to_sap
from stock_addon.stock_addon.sap_integration.lookups import (
    account_for,
    company,
    cost_centre_for,
    dimension_for,
    party_for,
    refuse_unwanted,
    sap_currency,
)
from stock_addon.stock_addon.sap_integration.partners import KINDS, card_code
from stock_addon.stock_addon.sap_integration.pulling import (
    Skip,
    Source,
    Stream,
    enter,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.sending import SYNCED, Flow, register
from stock_addon.stock_addon.sap_integration.transactions import _account_code, _sap_date

ENTITY = "JournalEntries"
# Which kind of document SAP made a journal for (OriginalJournal).
MANUAL, DEPOSIT = "ttJournalEntry", "ttDeposit"
PAYMENTS = ("ttReceipt", "ttVendorPayment")


def of_kind(*kinds):
    """The $filter for journals of these kinds."""
    return " or ".join(f"OriginalJournal eq '{kind}'" for kind in kinds)


# ------------------------------------------------------ the chart of accounts
# The drawers of a SAP chart are named by whoever set it up, and always in
# this order.
_KIND_BY_NAME = (("asset", "Asset"), ("liabilit", "Liability"), ("equity", "Equity"), ("capital", "Equity"),
                 ("reserve", "Equity"), ("cost", "Expense"), ("expen", "Expense"), ("tax", "Expense"),
                 ("revenue", "Income"), ("turnover", "Income"), ("income", "Income"), ("sales", "Income"))
_KIND_BY_PLACE = ("Asset", "Liability", "Equity", "Income")


def sync_chart_of_accounts():
    """Make the accounts SAP has and this site has not."""
    with single_flight("accounts", seconds=1800, fresh=True) as lock:
        if not lock.acquired:
            return _("The accounts are being read already — try again in a moment.")
        return _sync_accounts(lock)


def _sync_accounts(lock):
    rows = SAPClient().get_all("ChartOfAccounts", params={
        "$select": "Code,Name,FatherAccountKey,AccountLevel,ActiveAccount,CashAccount,AcctCurrency,"
                   "FrozenFor,FormatCode"})
    firm = company()
    here, by_number = {}, {}
    for account in frappe.get_all("Account", filters={"company": firm}, order_by="lft asc",
                                  fields=["name", "is_group", "parent_account", "root_type", "account_number",
                                          "custom_sap_gl_account"]):
        if (account.custom_sap_gl_account or "").strip():
            here.setdefault(account.custom_sap_gl_account.strip(), account)
        if (account.account_number or "").strip():
            by_number.setdefault(account.account_number.strip(), account)
    for number, account in by_number.items():
        here.setdefault(number, account)
    roots = {}
    for root in frappe.get_all("Account", filters={"company": firm, "is_group": 1, "parent_account": ("is", "not set")},
                               fields=["name", "root_type", "is_group"], order_by="creation asc"):
        roots.setdefault(root.root_type, root)

    drawers = sorted((row for row in rows if cint(row.get("AccountLevel")) == 1), key=lambda row: str(row["Code"]))
    kinds = {row["Code"]: _kind_of(row, place) for place, row in enumerate(drawers)}
    created, problems = 0, []
    for row in sorted(rows, key=lambda row: (cint(row.get("AccountLevel")), str(row.get("Code")))):
        code = (row.get("Code") or "").strip()
        if not code or code in here or row.get("FrozenFor") == "tYES":
            continue
        if code in kinds:
            root = roots.get(kinds[code])
            if root and list(kinds.values()).count(kinds[code]) == 1:
                here[code] = root               # the one drawer of its kind: the root itself
                continue
            parent = root
        else:
            parent = here.get((row.get("FatherAccountKey") or "").strip())
            if parent and not cint(parent.is_group):
                # A title in SAP and a plain account here can hold nothing.
                parent = frappe._dict(name=parent.parent_account, is_group=1) if parent.parent_account else None
        if not parent:
            problems.append(f"{code} {row.get('Name')}: no account here for the one above it in SAP, "
                            f"{row.get('FatherAccountKey') or 'the top of the chart'}. Set 'SAP G/L Account' on the "
                            "group it belongs under")
            continue
        frappe.db.savepoint("sap_account")
        try:
            here[code] = _make_account(row, code, parent.name, firm)
        except Exception as e:
            frappe.db.rollback(save_point="sap_account")
            frappe.clear_messages()
            problems.append(f"{code} {row.get('Name')}: {str(e)[:300]}")
            continue
        created += 1
        if not created % 50:
            frappe.db.commit()                  # a long first run keeps what it did
            lock.extend()
    message = _("Accounts synced from SAP: {0} created, {1} scanned").format(created, len(rows))
    message += log_left_out("ChartOfAccounts", problems)
    if created:
        log_sap("Masters", "Success", "ChartOfAccounts", message=message)
    frappe.db.commit()
    return message


def _kind_of(row, place):
    name = (row.get("Name") or "").casefold()
    return next((kind for word, kind in _KIND_BY_NAME if word in name),
                _KIND_BY_PLACE[place] if place < len(_KIND_BY_PLACE) else "Expense")


def _make_account(row, code, parent, firm):
    group = row.get("ActiveAccount") == "tNO"
    name = " ".join((row.get("Name") or code).split())
    # With segments SAP keeps an inner key, and shows people the FormatCode.
    number = (row.get("FormatCode") or "").strip() if code.startswith("_SYS") else code
    doc = frappe.new_doc("Account")
    doc.update({
        "account_name": name, "account_number": number or code, "company": firm, "parent_account": parent,
        "is_group": int(group), "custom_sap_gl_account": code,
    })
    if not group and row.get("CashAccount") == "tYES":
        # SAP has one word for the two. Named otherwise than cash, it is a bank's.
        cash = any(word in name.casefold() for word in ("cash", "petty", "till", "safe", "float"))
        doc.account_type = "Cash" if cash else "Bank"
    currency = (row.get("AcctCurrency") or "").strip()
    if len(currency) == 3 and frappe.db.exists("Currency", currency):       # '##' = any
        doc.account_currency = currency
    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    return frappe._dict(name=doc.name, is_group=int(group), parent_account=parent)


# --------------------------------------------------------------- cost centres
def sync_cost_centres():
    """Make the cost centres SAP has and this site has not, and tie the ones
    that are here to theirs."""
    with single_flight("cost_centres", fresh=True) as lock:
        if not lock.acquired:
            return _("The cost centres are being read already — try again in a moment.")
        rows = [row for row in SAPClient().get_all("ProfitCenters", params={
            "$select": "CenterCode,CenterName,InWhichDimension,Active"})
            # one that comes with SAP and is nobody's
            if (row.get("CenterCode") or "").strip() and row["CenterCode"].casefold() not in ("center_z", "centre_z")]
        return _cost_centres(rows)


def _cost_centres(rows):
    firm = company()
    linked, free = {}, {}
    for centre in frappe.get_all(
            "Cost Center", filters={"company": firm, "is_group": 0}, order_by="lft asc",
            fields=["name", "cost_center_name", "cost_center_number", "custom_sap_cost_centre",
                    "custom_sap_dimension"]):
        if (centre.custom_sap_cost_centre or "").strip():
            linked[centre.custom_sap_cost_centre.strip()] = centre
            continue
        for known in (centre.cost_center_number, centre.cost_center_name):
            if known:
                free.setdefault(" ".join(known.split()).casefold(), centre)
    many = len({cint(row.get("InWhichDimension")) for row in rows}) > 1
    created = tied = 0
    problems = []
    for row in rows:
        code, name = row["CenterCode"].strip(), " ".join((row.get("CenterName") or "").split())
        dimension = max(1, cint(row.get("InWhichDimension")))
        if code in linked:
            if cint(linked[code].custom_sap_dimension) != dimension:
                frappe.db.set_value("Cost Center", linked[code].name, "custom_sap_dimension", dimension,
                                    update_modified=False)
            continue
        if row.get("Active") == "tNO":
            continue
        found = next((free.pop(each.casefold()) for each in (code, name) if each.casefold() in free), None)
        if found and not found.taken:
            found.taken = True
            frappe.db.set_value("Cost Center", found.name, {
                "custom_sap_cost_centre": code, "custom_sap_dimension": dimension}, update_modified=False)
            tied += 1
            continue
        frappe.db.savepoint("sap_cost_centre")
        try:
            frappe.get_doc({
                "doctype": "Cost Center", "cost_center_name": name or code, "cost_center_number": code,
                "company": firm, "is_group": 0, "custom_sap_cost_centre": code, "custom_sap_dimension": dimension,
                "parent_cost_center": _above(firm, dimension if many else None),
            }).insert(ignore_permissions=True)
            created += 1
        except Exception as e:
            frappe.db.rollback(save_point="sap_cost_centre")
            frappe.clear_messages()
            problems.append(f"{code} {name}: {str(e)[:300]}")
    message = _("Cost centres synced from SAP: {0} created, {1} tied to one already here, {2} scanned").format(
        created, tied, len(rows)) + log_left_out("ProfitCenters", problems)
    if created or tied:
        log_sap("Masters", "Success", "ProfitCenters", message=message)
    frappe.db.commit()
    return message


def _above(firm, dimension):
    root = frappe.db.get_value(
        "Cost Center", {"company": firm, "is_group": 1, "parent_cost_center": ("is", "not set")}, "name")
    if not dimension:
        return root
    # A cost centre of one kind must not be taken for one of another.
    name = f"SAP Dimension {dimension}"
    group = frappe.db.get_value("Cost Center", {"company": firm, "cost_center_name": name, "is_group": 1}, "name")
    return group or frappe.get_doc({
        "doctype": "Cost Center", "cost_center_name": name, "company": firm, "is_group": 1,
        "parent_cost_center": root}).insert(ignore_permissions=True).name


# ----------------------------------------------------------- rates of exchange
def sync_exchange_rates():
    """Today's rates, as SAP has them."""
    client = SAPClient()
    local = (_plain(client.post("SBOBobService_GetLocalCurrency", None)) or "").strip()
    ours = frappe.get_cached_value("Company", company(), "default_currency")
    if local != ours:
        return _("SAP keeps its books in {0} and this company in {1}: its rates say nothing here.").format(
            local or "?", ours)
    # tNO: SAP writes down how much of the other currency one of its own buys.
    indirect = (client.post("CompanyService_GetAdminInfo", None) or {}).get("DirectIndirectRate") == "tNO"
    enabled = set(frappe.get_all("Currency", filters={"enabled": 1}, pluck="name"))
    changed, today = [], nowdate()
    for row in client.get_all("Currencies", params={"$select": "Code"}):
        currency = (row.get("Code") or "").strip()
        if currency == local or currency not in enabled:
            continue
        try:
            rate = flt(_plain(client.post("SBOBobService_GetCurrencyRate", {
                "Currency": currency, "Date": today.replace("-", "")})))
        except SAPError as e:
            if not e.refused:
                raise
            continue                            # nobody has entered one for today
        if rate > 0:
            changed += _set_rate(currency, ours, today, 1 / rate if indirect else rate)
    if changed:
        log_sap("Masters", "Success", "ExchangeRates", message=", ".join(changed))
        frappe.db.commit()
    return _("Rates of exchange taken from SAP for {0}: {1}").format(today, ", ".join(changed) or _("no change"))


def _plain(answer):
    """The one value a service answers with, bare or wrapped."""
    return answer.get("value") if isinstance(answer, dict) else answer


def _set_rate(currency, ours, date, rate):
    held = frappe.db.get_value("Currency Exchange", {
        "from_currency": currency, "to_currency": ours, "date": date, "for_buying": 1, "for_selling": 1},
        ["name", "exchange_rate"], as_dict=True)
    if held and abs(flt(held.exchange_rate) - rate) < 1e-6 * rate:
        return []
    if held:
        frappe.db.set_value("Currency Exchange", held.name, "exchange_rate", rate)
    else:
        frappe.get_doc({"doctype": "Currency Exchange", "date": date, "from_currency": currency, "to_currency": ours,
                        "exchange_rate": rate, "for_buying": 1, "for_selling": 1}).insert(ignore_permissions=True)
    return [f"{currency} {rate:g}"]


# -------------------------------------------------------------- journals: in
def import_journal(row):
    """One journal of SAP's, as a submitted Journal Entry."""
    number, kind = str(cint(row.get("JdtNum"))), row.get("OriginalJournal") or MANUAL
    if not _wanted(kind):
        raise Skip(_("not switched on"))
    refuse_unwanted(row, "ReferenceDate")
    if frappe.db.exists("Journal Entry", {"custom_sap_docentry": number}):
        raise Skip(_("already here"))
    gone = _taken_back(row, number) if kind == DEPOSIT else None
    if gone:
        raise Skip(_("SAP took {0} back with it").format(gone))
    if _is_ours(row, number, kind):
        raise Skip(_("originated in ERPNext"))
    lines = row.get("JournalEntryLines") or []
    if kind in PAYMENTS and any(_partner_code(line) for line in lines):
        raise Skip(_("the payment of a customer or supplier, which is copied as one"))

    doc = frappe.new_doc("Journal Entry")
    doc.voucher_type = "Contra Entry" if kind == DEPOSIT else "Journal Entry"
    doc.company = company()
    doc.posting_date = str(row.get("ReferenceDate"))[:10]
    doc.user_remark = " ".join((row.get("Memo") or "").split()) or None
    paper = next((row[field].strip() for field in ("Reference", "BaseReference") if (row.get(field) or "").strip()), "")
    if paper:
        doc.cheque_no, doc.cheque_date = paper, str(row.get("TaxDate") or row.get("ReferenceDate"))[:10]
    doc.custom_sap_docentry, doc.custom_sap_docnum = number, str(row.get("Number") or "")
    doc.custom_sap_sync_status, doc.custom_from_sap = SYNCED, 1
    for line in lines:
        _add_line(doc, line)
    if not doc.get("accounts"):
        raise Skip(_("no amounts on it"))
    if kind == DEPOSIT:
        _name_the_route(doc, lines)
    doc.flags.ignore_exchange_rate = True
    # Not submit(): ERPNext leaves a long journal to a job of its own, and a
    # draft would stay behind if that failed.
    enter(doc, "_submit")
    return "Journal Entry", doc.name


def _wanted(kind):
    """Whether journals of this kind are copied. All others belong to a
    document, which is copied as itself."""
    if kind in PAYMENTS:
        return integration_enabled("pull_account_payments")
    return kind in (MANUAL, DEPOSIT) and from_sap("deposits" if kind == DEPOSIT else "manual_journals")


def _taken_back(row, number):
    """SAP cancels a deposit with a second journal for it, the other way round.
    What it is here is cancelled then, like anything else SAP cancels: beside
    a second journal the cash would still be in the report on banking.

    Returns the name of what is cancelled, by this or earlier, or None."""
    entry = cint(row.get("Original"))
    if not entry or not integration_enabled("pull_cancellations"):
        return None
    for line in row.get("JournalEntryLines") or []:
        account = flt(line.get("Debit")) > flt(line.get("Credit")) and account_for(line.get("AccountCode"))
        if account and frappe.get_cached_value("Account", account, "account_type") == "Bank":
            return None                         # money into the bank, as a deposit should be
    first = next(iter(SAPClient().get_all(ENTITY, params={
        "$select": "JdtNum,Number", "$orderby": "JdtNum asc", "$top": 1,
        "$filter": f"({of_kind(DEPOSIT)}) and Original eq {entry} and JdtNum lt {number}"})), None)
    if not first:
        return None
    from stock_addon.stock_addon.sap_integration.document_pull import cancel_here
    for doctype, held in (("Journal Entry", f"{DEPOSIT_PREFIX}{entry}"), ("Payment Entry", f"{DEPOSIT_PREFIX}{entry}"),
                          ("Journal Entry", str(cint(first["JdtNum"])))):
        name = frappe.db.get_value(doctype, {"custom_sap_docentry": held, "docstatus": (">", 0)}, "name")
        if name:
            if cint(frappe.db.get_value(doctype, name, "docstatus")) == 1:
                cancel_here(doctype, name, "Deposits", first.get("Number") or entry, marked_there=False)
            return name
    return None


def _is_ours(row, number, kind):
    """Whether it was sent from here. One that only carries our number is
    something else: SAP takes a journal back with another one, and may copy
    the reference."""
    if kind == DEPOSIT:
        entry = cint(row.get("Original"))
        if entry and (pushed_from_here("Deposits", entry) or any(
                frappe.db.exists(doctype, {"custom_sap_docentry": f"{DEPOSIT_PREFIX}{entry}"})
                for doctype in ("Journal Entry", "Payment Entry"))):
            return True
    name = (row.get("Reference2") or "").strip() if kind == MANUAL else ""
    for doctype in ("Journal Entry", "Payment Entry"):
        held = name and frappe.db.get_value(doctype, name, ["custom_sap_docentry", "docstatus"], as_dict=True)
        if held:
            entry = (held.custom_sap_docentry or "").rsplit("-", 1)[-1]
            return not entry or entry == number or cint(held.docstatus) == 2
    memo = (row.get("Memo") or "").strip()
    if memo.startswith("SalesPro ") and frappe.db.exists("Field Expense", memo.split()[1]):
        return True                             # its voucher, approved over there
    return pushed_from_here(ENTITY, number, name) or bool(frappe.db.exists("SAP Integration Log", {
        "direction": "Push", "status": "Success", "endpoint": ENTITY, "sap_docentry": number}))


def _partner_code(line):
    """The CardCode a line is for, or "": then it is for the account."""
    card = (line.get("ShortName") or "").strip()
    return card if card != (line.get("AccountCode") or "").strip() else ""


def _add_line(doc, line):
    amount = flt(line.get("Debit"), 6) - flt(line.get("Credit"), 6)     # some take things back below zero
    foreign = flt(line.get("FCDebit"), 6) - flt(line.get("FCCredit"), 6)
    if not amount and not foreign:
        return
    card, row = _partner_code(line), {}
    if card:
        row["party_type"], row["party"] = _partner(card)
        from erpnext.accounts.party import get_party_account
        row["account"] = get_party_account(row["party_type"], row["party"], doc.company)
    else:
        row["account"] = need_account(line.get("AccountCode"))
    ours = frappe.get_cached_value("Company", doc.company, "default_currency")
    held_in = frappe.get_cached_value("Account", row["account"], "account_currency") or ours
    rate = 1
    if held_in != ours:
        if (line.get("FCCurrency") or "").strip() != held_in or not foreign:
            raise ValueError(f"account {row['account']} is kept in {held_in}, and SAP gives no amount in {held_in}")
        rate, amount = abs(amount / foreign), foreign
        doc.multi_currency = 1
    row.update({
        "debit_in_account_currency" if amount > 0 else "credit_in_account_currency": abs(amount),
        "exchange_rate": rate,
        # Income and expense accounts take none without.
        "cost_center": cost_centre_for(line) or frappe.get_cached_value("Company", doc.company, "cost_center"),
        "user_remark": " ".join((line.get("LineMemo") or "").split()) or None,
    })
    doc.append("accounts", row)


def _name_the_route(doc, lines):
    """Van cash that was banked is reported by route, which is the cost centre.
    SAP does not ask for one on a deposit, but the van's cash account says it."""
    centre = next(filter(None, map(cost_centre_for, lines)), None)
    for row in doc.accounts if not centre else ():
        people = frappe.get_all("Sales Person", filters={"custom_cash_account": row.account}, pluck="name", limit=2)
        # Shared by several vans, it does not say which of them it was.
        centre = len(people) == 1 and frappe.db.get_value(
            "Cost Center", {"cost_center_name": people[0], "company": doc.company, "is_group": 0}, "name")
        if centre:
            break
    for row in doc.accounts if centre else ():
        row.cost_center = centre


def _partner(card):
    for party_type in KINDS:
        name = frappe.db.get_value(party_type, {"custom_sap_cardcode": card}, "name") or frappe.db.exists(
            party_type, card)
        if name:
            return party_type, name
    return "Customer", party_for("Customer", card)          # which says what to do about it


def need_account(code):
    account = account_for(code)
    if not account:
        raise ValueError(f"SAP G/L account {code or '?'} is on no account here. Switch on 'Sync Chart of Accounts' "
                         "in SAP Integration Settings, or set it as the 'SAP G/L Account' of the one it is")
    return account


# ------------------------------------------------------------- journals: out
# What people choose from. The others are made by ERPNext, for something that
# SAP works out for itself.
TYPED = ("Journal Entry", "Inter Company Journal Entry", "Bank Entry", "Cash Entry", "Credit Card Entry",
         "Debit Note", "Credit Note", "Contra Entry", "Excise Entry", "Write Off Entry")


# Before SAP's number of a deposit, which has nothing to do with its journals'.
DEPOSIT_PREFIX = "DEP-"


def typed_in(doc):
    """Whether somebody entered this, as a journal or as money moved from one
    of our accounts to another."""
    if doc.doctype == "Payment Entry":
        return doc.get("payment_type") == "Internal Transfer"
    return (doc.voucher_type in TYPED and doc.get("is_opening") != "Yes"
            and not cint(doc.get("is_system_generated"))
            and not doc.flags.for_field_expense
            and not frappe.db.exists("Field Expense", {"journal_entry": doc.name}))


def cash_banked(doc):
    """(cash account, bank account, amount, cost centre) where all a document
    does is take cash to the bank, or None. SAP calls that a deposit."""
    if doc.doctype == "Payment Entry":
        if doc.get("deductions") or doc.get("taxes"):
            return None
        moves = [(doc.paid_from, -flt(doc.paid_amount), doc.get("cost_center")),
                 (doc.paid_to, flt(doc.received_amount), doc.get("cost_center"))]
    else:
        moves = [(row.account, flt(flt(row.debit) - flt(row.credit), 6), row.get("cost_center"))
                 for row in doc.get("accounts") if flt(row.debit) != flt(row.credit)]
    if len(moves) != 2:
        return None
    (cash, out, one), (bank, into, other) = sorted(moves, key=lambda move: move[1])
    ours = frappe.get_cached_value("Company", doc.company, "default_currency")
    for account, wanted in ((cash, "Cash"), (bank, "Bank")):
        kind, currency = frappe.get_cached_value("Account", account, ["account_type", "account_currency"]) or ("", "")
        if kind != wanted or (currency or ours) != ours:
            return None
    # The one SAP knows, if it is not the same on both.
    centre = next((each for each in (other, one) if dimension_for(each)), other or one)
    return (cash, bank, into, centre) if abs(out + into) < 0.005 < into else None


def goes_as_deposit(doc):
    """Where deposits are not sent and other journals are, cash that was banked
    goes as one of those: SAP's books are the same either way."""
    return bool(typed_in(doc) and cash_banked(doc)) and (to_sap("deposits") or not to_sap("manual_journals"))


def _books_anything(doc):
    """Setting one invoice off against another moves nothing in the ledger."""
    sums = {}
    for row in doc.get("accounts"):
        key = (row.account, row.get("party"))
        sums[key] = sums.get(key, 0) + flt(row.debit) - flt(row.credit)
    return any(flt(amount, 2) for amount in sums.values())


def journal_payload(doc, rows, remark=None):
    """`rows`: account, party, debit and credit, in both currencies."""
    ours = frappe.get_cached_value("Company", doc.company, "default_currency")
    lines = []
    for row in rows:
        if not flt(row.debit) and not flt(row.credit):
            continue
        line = {"Debit": flt(row.debit), "Credit": flt(row.credit)}
        if row.get("party") and row.get("party_type") in KINDS:
            line["ShortName"] = card_code(row.party_type, row.party)
        else:
            line["AccountCode"] = _account_code(row.account)
        if row.get("account_currency") and row.account_currency != ours:
            line.update(FCCurrency=sap_currency(row.account_currency), FCDebit=flt(row.debit_in_account_currency),
                        FCCredit=flt(row.credit_in_account_currency))
        if row.get("user_remark"):
            line["LineMemo"] = row.user_remark[:50]
        line.update(dimension_for(row.get("cost_center")))
        lines.append(line)
    date = _sap_date(doc.posting_date)
    payload = {"ReferenceDate": date, "DueDate": _sap_date(doc.get("due_date")) or date, "TaxDate": date,
               "Memo": " ".join((remark or doc.name).split())[:50], "Reference2": doc.name,
               "JournalEntryLines": lines}
    paper = (doc.get("cheque_no") or doc.get("reference_no") or "").strip()
    if paper:
        payload["Reference"] = paper[:100]
    return payload


def _transfer_rows(doc):
    """Money moved between two accounts of ours, as the journal it books."""
    if doc.get("taxes"):
        raise SAPError(f"{doc.name} has taxes on it. Enter this one in SAP by hand.")
    rows = [
        {"account": doc.paid_from, "account_currency": doc.get("paid_from_account_currency"),
         "credit": doc.base_paid_amount, "credit_in_account_currency": doc.paid_amount},
        {"account": doc.paid_to, "account_currency": doc.get("paid_to_account_currency"),
         "debit": doc.base_received_amount, "debit_in_account_currency": doc.received_amount},
    ]
    for row in doc.get("deductions") or []:
        rows.append({"account": row.account, "cost_center": row.cost_center, "user_remark": row.get("description"),
                     "debit" if flt(row.amount) > 0 else "credit": abs(flt(row.amount))})
    return [frappe._dict({"cost_center": doc.get("cost_center")}, **row) for row in rows]


def _by_reference(doc):
    return f"Reference2 eq {odata_text(doc.name)}"


def take_journal_back(doc):
    client = SAPClient()
    number = cint((doc.get("custom_sap_docentry") or "").rsplit("-", 1)[-1])
    if not number:
        # A send whose answer was lost may still have arrived.
        rows = client.get(ENTITY, params={"$select": "JdtNum", "$filter": _by_reference(doc), "$top": 1}).get("value")
        if not rows:
            return
        number = cint(rows[0]["JdtNum"])
    take_back(doc, client, ENTITY, number, "Cancel", lambda: client.get_one(ENTITY, number), MANUAL)


def take_back(doc, client, entity, key, action, booked, kind):
    """Have SAP cancel a journal or deposit of ours, and know the journal it
    does that with.

    That is a new one, the other way round. The pull would take it for
    somebody's and book it here, where ours is cancelled already. So nothing is
    pulled until it has been found, and its number is kept. `booked()`: the
    journal that is to be taken back.
    """
    with single_flight(f"pull:{ENTITY}", seconds=120) as lock:
        if not lock.acquired:
            raise SAPError("SAP's journals are being read at this moment. This is tried again by itself.")
        ours = booked()
        try:
            client.cancel(entity, key, action)
        except SAPError as e:
            # Done the last time perhaps, when the answer was lost.
            if not e.refused or not ours or not _note_reversal(client, doc, ours, kind):
                raise
        else:
            if ours:
                _note_reversal(client, doc, ours, kind)


def _note_reversal(client, doc, ours, kind):
    opposite = sorted((account, -amount) for account, amount in _signature(ours))
    for row in client.get_all(ENTITY, params={
            "$filter": f"JdtNum gt {cint(ours['JdtNum'])} and ({of_kind(kind)})",
            "$orderby": "JdtNum desc", "$top": 50}):
        if _signature(row) == opposite:
            note_pushed(ENTITY, row["JdtNum"], doc.name)
            log_sap("Push", "Success", ENTITY, doc.doctype, doc.name, row["JdtNum"],
                    f"SAP took journal {ours.get('Number') or ours['JdtNum']} back with journal "
                    f"{row.get('Number') or row['JdtNum']}")
            # Somebody had cancelled it there before, and that has come in.
            copy = frappe.db.get_value("Journal Entry", {
                "custom_sap_docentry": str(cint(row["JdtNum"])), "custom_from_sap": 1, "docstatus": 1}, "name")
            if copy:
                from stock_addon.stock_addon.sap_integration.document_pull import cancel_here
                cancel_here("Journal Entry", copy, ENTITY, row.get("Number"), marked_there=False)
            return True
    return False


def _signature(row):
    return sorted(((line.get("ShortName") or line.get("AccountCode") or ""),
                   flt(flt(line.get("Debit")) - flt(line.get("Credit")), 2))
                  for line in row.get("JournalEntryLines") or [])


# What they have in common.
_JOURNAL = dict(
    label="Journal Entry",
    endpoint=lambda doc: ENTITY,
    automatic=lambda doc: to_sap("manual_journals"),
    blocked=lambda doc: not_sent("manual_journals"),
    find=_by_reference,
    find_fields="JdtNum,Number",                # nothing on it says cancelled
    key="JdtNum",
    number="Number",
    undo=take_journal_back,
)

register(Flow(
    doctype="Journal Entry",
    build=lambda doc: journal_payload(doc, doc.get("accounts"), doc.get("user_remark") or doc.get("title")),
    # A deposit is sent by banking.py.
    applies=lambda doc: typed_in(doc) and not goes_as_deposit(doc) and _books_anything(doc),
    **_JOURNAL))

register(Flow(
    doctype="Payment Entry",
    build=lambda doc: journal_payload(doc, _transfer_rows(doc)),
    applies=lambda doc: typed_in(doc) and not goes_as_deposit(doc),
    filters={"docstatus": 1, "payment_type": "Internal Transfer"},
    prefix="JE-",
    **_JOURNAL))


def _journals(order, on, *kinds, mark=""):
    register_stream(Stream(source=Source(ENTITY, "JdtNum", "Number", only=f"({of_kind(*kinds)})"),
                           on=on, handle=import_journal, order=order, mark=mark))


# After the payments: only what none of those accounts for.
_journals(84, lambda: from_sap("deposits"), DEPOSIT, mark="JournalEntries of deposits")
_journals(86, lambda: integration_enabled("pull_account_payments"), *PAYMENTS, mark="JournalEntries of payments")
_journals(90, lambda: from_sap("manual_journals"), MANUAL)


# --------------------------------------------------------------- fixed assets
def sync_fixed_assets():
    """The register of fixed assets, as SAP has it.

    What an asset cost and is still worth comes from SAP's own books, and is
    brought up to date here. No depreciation is run on them here: SAP runs it,
    and its journals are not a person's.
    """
    with single_flight("assets", seconds=1800, fresh=True) as lock:
        if not lock.acquired:
            return _("The fixed assets are being read already — try again in a moment.")
        client, problems, counts = SAPClient(), [], {"created": 0, "updated": 0}
        rows = client.get_all("Items", params={
            "$select": "ItemCode,ItemName,AssetClass,AssetStatus,CapitalizationDate,AssetSerialNumber,Location",
            "$filter": "ItemType eq 'itFixedAssets'"})
        classes = {row.get("Code"): (row.get("Description") or row.get("Code")) for row in client.get_all(
            "AssetClasses", params={"$select": "Code,Description"})} if rows else {}
        year = _financial_year(client) if rows else {}
        for row in rows:
            if row.get("AssetStatus") != "asActive":
                continue                        # not in use yet, or gone
            frappe.db.savepoint("sap_asset")
            try:
                done = _take_asset(client, row, classes, year)
            except SAPError as e:
                if not e.refused:
                    raise
                problems.append(f"{row['ItemCode']}: {str(e)[:300]}")
            except Exception as e:
                frappe.db.rollback(save_point="sap_asset")
                frappe.clear_messages()
                problems.append(f"{row['ItemCode']} {row.get('ItemName')}: {str(e)[:300]}")
            else:
                if done:
                    counts[done] += 1
                    frappe.db.commit()
        message = _("Fixed assets synced from SAP: {0} created, {1} updated, {2} scanned").format(
            counts["created"], counts["updated"], len(rows)) + log_left_out("FixedAssets", problems)
        if any(counts.values()):
            log_sap("Masters", "Success", "FixedAssets", message=message)
        frappe.db.commit()
        return message


def _financial_year(client):
    """What SAP is asked for the values of: this year, in its main books."""
    areas = client.get_all("DepreciationAreas", params={"$select": "Code,AreaType,MainBookingArea"})
    areas.sort(key=lambda area: (area.get("MainBookingArea") != "tYES", area.get("AreaType") != "atPostingtoGL"))
    if not areas:
        raise SAPError("SAP has no depreciation area, so it keeps no values of its fixed assets.")
    today = getdate(nowdate())
    periods = client.post("CompanyService_GetPeriods", None).get("value") or []
    for one in sorted(periods, key=lambda each: -cint(each.get("AbsoluteEntry"))):
        period = client.post("CompanyService_GetPeriod", {
            "PeriodCategoryParams": {"AbsoluteEntry": cint(one.get("AbsoluteEntry"))}})
        begins, ends = (str(period.get(field) or "")[:10] for field in ("FromPostingDate", "ToPostingDate"))
        if begins and ends and getdate(begins) <= today <= getdate(ends):
            return {"DepreciationArea": areas[0]["Code"], "FiscalYear": period.get("PeriodCategory")}
    raise SAPError("SAP has no financial year for today.")


def _take_asset(client, row, classes, year):
    """Enter one asset, or bring what it is worth up to date. Returns which of
    the two, or None where there is nothing to do."""
    code = row["ItemCode"].strip()
    values = client.post("FixedAssetItemsService_GetAssetEndBalance", {
        "FixedAssetValuesParams": dict(year, ItemCode=code)})
    values = values.get("FixedAssetEndBalance") or values
    cost, worth = flt(values.get("AcquisitionCost"), 2), flt(values.get("NetBookValue"), 2)
    if cost <= 0:
        return None                             # nothing was paid for it yet
    meta = frappe.get_meta("Asset")
    price = "net_purchase_amount" if meta.has_field("net_purchase_amount") else "gross_purchase_amount"
    figures = {price: cost, "opening_accumulated_depreciation": flt(cost - worth, 2)}

    held = frappe.db.get_value("Asset", {"item_code": code, "docstatus": 1, "company": company()},
                               ["name", *figures], as_dict=True)
    if held:
        if all(abs(flt(held[field]) - value) < 0.01 for field, value in figures.items()):
            return None
        doc = frappe.get_doc("Asset", held.name)
        extra = {"total_asset_cost": cost} if meta.has_field("total_asset_cost") else {}
        doc.db_set(dict(figures, value_after_depreciation=worth, **extra))
        doc.set_status()
        return "updated"

    category = _asset_category(classes.get(row.get("AssetClass")) or row.get("AssetClass"))
    name = " ".join((row.get("ItemName") or code).split())
    bought = str(row.get("CapitalizationDate") or "")[:10] or nowdate()
    doc = frappe.new_doc("Asset")
    doc.update(dict(figures, asset_name=name, item_code=_asset_item(code, name, category), asset_category=category,
                    company=company(), location=_location(client, row.get("Location")), purchase_date=bought,
                    available_for_use_date=bought, calculate_depreciation=0))
    if meta.has_field("asset_type"):
        doc.asset_type = "Existing Asset"
    else:
        doc.is_existing_asset = 1               # ERPNext 15
    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    doc.submit()                                # one it did not buy itself is not booked again
    return "created"


def _asset_category(name):
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("it has no asset class in SAP")
    if frappe.db.exists("Asset Category", name):
        return name
    accounts = frappe.get_all("Account", pluck="name", filters={
        "company": company(), "account_type": "Fixed Asset", "is_group": 0, "disabled": 0})
    if len(accounts) != 1:
        raise ValueError(f"make an Asset Category '{name}' here first, with the accounts it is booked to")
    return frappe.get_doc({
        "doctype": "Asset Category", "asset_category_name": name,
        "accounts": [{"company_name": company(), "fixed_asset_account": accounts[0]}],
    }).insert(ignore_permissions=True).name


def _asset_item(code, name, category):
    if frappe.db.exists("Item", code):
        return code
    settings = get_settings()
    return frappe.get_doc({
        "doctype": "Item", "item_code": code, "item_name": name[:140], "is_stock_item": 0, "is_fixed_asset": 1,
        "asset_category": category, "stock_uom": frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos",
        "item_group": settings.get("default_item_group") or frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
    }).insert(ignore_permissions=True).name


def _location(client, code):
    """Where it is. ERPNext wants to know, and SAP does not always."""
    row = client.get_one("WarehouseLocations", cint(code), select="Code,Name") if cint(code) > 0 else None
    name = " ".join(((row or {}).get("Name") or _("Not stated")).split())
    if not frappe.db.exists("Location", name):
        frappe.get_doc({"doctype": "Location", "location_name": name}).insert(ignore_permissions=True)
    return name
