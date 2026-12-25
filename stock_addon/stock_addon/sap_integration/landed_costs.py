# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Freight, duty and clearing put on the cost of goods, both ways.

    SAP /LandedCosts  <->  Landed Cost Voucher

Both take goods that have been received and share the charges out over them.
How much went to each line, SAP has worked out, and the copy takes exactly
that ("Distribute Manually"). Sent the other way, SAP works it out itself, by
quantity or by value as the voucher says.

A charge in SAP is one of its landed cost codes, and each code has an account
that the forwarder's own invoice is booked to as well. A charge here has that
account and no code: it is by the account that one is found for the other.

SAP does not mark a landed cost it cancelled; it closes it, as it does one
that is finished. The journal that takes it back is what tells them apart.
"""

from collections import Counter

import frappe
from frappe import _
from frappe.utils import cint, flt

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    log_sap,
    odata_text,
    origin_reference,
    origin_text,
    pushed_from_here,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap, not_sent, to_sap
from stock_addon.stock_addon.sap_integration.lookups import account_for, company, refuse_unwanted
from stock_addon.stock_addon.sap_integration.partners import card_code
from stock_addon.stock_addon.sap_integration.pulling import (
    Followed,
    Skip,
    Source,
    Stream,
    enter,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.purchasing import Papers
from stock_addon.stock_addon.sap_integration.sending import SYNCED, Flow, is_in_sap, register
from stock_addon.stock_addon.sap_integration.trade import GOODS_RECEIPT, SUPPLIER_INVOICE, numbering
from stock_addon.stock_addon.sap_integration.transactions import _account_code, _sap_date

ENTITY, NUMBER = "LandedCosts", "LandedCostNumber"
# What the goods came in with: SAP's word for it, and what it is here.
RECEIVED_BY = {"asGoodsReceiptPO": "Purchase Receipt", "asPurchaseInvoice": "Purchase Invoice"}
NUMBER_OF = {"Purchase Receipt": GOODS_RECEIPT, "Purchase Invoice": SUPPLIER_INVOICE}
SHARED_BY = {"Qty": "asQuantity", "Amount": "asCashValueBeforeCustoms"}


def _codes(client):
    """SAP's landed cost codes: {code: row}."""
    return {row.get("Code"): row for row in client.get_all("LandedCostsCodes", params={
        "$select": "Code,Name,LandedCostsAllocationAccount"})}


# ------------------------------------------------------------- coming in
def import_landed_cost(row):
    """One SAP landed cost as a submitted Landed Cost Voucher."""
    refuse_unwanted(row, "PostingDate")
    docentry, origin = cint(row.get("DocEntry")), origin_reference(row.get("Remarks"))
    if frappe.db.exists("Landed Cost Voucher", {"custom_sap_docentry": str(docentry)}):
        raise Skip(_("already here"))
    if origin and frappe.db.exists("Landed Cost Voucher", origin):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here(ENTITY, docentry, origin):
        raise Skip(_("sent from here a moment ago"))
    charges = [charge for charge in row.get("LandedCost_CostLines") or [] if flt(charge.get("amount"))]
    if not charges:
        raise Skip(_("no charges on it"))

    client, doc = SAPClient(), frappe.new_doc("Landed Cost Voucher")
    doc.company = company()
    doc.posting_date = str(row.get("PostingDate"))[:10]
    # New ones begin with an empty row in some versions.
    for table in ("purchase_receipts", "items", "taxes"):
        doc.set(table, [])
    _charges(doc, charges, client)
    _goods(doc, row, client)
    doc.distribute_charges_based_on = "Distribute Manually"
    doc.update({"custom_sap_docentry": str(docentry), "custom_sap_docnum": str(row.get(NUMBER) or ""),
                "custom_sap_sync_status": SYNCED, "custom_from_sap": 1})
    enter(doc)
    if row.get("CustomsAffectsInventory") == "tYES" and flt(row.get("ActualCustoms")):
        log_sap("Pull", "Warning", ENTITY, doc.doctype, doc.name, message=(
            f"SAP landed cost {row.get(NUMBER)} also puts customs of {flt(row.get('ActualCustoms')):,.2f} on "
            f"the goods. It does not say which account that is from, so {doc.name} has the other charges only."))
    return doc.doctype, doc.name


def _charges(doc, charges, client):
    codes, currency = _codes(client), frappe.get_cached_value("Company", doc.company, "default_currency")
    for charge in charges:
        code = codes.get(charge.get("LandedCostCode")) or {}
        account = account_for(code.get("LandedCostsAllocationAccount"))
        if not account:
            raise ValueError(
                f"SAP's landed cost code {charge.get('LandedCostCode')} is booked to account "
                f"{code.get('LandedCostsAllocationAccount') or '(none)'}, which is not here. Put that number in "
                "'SAP G/L Account' of the Account it is, or run 'Sync Chart of Accounts'")
        doc.append("taxes", {
            "description": code.get("Name") or charge.get("LandedCostCode"),
            "expense_account": account,
            # SAP gives it in its own currency, whatever the account is in.
            "account_currency": currency,
            "exchange_rate": 1,
            "amount": flt(charge["amount"], 2),
        })


def _goods(doc, row, client):
    """The rows here of every line of goods, each with its share."""
    lines = row.get("LandedCost_ItemLines") or []
    whole = sum(charge.amount for charge in doc.taxes)
    # In SAP's own currency. Not on every version; then what the goods were
    # worth is what it went by.
    for name in ("AllocatedUnitCostsLineTotal", "TotalCosts", "BaseDocumentValueLineTotal"):
        shares = [flt(line.get(name)) for line in lines]
        if sum(shares):
            break
    else:
        raise ValueError("SAP does not say how much of it went to each line of goods")

    left, papers = whole, {}
    for line, share in zip(lines, shares):
        doctype, name, rows = _received(line, client, papers)
        quantity = sum(flt(each.qty) for each in rows)
        for each in rows:
            amount = flt(whole * share / sum(shares) * flt(each.qty) / quantity, 2)
            left = flt(left - amount, 2)
            doc.append("items", {
                "item_code": each.item_code,
                "description": each.description,
                "receipt_document_type": doctype,
                "receipt_document": name,
                "purchase_receipt_item": each.name,
                "qty": each.qty,
                "rate": each.base_rate,
                "amount": each.base_amount,
                "is_fixed_asset": each.is_fixed_asset,
                "cost_center": each.cost_center or frappe.get_cached_value("Company", doc.company, "cost_center"),
                "applicable_charges": amount,
            })
    # The last cents, or ERPNext finds that it does not add up.
    last = max(doc.get("items"), key=lambda item: item.applicable_charges)
    last.applicable_charges = flt(last.applicable_charges + left, 2)
    for (doctype, name) in papers:
        supplier, date, total = frappe.db.get_value(
            doctype, name, ["supplier", "posting_date", "base_grand_total"])
        doc.append("purchase_receipts", {
            "receipt_document_type": doctype, "receipt_document": name,
            "supplier": supplier, "posting_date": date, "grand_total": total})


def _received(line, client, papers):
    """(doctype, name, rows): what these goods came in with here.

    `papers`: {(doctype, name): its rows}, filled in as they turn up."""
    line = _first_time(line, client)
    doctype = RECEIVED_BY.get(line.get("BaseDocumentType"))
    entry, number = cint(line.get("BaseEntry")), cint(line.get("BaseLine"))
    name = doctype and frappe.db.get_value(
        doctype, {"custom_sap_docentry": str(entry), "docstatus": 1, "is_return": 0}, "name")
    what = "goods receipt" if doctype == "Purchase Receipt" else "supplier invoice"
    if not name:
        raise ValueError(f"the goods came with SAP's {what} (DocEntry {entry}), which is not here")
    if doctype == "Purchase Invoice" and not cint(frappe.db.get_value(doctype, name, "update_stock")):
        raise ValueError(f"the goods came with SAP's {what} (DocEntry {entry}), but not with {name} here: "
                         "stock moves with it only while 'Goods Receipts' come from SAP")
    if (doctype, name) not in papers:
        fields = ["name", "idx", "item_code", "description", "qty", "base_rate", "base_amount", "is_fixed_asset",
                  "cost_center", "custom_sap_line"]
        papers[doctype, name] = frappe.get_all(
            f"{doctype} Item", filters={"parent": name}, fields=fields, order_by="idx asc")
    lines = numbering(doctype, name, papers[doctype, name])
    rows = [each for each in papers[doctype, name] if each.name in lines
            and lines[each.name][0] <= number <= (number if lines[each.name][1] is None else lines[each.name][1])]
    if not rows:
        raise ValueError(f"line {number + 1} of SAP's {what} (DocEntry {entry}) is not on {name}")
    return doctype, name, rows


def _first_time(line, client):
    """A landed cost can be made from an earlier one: more charges for the
    same goods. The earlier one has what they came in with."""
    for _again in range(10):
        if line.get("BaseDocumentType") != "asLandedCosts":
            break
        before = client.get(f"{ENTITY}({cint(line.get('BaseEntry'))})")
        line = next((each for each in before.get("LandedCost_ItemLines") or []
                     if cint(each.get("LineNumber")) == cint(line.get("BaseLine"))), {})
    return line


# ------------------------------------------------------------- going out
def build_landed_cost(doc):
    """A Landed Cost Voucher. SAP shares each charge out by itself."""
    shared_by = SHARED_BY.get(doc.distribute_charges_based_on)
    if not shared_by:
        raise SAPError(
            f"The charges on {doc.name} were shared out by hand. SAP does that by itself and takes no amounts "
            "from outside: distribute them by quantity or by amount, or enter this one in SAP as well.")
    goods, suppliers, papers = [], set(), Papers()
    for row in doc.get("items"):
        base = next((word for word, doctype in RECEIVED_BY.items() if doctype == row.receipt_document_type), None)
        entry = base and is_in_sap(row.receipt_document_type, row.receipt_document)
        if not entry:
            raise SAPError(f"The goods on {doc.name} came in with {row.receipt_document}, which SAP does not have. "
                           "It has nothing to put the charges on.")
        for number in papers.of_row(NUMBER_OF[row.receipt_document_type], row.receipt_document_type,
                                    row.receipt_document, entry, row.purchase_receipt_item):
            line = {"BaseDocumentType": base, "BaseEntry": entry, "BaseLine": number}
            if line not in goods:               # a row for each batch here, one line there
                goods.append(line)
        suppliers.add(frappe.db.get_value(row.receipt_document_type, row.receipt_document, "supplier"))

    codes = _codes(SAPClient())
    payload = {
        "PostingDate": _sap_date(doc.posting_date),
        "DueDate": _sap_date(doc.posting_date),
        "Remarks": origin_text(doc.name),
        "LandedCost_ItemLines": goods,
        "LandedCost_CostLines": [{
            "LandedCostCode": _code_for(charge, codes),
            "amount": flt(charge.get("base_amount") or charge.amount),
            "AllocationBy": shared_by,
        } for charge in doc.get("taxes") if flt(charge.amount)],
    }
    if len(suppliers) == 1:
        payload["VendorCode"] = card_code("Supplier", suppliers.pop())
    return payload


def _code_for(charge, codes):
    """SAP's code for a charge: the one booked to the same account. Where
    several are, the one with the same name."""
    account = _account_code(charge.expense_account)
    fitting = {code: row for code, row in codes.items()
               if (row.get("LandedCostsAllocationAccount") or "").strip() == account}
    if not fitting:
        raise SAPError(
            f"None of SAP's landed cost codes is booked to account {account} ({charge.expense_account}), so "
            f"'{charge.description}' has no code there. Give one of them that account: Setup > Purchasing > "
            "Landed Costs in SAP.")
    said = " ".join((charge.description or "").split()).lower()
    return next((code for code, row in fitting.items() if said in (
        (code or "").strip().lower(), (row.get("Name") or "").strip().lower())), sorted(fitting)[0])


register(Flow(
    doctype="Landed Cost Voucher",
    label="Landed Costs",
    endpoint=lambda doc: ENTITY,
    build=build_landed_cost,
    automatic=lambda doc: to_sap("landed_costs"),
    blocked=lambda doc: not_sent("landed_costs"),
    find=lambda doc: f"Remarks eq {odata_text(origin_text(doc.name))}",
    find_fields=f"DocEntry,{NUMBER},ClosedDocument",    # it has no Cancelled
    number=NUMBER,
    cancel_action="CancelLandedCost",
))


# ------------------------------------------------------------- registered
def taken_back(client, recent):
    """{DocEntry: number} of the landed costs that were cancelled: two journals
    for one of them."""
    rows = client.get_all("JournalEntries", params={
        "$select": "JdtNum,Original,BaseReference",
        "$filter": "OriginalJournal eq 'ttLandedCosts'",
        "$orderby": "JdtNum desc",
        "$top": recent,
    })
    journals = Counter(cint(row.get("Original")) for row in rows)
    return {cint(row.get("Original")): row.get("BaseReference") for row in rows
            if journals[cint(row.get("Original"))] > 1}


register_stream(Stream(source=Source(ENTITY, number=NUMBER), on=lambda: from_sap("landed_costs"),
                       handle=import_landed_cost, order=79))
register_followed(Followed(source=Source(ENTITY, number=NUMBER), doctype="Landed Cost Voucher",
                           cancelled=taken_back, order=33))
