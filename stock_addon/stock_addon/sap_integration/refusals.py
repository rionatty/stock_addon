# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Why SAP would not take a document, in words.

SAP refuses many a document with "No matching records found (ODBC -2028)" and
nothing else: something the document names does not exist there, and it does
not say what. So SAP is asked for each record the document names, and the one
it lacks is named.
"""

import time

from stock_addon.stock_addon.sap_integration.connection import SAPClient, SAPError, odata_key

NOT_FOUND = -2028
SECONDS = 20                         # to spend on looking, for one document

# A field that names a record of SAP's -> (where SAP keeps those, what one is)
RECORDS = {
    **dict.fromkeys(("CardCode", "ShortName", "VendorCode"), ("BusinessPartners", "business partner")),
    **dict.fromkeys(("DocCurrency", "FCCurrency", "DepositCurrency", "Currency"), ("Currencies", "currency")),
    **dict.fromkeys(("ItemCode", "ItemNo"), ("Items", "item")),
    **dict.fromkeys(("WarehouseCode", "FromWarehouseCode", "FromWarehouse", "ToWarehouse", "Warehouse"),
                    ("Warehouses", "warehouse")),
    **dict.fromkeys(("AccountCode", "CashAccount", "TransferAccount", "DepositAccount", "AllocationAccount"),
                    ("ChartOfAccounts", "G/L account")),
    **{f"{name}{number}": ("DistributionRules", "distribution rule")
       for name in ("CostingCode", "DistributionRule") for number in ("", 2, 3, 4, 5)},
    "SalesPersonCode": ("SalesPersons", "sales employee"),
    "UoMEntry": ("UnitOfMeasurements", "unit of measure"),
    "VatGroup": ("VatGroups", "tax code"),
    "LandedCostCode": ("LandedCostsCodes", "landed cost code"),
    "GroupCode": ("BusinessPartnerGroups", "business partner group"),
    "PriceListNum": ("PriceLists", "price list"),
    "PayTermsGrpCode": ("PaymentTermsTypes", "payment terms"),
}
# What a line is drawn from, or pays: the field that says which kind of
# document that is, the one with its DocEntry, and where SAP keeps each kind.
DOCUMENTS = (
    ("BaseType", "BaseEntry", {
        15: "DeliveryNotes", 18: "PurchaseInvoices", 20: "PurchaseDeliveryNotes", 21: "PurchaseReturns",
        22: "PurchaseOrders", 202: "ProductionOrders", "InventoryTransferRequest": "InventoryTransferRequests"}),
    ("BaseDocumentType", "BaseEntry", {
        "asGoodsReceiptPO": "PurchaseDeliveryNotes", "asPurchaseInvoice": "PurchaseInvoices"}),
    ("InvoiceType", "DocEntry", {"it_Invoice": "Invoices", "it_PurchaseInvoice": "PurchaseInvoices"}),
)
# These rows are large, and little of them is needed.
SELECT = {"BusinessPartners": "CardCode,Currency", "Items": "ItemCode"}


def explained(error):
    """An error for the log. In words first, which is as much as the screen
    shows (sending.why_not); below it what SAP answered, letter for letter."""
    said = getattr(error, "said", "")
    if not said:
        return str(error)
    stop = "" if said.endswith((".", "!", "?")) else "."
    return f"SAP says: {said}{stop} {what_is_missing(error)}".strip() + f"\n\n{error}"


def what_is_missing(error):
    """What SAP looked for and does not have, or "" where there is nothing to add."""
    if error.code != NOT_FOUND or not isinstance(error.payload, dict):
        return ""
    try:
        return _look(SAPClient(), error.payload)
    except Exception:
        return ""                    # SAP went away in between: its own words have to do


def _look(client, payload):
    named = list(dict.fromkeys(_named(payload)))
    until, there, missing = time.monotonic() + SECONDS, {}, []
    for entity, word, key in named:
        if time.monotonic() > until:
            break
        try:
            there[entity, key] = client.get(f"{entity}({odata_key(key)})",
                                            params={"$select": SELECT[entity]} if entity in SELECT else None)
        except SAPError as e:
            if not e.refused:
                raise
            # Any other refusal says nothing about the record itself.
            if e.code == NOT_FOUND:
                missing.append(f"no {word} {key}")
    if missing:
        return f"SAP has {' and '.join(missing)}."

    all_there = len(there) == len(named)
    found = ["SAP has every record this document names."] if all_there else []
    odd = _at_odds(payload, there.get(("BusinessPartners", payload.get("CardCode"))) or {})
    if all_there and not odd:
        odd = ["So look at what SAP adds by itself: the payment terms, sales employee and tax code of the "
               "business partner, the default warehouse and G/L accounts of the items, and the branches of "
               "the SAP user this is sent with."]
    return " ".join(found + odd)


def _at_odds(payload, partner):
    """What is there, and still may not go together."""
    odd = []
    currency, theirs = payload.get("DocCurrency"), (partner.get("Currency") or "").strip()
    if currency and theirs not in ("", "##", currency):           # '##' = any currency
        odd.append(f"SAP keeps {payload['CardCode']} in {theirs} only, and this is in {currency}: set the "
                   "currency of that business partner to All Currencies in SAP.")
    bare = sorted({line["ItemCode"] for line in payload.get("DocumentLines") or []
                   if line.get("ItemCode") and not line.get("WarehouseCode")})
    if bare:
        odd.append(f"No warehouse was sent for {', '.join(bare[:5])}, because the line here has none that is in "
                   "the Warehouse Mapping of SAP Integration Settings: SAP then takes its own default.")
    return odd


def _named(value):
    """(where, what, key) of each record a document names, the header's first."""
    rows = [row for row in (value if isinstance(value, list) else [value]) if isinstance(row, dict)]
    for row in rows:
        for field, key in row.items():
            if field == "CardCode" and "CardType" in row:
                continue             # the one that is being made
            if field in RECORDS and key not in (None, "", -1):
                yield (*RECORDS[field], key)
        for kind, entry, where in DOCUMENTS:
            entity = where.get(row.get(kind))
            if entity and row.get(entry):
                yield entity, f"document in {entity} with DocEntry", row[entry]
    for row in rows:
        for inner in row.values():
            if isinstance(inner, (dict, list)):
                yield from _named(inner)
