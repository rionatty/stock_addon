# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Stock that moves without a sale or a purchase behind it, both ways.

    in SAP                  here
    /InventoryGenEntries    Stock Entry, Material Receipt     GR-<DocEntry>
    /InventoryGenExits      Stock Entry, Material Issue       GI-<DocEntry>
    /StockTransfers         Stock Entry, Material Transfer    <DocEntry>
    /InventoryPostings      Stock Entry, one of the first two IC-<DocumentEntry>

A DocEntry is unique among documents of one kind only: 7 can be a receipt, an
issue and a transfer. The letters keep them apart. Transfers come in through
stock_pull.py, which also looks after the vans.

A count travels as what it came to, in both directions: a receipt of what was
over and an issue of what was missing. SAP books a count like that itself, and
its own cannot be cancelled once they are posted, while those two can.
Repacking goes out the same way.

Only warehouses in the Warehouse Mapping take part. Stock in any other is kept
in one of the two systems only.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    is_cancelled,
    log_sap,
    note_pushed,
    odata_text,
    origin_reference,
    origin_text,
    pushed_from_here,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap, not_sent, to_sap
from stock_addon.stock_addon.sap_integration.lookups import (
    account_for,
    company,
    cost_centre_for,
    dimension_for,
    item_for,
    refuse_unwanted,
    warehouse_for,
)
from stock_addon.stock_addon.sap_integration.pulling import (
    Followed,
    Skip,
    Source,
    Stream,
    enter,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.sending import (
    CANCEL_FAILED,
    CHECK,
    FAILED,
    PENDING,
    SYNCED,
    Flow,
    register,
)
from stock_addon.stock_addon.sap_integration.stock_pull import (
    ISSUE,
    RECEIPT,
    TAKEN_BACK,
    TRANSFER,
    _ensure_batch,
    _transfer_entity,
)
from stock_addon.stock_addon.sap_integration.transactions import (
    _account_code,
    _assert_items_in_sap,
    _batch_numbers_for_row,
    _costing_codes,
    _in_sap_units,
    _sap_date,
    _sap_items,
    _sap_warehouse,
    _wh_map,
)

RECEIPTS, ISSUES, COUNTS = "InventoryGenEntries", "InventoryGenExits", "InventoryPostings"
PREFIX = {RECEIPTS: "GR-", ISSUES: "GI-", COUNTS: "IC-"}
CALLED = {RECEIPTS: "goods receipt", ISSUES: "goods issue", COUNTS: "stock count"}
PRODUCTION_ORDER = 202                  # a line's BaseType
MOVE_GOODS = {RECEIPTS, ISSUES, COUNTS, "DeliveryNotes", "Returns", "Invoices", "CreditNotes",
              "PurchaseDeliveryNotes", "PurchaseReturns", "PurchaseInvoices", "PurchaseCreditNotes"}
# What goods in and out are sent for.
SENT_FROM = ("Stock Entry", "Stock Reconciliation")


# ------------------------------------------------------ goods in and out: in
def import_goods(entity, row):
    """One SAP goods receipt or goods issue as a submitted Stock Entry."""
    lines = [line for line in row.get("DocumentLines") or [] if flt(line.get("Quantity"))]
    if any(cint(line.get("BaseType")) == PRODUCTION_ORDER for line in lines):
        from stock_addon.stock_addon.sap_integration.production import import_movement
        return import_movement(entity, row, lines)
    if not from_sap("goods_movements"):
        raise Skip(_("not for a production order"))
    refuse_goods(entity, row)

    kept = [line for line in lines if warehouse_for(line.get("WarehouseCode"))]
    if not kept:
        raise Skip(_("not in a warehouse kept here"))
    receiving = entity == RECEIPTS
    entry = new_entry(entity, row, RECEIPT if receiving else ISSUE)
    for line in kept:
        add_goods(entry, line, receiving, cost=flt(line.get("LineTotal")))
    return save_entry(entry)


def refuse_goods(entity, row):
    """The reasons not to bring one in, or not again."""
    refuse_unwanted(row)
    docentry = cint(row.get("DocEntry"))
    if frappe.db.exists("Stock Entry", {"custom_sap_docentry": f"{PREFIX[entity]}{docentry}"}):
        raise Skip(_("already here"))
    origin = origin_reference(row.get("Comments"))
    if origin and any(frappe.db.exists(doctype, origin) for doctype in SENT_FROM):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here(entity, docentry, origin):
        raise Skip(_("sent from here a moment ago"))


def new_entry(entity, row, purpose):
    entry = frappe.new_doc("Stock Entry")
    entry.stock_entry_type = entry.purpose = purpose
    entry.company = company()
    entry.posting_date = str(row.get("DocDate") or nowdate())[:10]
    entry.set_posting_time = 1
    entry.custom_sap_docentry = f"{PREFIX[entity]}{cint(row.get('DocEntry'))}"
    entry.custom_sap_docnum = str(row.get("DocNum") or "")
    entry.custom_sap_sync_status = SYNCED
    entry.custom_from_sap = 1
    said = " ".join((row.get("Comments") or "").split())
    entry.remarks = _("From SAP {0} #{1}").format(CALLED[entity], row.get("DocNum") or row.get("DocEntry"))
    if said:
        entry.remarks += f" — {said}"
    return entry


def add_goods(entry, line, receiving, cost=0, item=None, **more):
    """The rows of one SAP line: one, or one for each batch.

    Everything here is counted in the stock unit; so are SAP's batches."""
    item = item or item_for(line.get("ItemCode"))
    known = frappe.get_cached_value("Item", item, ["stock_uom", "has_batch_no"], as_dict=True)
    quantity = flt(line.get("InventoryQuantity")) or flt(line.get("Quantity"))
    held = [batch for batch in line.get("BatchNumbers") or [] if flt(batch.get("Quantity"))]
    client = SAPClient() if held else None
    parts = [(_ensure_batch(item, batch, client), flt(batch["Quantity"])) for batch in held] \
        if held and cint(known.has_batch_no) else [(None, quantity)]

    for batch, part in parts:
        if not part:
            continue
        row = {
            "item_code": item,
            "qty": part,
            "transfer_qty": part,
            "uom": known.stock_uom,
            "stock_uom": known.stock_uom,
            "conversion_factor": 1,
            "t_warehouse" if receiving else "s_warehouse": warehouse_for(line.get("WarehouseCode")),
            "cost_center": cost_centre_for(line),
            "expense_account": _offset_account(line),
            **more,
        }
        if receiving and cost:
            # What SAP put it in the books for. ERPNext would take the cost it
            # last had for the item.
            row.update(basic_rate=cost / quantity, set_basic_rate_manually=1)
        else:
            row["allow_zero_valuation_rate"] = 1
        if batch:
            row.update(batch_no=batch, use_serial_batch_fields=1)
        entry.append("items", {key: value for key, value in row.items() if value is not None})


def _offset_account(line):
    """The account on the other side of the stock, where it can be one here."""
    account = account_for(line.get("AccountCode"))
    if account and frappe.get_cached_value("Account", account, "account_type") == "Stock":
        return None                             # ERPNext takes no stock account there
    return account


def save_entry(entry):
    if not entry.get("items"):
        raise ValueError("no quantities on it")
    enter(entry)
    return "Stock Entry", entry.name


# --------------------------------------------------------------- counts: in
def import_count(row):
    """A count posted in SAP, as what it came to: a Material Issue of what was
    missing and a Material Receipt of what was over.

    Not as a Stock Reconciliation. That fixes how much there is from then on,
    whatever else is dated before it. SAP adds a difference to what there is,
    also once a delivery of the day before is entered the day after.
    """
    count = {**row, "DocEntry": row.get("DocumentEntry"), "DocNum": row.get("DocumentNumber"),
             "DocDate": row.get("PostingDate") or row.get("CountDate")}
    refuse_goods(COUNTS, count)
    lines = [line for line in row.get("InventoryPostingLines") or []
             if flt(line.get("Variance"), 6) and warehouse_for(line.get("WarehouseCode"))]
    if not lines:
        raise Skip(_("it changed nothing kept here"))

    names = []
    for purpose in (ISSUE, RECEIPT):
        over = purpose == RECEIPT
        part = [_difference(line) for line in lines if (flt(line.get("Variance")) > 0) == over]
        if not part:
            continue
        entry = new_entry(COUNTS, count, purpose)
        if names:
            entry.custom_sap_docentry += "/2"
        for line in part:
            add_goods(entry, line, over, cost=flt(line.get("Price")) * line["InventoryQuantity"])
        names.append(save_entry(entry)[1])
    return "Stock Entry", names[0]


def _difference(line):
    """The line of a count as one of goods that came in or went out."""
    variance = flt(line.get("Variance"), 6)
    item = item_for(line.get("ItemCode"))
    batches = [{**batch, "Quantity": abs(flt(batch.get("Quantity")))}
               for batch in line.get("InventoryPostingBatchNumbers") or []]
    if cint(frappe.get_cached_value("Item", item, "has_batch_no")):
        total = sum(batch["Quantity"] for batch in batches)
        if abs(total - abs(variance)) > 1e-6:
            raise ValueError(
                f"SAP's count changed {item} by {variance:g}, but its batches add up to {total:g}: it does not "
                "say how much of each. Enter this one here as a Material Receipt or a Material Issue")
    return {**line, "InventoryQuantity": abs(variance), "BatchNumbers": batches,
            "AccountCode": line.get(f"InventoryOffset{'Increase' if variance > 0 else 'Decrease'}Account")}


def batch_levels(warehouses):
    """{(item, warehouse, batch): quantity}. A batch is named by the bundle of
    a stock movement, or on the movement itself where it was made by an older
    version of ERPNext."""
    if not warehouses:
        return {}
    which = "sle.is_cancelled = 0 AND sle.warehouse IN %(warehouses)s"
    levels = {}
    for query in (
            f"""SELECT sle.item_code, sle.warehouse, held.batch_no, SUM(held.qty)
                FROM `tabStock Ledger Entry` sle
                JOIN `tabSerial and Batch Entry` held ON held.parent = sle.serial_and_batch_bundle
                WHERE {which} AND IFNULL(held.batch_no, '') != ''
                GROUP BY sle.item_code, sle.warehouse, held.batch_no""",
            f"""SELECT sle.item_code, sle.warehouse, sle.batch_no, SUM(sle.actual_qty)
                FROM `tabStock Ledger Entry` sle
                WHERE {which} AND IFNULL(sle.batch_no, '') != '' AND IFNULL(sle.serial_and_batch_bundle, '') = ''
                GROUP BY sle.item_code, sle.warehouse, sle.batch_no"""):
        for item_code, warehouse, batch, quantity in frappe.db.sql(
                query, {"warehouses": tuple(warehouses)}):
            key = (item_code, warehouse, batch)
            levels[key] = flt(levels.get(key, 0) + flt(quantity), 6)
    return {key: quantity for key, quantity in levels.items() if quantity}


# ------------------------------------------------------------------- out
def _in_step(warehouses):
    """Whether SAP has any of these warehouses."""
    mapped = _wh_map()
    return any(mapped.get(warehouse) for warehouse in warehouses)


def _header(doc, date):
    payload = {"DocDate": _sap_date(date), "TaxDate": _sap_date(date), "Comments": origin_text(doc.name)}
    said = " ".join((doc.get("remarks") or "").split())
    if said:
        payload["JournalMemo"] = said[:50]
    return payload


def goods_line(row, sap_item, warehouse, costing=None, cost=0):
    """One line of a goods receipt (which has a cost) or a goods issue. `cost`
    is that of one stock unit."""
    batches = _batch_numbers_for_row(row)
    quantity, per_unit, unit = _in_sap_units(row, sap_item, bool(batches))
    line = {
        "ItemCode": row.item_code,
        "Quantity": quantity,
        "WarehouseCode": _sap_warehouse(warehouse, required=True, context="stock"),
        **unit,
        **(costing or {}),
        **dimension_for(row.get("cost_center")),
    }
    if cost:
        line["UnitPrice"] = flt(cost) * (flt(row.get("conversion_factor")) or 1) / per_unit
    account = _account_code(row.get("expense_account"), required=False)
    if account:
        line["AccountCode"] = account
    if batches:
        line["BatchNumbers"] = _with_dates(batches, row) if cost is not None else batches
    return line


def _with_dates(batches, row):
    """A batch that is new to SAP is told when it was made, and expires."""
    for batch in batches:
        dates = next(filter(None, (frappe.db.get_value(
            "Batch", {"item": row.item_code, field: batch["BatchNumber"]},
            ["expiry_date", "manufacturing_date"], as_dict=True)
            for field in ("custom_sap_batch_number", "batch_id"))), {})
        for ours, theirs in (("expiry_date", "ExpiryDate"), ("manufacturing_date", "ManufacturingDate")):
            if dates.get(ours):
                batch[theirs] = _sap_date(dates[ours])
    return batches


def build_goods(doc):
    """A Material Receipt or a Material Issue."""
    sap_items, costing = _assert_items_in_sap(doc), _costing_codes(doc)
    receiving = doc.purpose == RECEIPT
    lines = []
    for row in doc.get("items"):
        warehouse = row.t_warehouse if receiving else row.s_warehouse
        lines.append(goods_line(row, sap_items[row.item_code], warehouse, costing,
                                flt(row.valuation_rate or row.basic_rate) if receiving else None))
    return {**_header(doc, doc.posting_date), "DocumentLines": lines}


def _by_comments(doc):
    return f"Comments eq {odata_text(origin_text(doc.name))}"


for _purpose, _entity in ((RECEIPT, RECEIPTS), (ISSUE, ISSUES)):
    register(Flow(
        doctype="Stock Entry",
        label=_purpose,
        endpoint=lambda doc, entity=_entity: entity,
        build=build_goods,
        applies=lambda doc, purpose=_purpose: doc.purpose == purpose and _in_step(
            row.t_warehouse if purpose == RECEIPT else row.s_warehouse for row in doc.get("items")),
        automatic=lambda doc: to_sap("goods_movements"),
        blocked=lambda doc: not_sent("goods_movements"),
        filters={"docstatus": 1, "purpose": _purpose},
        find=_by_comments,
        find_fields="DocEntry,DocNum,Cancelled,CancelStatus",
        prefix=PREFIX[_entity],
    ))


# ------------------------------------------------------ several at once: out
# Behind our number in the Comments, where one document here is two of a kind there.
BESIDES = "(besides)"


def put_movements(doc, afresh, movements):
    """A document here that is a goods issue and a goods receipt in SAP:
    [(entity, lines)], or (entity, lines, BESIDES) for a second of a kind.
    Returns (key, number) of them all together.

    SAP is asked for each of them first, so this can be repeated when it broke
    off after the first."""
    keys, numbers = [], []
    for entity, lines, *besides in movements:
        if not lines:
            continue
        remark = " ".join([origin_text(doc.name), *besides])
        row = _movement_there(entity, doc, remark, afresh)
        if not row:
            row = SAPClient().post(entity, {
                **_header(doc, doc.posting_date), "Comments": remark, "DocumentLines": lines})
            note_pushed(entity, row.get("DocEntry"), doc.name)
        keys.append(f"{PREFIX[entity]}{cint(row.get('DocEntry'))}")
        numbers.append(str(row.get("DocNum") or ""))
    if not keys:
        raise SAPError(f"There is nothing on {doc.name} that SAP keeps.")
    return " ".join(keys), ", ".join(numbers)


def _movements_there(entity, *remarks):
    return SAPClient().get(entity, params={
        "$select": "DocEntry,DocNum,Cancelled,CancelStatus",
        "$filter": " or ".join(f"Comments eq {odata_text(remark)}" for remark in remarks),
        "$orderby": "DocEntry desc", "$top": 10}).get("value") or []


def _movement_there(entity, doc, remark, afresh):
    rows = _movements_there(entity, remark)
    found = next((row for row in rows if not is_cancelled(row)), None)
    if not found and not afresh:
        # Somebody cancelled it there. Only by hand is another one made.
        found = next((row for row in rows if row.get("CancelStatus") != "csCancellation"), None)
        doc.flags.cancelled_there = bool(found) or doc.flags.cancelled_there
    return found


def undo_movements(doc):
    remark = origin_text(doc.name)
    for entity in (RECEIPTS, ISSUES):
        for row in _movements_there(entity, remark, f"{remark} {BESIDES}"):
            if not is_cancelled(row):
                SAPClient().cancel(entity, row["DocEntry"])


# --------------------------------------------------- counts and repacking: out
def count_differences(doc):
    """[(row, batch, +/- quantity)] of a Stock Reconciliation."""
    for row in doc.get("items"):
        now, before = _bundle(row.get("serial_and_batch_bundle")), _bundle(row.get("current_serial_and_batch_bundle"))
        if now or before:
            parts = [(batch, now.get(batch, 0) - before.get(batch, 0)) for batch in dict.fromkeys([*before, *now])]
        else:
            parts = [(row.get("batch_no"), flt(row.qty) - flt(row.get("current_qty")))]
        for batch, difference in parts:
            if flt(difference, 6):
                yield row, batch, flt(difference, 6)


def _bundle(name):
    held = {}
    for entry in frappe.get_all("Serial and Batch Entry", filters={"parent": name},
                                fields=["batch_no", "qty"]) if name else ():
        held[entry.batch_no] = held.get(entry.batch_no, 0) + abs(flt(entry.qty))
    return held


def _put_count(doc, afresh=False):
    mapped, movements = _wh_map(), {RECEIPTS: [], ISSUES: []}
    changes = [change for change in count_differences(doc) if mapped.get(change[0].warehouse)]
    sap_items = _sap_items([row.item_code for row, _batch, _difference in changes])
    costing = dimension_for(doc.get("cost_center"))
    for row, batch, difference in changes:
        if row.item_code not in sap_items:
            raise SAPError(f"SAP has no item {row.item_code}.")
        found = difference > 0
        line = frappe._dict(item_code=row.item_code, qty=abs(difference), conversion_factor=1, batch_no=batch,
                            expense_account=doc.get("expense_account"))
        movements[RECEIPTS if found else ISSUES].append(goods_line(
            line, sap_items[row.item_code], row.warehouse, costing, flt(row.valuation_rate) if found else None))
    return put_movements(doc, afresh, [(ISSUES, movements[ISSUES]), (RECEIPTS, movements[RECEIPTS])])


register(Flow(
    doctype="Stock Reconciliation",
    label="Stock Count",
    endpoint=lambda doc: ISSUES,
    build=None,
    # What is opening stock here is opening stock there, or was, long ago.
    applies=lambda doc: doc.get("purpose") != "Opening Stock" and _in_step(
        row.warehouse for row, _batch, _difference in count_differences(doc)),
    automatic=lambda doc: to_sap("stock_counts"),
    blocked=lambda doc: not_sent("stock_counts"),
    put=_put_count,
    undo=undo_movements,
))


def _put_repack(doc, afresh=False):
    sap_items, costing = _assert_items_in_sap(doc), _costing_codes(doc)
    out, into = [], []
    for row in doc.get("items"):
        receiving = bool(row.t_warehouse)
        (into if receiving else out).append(goods_line(
            row, sap_items[row.item_code], row.t_warehouse or row.s_warehouse, costing,
            flt(row.valuation_rate or row.basic_rate) if receiving else None))
    return put_movements(doc, afresh, [(ISSUES, out), (RECEIPTS, into)])


register(Flow(
    doctype="Stock Entry",
    label="Repack",
    endpoint=lambda doc: ISSUES,
    build=None,
    applies=lambda doc: doc.purpose == "Repack" and _in_step(
        row.t_warehouse or row.s_warehouse for row in doc.get("items")),
    automatic=lambda doc: to_sap("goods_movements"),
    blocked=lambda doc: not_sent("goods_movements"),
    filters={"docstatus": 1, "purpose": "Repack"},
    put=_put_repack,
    undo=undo_movements,
))


# ----------------------------------------------------------- transfers: out
def moves_in_sap(doc):
    """[(row, the warehouse of SAP's it leaves, the one it gets to)], None for
    one SAP does not have. Two warehouses here can be one there: what moves
    between those does not move in SAP."""
    mapped = _wh_map()
    moves = [(row, mapped.get(row.s_warehouse), mapped.get(row.t_warehouse)) for row in doc.get("items")]
    return [move for move in moves if move[1] != move[2]]


def build_transfer(doc):
    """A Material Transfer. Where it was made from a request that is in SAP,
    SAP's request is what the transfer is drawn from there too."""
    _assert_items_in_sap(doc)
    asked = _requests_behind(doc)
    lines = []
    for row, _source, _target in moves_in_sap(doc):
        line = {
            "ItemCode": row.item_code,
            "Quantity": flt(row.transfer_qty) or flt(row.qty) * (flt(row.conversion_factor) or 1),
            "FromWarehouseCode": _sap_warehouse(row.s_warehouse, required=True, context="source"),
            "WarehouseCode": _sap_warehouse(row.t_warehouse, required=True, context="target"),
        }
        batches = _batch_numbers_for_row(row)
        if batches:
            line["BatchNumbers"] = batches
        number = asked.get(row.get("material_request")) and frappe.db.get_value(
            "Material Request Item", row.get("material_request_item"), "idx")
        if number:
            line.update(BaseType="InventoryTransferRequest", BaseEntry=asked[row.material_request],
                        BaseLine=number - 1)
        lines.append(line)
    payload = {**_header(doc, doc.posting_date), "StockTransferLines": lines}
    # Left out, SAP fills in its own default store at both ends.
    for field, key in (("FromWarehouse", "FromWarehouseCode"), ("ToWarehouse", "WarehouseCode")):
        payload[field] = lines[0][key]
    return payload


def _requests_behind(doc):
    """{Material Request: SAP's DocEntry} where SAP still has it open.

    One that SAP has closed was carried out over there: its store has moved
    these goods, and sending this would move them again."""
    found = {}
    for name in dict.fromkeys(row.get("material_request") for row in doc.get("items")):
        entry = name and frappe.db.get_value("Material Request", name, "custom_sap_docentry")
        if not entry:
            continue
        request = SAPClient().get_one("InventoryTransferRequests", cint(entry), "DocEntry,DocumentStatus")
        if request and request.get("DocumentStatus") != "bost_Close":
            found[name] = cint(entry)
            continue
        moved = _moved_in_sap(name)
        if moved:
            raise SAPError(
                f"SAP has carried out {name} itself, with its transfer {moved}. {doc.name} would move the "
                "same goods a second time there.")
    return found


def _moved_in_sap(request):
    """SAP's number for a transfer it made for this request, or None."""
    field = (get_settings().get("integration_number_udf") or "").strip()
    client = SAPClient()
    entity = field and _transfer_entity(client)
    if not entity or not client.has_property(entity, field):
        return None
    rows = client.get(entity, params={
        "$select": "DocEntry,DocNum", "$filter": f"{field} eq {odata_text(request)}", "$top": 1}).get("value") or []
    return rows[0].get("DocNum") if rows else None


def undo_transfer(doc):
    """Move the goods back, with a transfer of our own.

    That is what SAP's Cancel does as well, but its transfer would carry
    nothing to tell it from one somebody else made. This one is recognised
    when it is met in the pull, and found when this has to be repeated."""
    client = SAPClient()
    entity, remark = _transfer_entity(client) or "StockTransfers", origin_text(doc.name)

    def there(text):
        return client.get(entity, params={"$select": "DocEntry", "$top": 1,
                                          "$filter": f"Comments eq {odata_text(text)}"}).get("value")
    if not there(remark) or there(f"{remark} {TAKEN_BACK}"):
        return
    payload = build_transfer(doc)
    payload["Comments"] = f"{remark} {TAKEN_BACK}"
    payload["FromWarehouse"], payload["ToWarehouse"] = payload["ToWarehouse"], payload["FromWarehouse"]
    for line in payload["StockTransferLines"]:
        line["FromWarehouseCode"], line["WarehouseCode"] = line["WarehouseCode"], line["FromWarehouseCode"]
        for field in ("BaseType", "BaseEntry", "BaseLine"):
            line.pop(field, None)
    client.post(entity, payload)


register(Flow(
    doctype="Stock Entry",
    label="Stock Transfer",
    endpoint=lambda doc: _transfer_entity(SAPClient()) or "StockTransfers",
    build=build_transfer,
    applies=lambda doc: doc.purpose == TRANSFER and bool(moves_in_sap(doc)),
    automatic=lambda doc: to_sap("stock_transfers"),
    blocked=lambda doc: not_sent("stock_transfers"),
    filters={"docstatus": 1, "purpose": TRANSFER},
    find=_by_comments,
    find_fields="DocEntry,DocNum",              # it has no Cancelled
    undo=undo_transfer,
))


# --------------------------------------------------------- balances from SAP
def keeps_all_stores(settings=None):
    """Whether the stock of every mapped warehouse is kept in step, or that
    of the vans only."""
    settings = settings or get_settings()
    return (settings.get("receipt_mode") == TRANSFER or integration_enabled("pull_sap_deliveries")
            or any(from_sap(field) for field in ("stock_transfers", "goods_movements", "stock_counts",
                                                 "goods_receipts", "production_entries")))


def stocked_items(client):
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


def stocked_batches(client):
    """{(ItemCode, warehouse, batch number): row}, or None where SAP cannot be
    asked: no entity has it, and queries are not available everywhere."""
    try:
        rows = client.query("batches_in_stock", (
            "select T0.[ItemCode], T0.[WhsCode], T1.[DistNumber], T0.[Quantity], T1.[ExpDate], T1.[MnfDate] "
            "from [OBTQ] T0 inner join [OBTN] T1 on T0.[MdAbsEntry] = T1.[AbsEntry] where T0.[Quantity] <> 0"))
    except SAPError as e:
        if not e.refused:
            raise
        return None
    return {(row.get("ItemCode"), row.get("WhsCode"), row.get("DistNumber")): row for row in rows}


@frappe.whitelist()
def take_balances():
    """The button. Reading it all takes a while."""
    frappe.only_for(("System Manager", "Administrator"))
    if not integration_enabled():
        frappe.throw(_("SAP integration is off — enable it in SAP Integration Settings first."))
    frappe.enqueue("stock_addon.stock_addon.sap_integration.stock_moves.draft_balances",
                   queue="long", timeout=3600, tell=frappe.session.user)
    return _("SAP's stock is being read. A message says when the draft Stock Reconciliations are ready to be "
             "looked through.")


ROWS_EACH = 500


def draft_balances(tell=None):
    """A draft Stock Reconciliation for each mapped warehouse, with whatever
    SAP has another quantity of. Nothing is posted: a person looks first, and
    submits it."""
    client, shared, here = SAPClient(), [], {}
    coming, going = _under_way(client)
    for warehouse, code in _wh_map().items():
        here.setdefault(code, []).append(warehouse)
    stores = {}
    for code, names in here.items():
        if len(names) > 1:
            shared.append(code)                 # which of them has how much, SAP does not know
        else:
            stores[code] = names[0]

    missing, unasked, rows = set(), set(), {code: [] for code in stores}
    batches = stocked_batches(client)
    ours, our_batches = _levels(stores.values()), batch_levels(list(stores.values()))
    for item in stocked_items(client):
        for stock in item.get("ItemWarehouseInfoCollection") or []:
            code = stock.get("WarehouseCode")
            if code not in stores or not flt(stock.get("InStock")):
                continue
            name = _known_item(item.get("ItemCode"))
            if not name:
                missing.add(item.get("ItemCode"))
                continue
            level = ours.pop((name, stores[code]), 0)
            if cint(frappe.get_cached_value("Item", name, "has_batch_no")):
                if batches is None:
                    unasked.add(name)
                continue                        # by batch, below
            if abs(level - flt(stock["InStock"])) > 1e-3:
                rows[code].append({"item_code": name, "qty": flt(stock["InStock"], 6),
                                   "rate": flt(stock.get("StandardAveragePrice"))})
    for (item, code, number), batch in (batches or {}).items():
        name = code in stores and _known_item(item)
        if not name:
            continue
        held = _ensure_batch(name, {"BatchNumber": number, "ExpiryDate": batch.get("ExpDate"),
                                    "ManufacturingDate": batch.get("MnfDate")}, client)
        level = our_batches.pop((name, stores[code], held), 0)
        if abs(level - flt(batch.get("Quantity"))) > 1e-3:
            rows[code].append({"item_code": name, "qty": flt(batch["Quantity"], 6), "batch_no": held})
    codes = {warehouse: code for code, warehouse in stores.items()}
    for (item, warehouse), level in ours.items():
        if level and not cint(frappe.get_cached_value("Item", item, "has_batch_no")):
            rows[codes[warehouse]].append({"item_code": item, "qty": 0})
    for (item, warehouse, batch), level in our_batches.items() if batches is not None else ():
        rows[codes[warehouse]].append({"item_code": item, "qty": 0, "batch_no": batch})

    made = [_draft(stores[code], part[start:start + ROWS_EACH])
            for code, part in rows.items() for start in range(0, len(part), ROWS_EACH)]
    message = (_("Draft Stock Reconciliations with SAP's balances: {0}. Look them through and submit them.").format(
        ", ".join(made)) if made else _("The stock here is the same as in SAP."))
    for why, names in (
            (_("Wait with that until these are in SAP, and take the balances again: SAP does not count them yet. {0}"),
             going),
            (_("Wait with that until these have come in from SAP, and take the balances again: they are in its "
               "balances already. {0}"), coming),
            (_("Not in ERPNext, so left out: {0}"), sorted(missing)),
            (_("SAP would not say how much there is of each batch, so left out: {0}"), sorted(unasked)),
            (_("SAP warehouses that are several warehouses here, so left out: {0}"), sorted(shared))):
        if names:
            message += "\n" + why.format(", ".join(map(str, names[:40])) + (" …" if len(names) > 40 else ""))
    log_sap("Pull", "Success", "Stock Balances", message=message)
    frappe.db.commit()
    if tell:
        frappe.publish_realtime("msgprint", message.replace("\n", "<br>"), user=tell)
    return message


def _under_way(client):
    """([in SAP and not here], [here and not in SAP]) of what moves goods, once
    everything that can come in has. A balance taken over their heads is wrong
    when they arrive."""
    from stock_addon.stock_addon.sap_integration.document_pull import poll_documents
    from stock_addon.stock_addon.sap_integration.pulling import failures, streams
    from stock_addon.stock_addon.sap_integration.stock_pull import pull_van_transfers, wanted

    entities = [stream.source.entity for stream in streams() if stream.on() and stream.source.entity in MOVE_GOODS]
    if wanted():
        pull_van_transfers(triggered_by="scheduler")
        entities.append(_transfer_entity(client) or "StockTransfers")
    poll_documents()
    coming = [f"{entity} {docentry}" for entity in entities for docentry in failures(entity)]
    going = []
    for doctype in ("Sales Invoice", "Delivery Note", "Purchase Receipt", "Purchase Invoice", *SENT_FROM):
        for docstatus, statuses in ((1, (PENDING, FAILED, CHECK)), (2, (PENDING, CANCEL_FAILED))):
            going += frappe.get_all(doctype, filters={
                "docstatus": docstatus, "custom_sap_sync_status": ("in", statuses)}, pluck="name", limit=50)
    return coming, going


def _known_item(code):
    from stock_addon.stock_addon.sap_integration.masters import resolve_item
    item = resolve_item(code)
    return item if item and cint(frappe.get_cached_value("Item", item, "is_stock_item")) else None


def _levels(warehouses):
    return {(row.item_code, row.warehouse): flt(row.actual_qty) for row in frappe.get_all(
        "Bin", filters={"warehouse": ("in", list(warehouses) or ["-"]), "actual_qty": ("!=", 0)},
        fields=["item_code", "warehouse", "actual_qty"])}


def _draft(warehouse, rows):
    doc = frappe.new_doc("Stock Reconciliation")
    doc.company = company()
    opening = not frappe.db.exists("Stock Ledger Entry", {"company": doc.company})
    doc.purpose = "Opening Stock" if opening else "Stock Reconciliation"
    if opening:
        # ERPNext books the first stock there is against a balance sheet account.
        doc.expense_account = frappe.db.get_value(
            "Account", {"account_type": "Temporary", "company": doc.company, "is_group": 0}, "name")
    # The stock is in SAP already: this must not go there.
    doc.custom_from_sap, doc.custom_sap_sync_status = 1, SYNCED
    for row in rows:
        rate = row.pop("rate", 0)
        doc.append("items", {
            **row, "warehouse": warehouse,
            **({"use_serial_batch_fields": 1} if row.get("batch_no") else {}),
            **({"valuation_rate": rate} if rate else {}),
            "allow_zero_valuation_rate": 0 if rate else 1})
    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    return doc.name


# ------------------------------------------------------------- registered
for _order, _entity in ((30, RECEIPTS), (35, ISSUES)):
    register_stream(Stream(
        source=Source(_entity), order=_order,
        on=lambda: from_sap("goods_movements") or from_sap("production_entries"),
        handle=lambda row, entity=_entity: import_goods(entity, row)))
register_stream(Stream(source=Source(COUNTS, "DocumentEntry", "DocumentNumber"), order=95,
                       on=lambda: from_sap("stock_counts"), handle=import_count))

# What went out comes back first, so that there is something to take away.
for _order, _entity in ((38, ISSUES), (39, RECEIPTS)):
    for _doctype in SENT_FROM:
        register_followed(Followed(source=Source(_entity), doctype=_doctype, order=_order, prefix=PREFIX[_entity],
                                   several=True, together="G%-% %"))
