# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP B1 → ERPNext stock transfers.

Watches SAP Inventory Transfers (the warehouse team executing the van
request in SAP). Any transfer that moves stock into or out of a warehouse
mapped as a VAN is mirrored into ERPNext as a submitted Stock Entry, so the
Sales Pro app shows what is really on the van.

With "Transfers Between Stores" coming from SAP, every mapped warehouse is
kept in step and not only the vans: a transfer between two of them is a
Material Transfer here, and one that has a single end here a receipt or an
issue. Receipt Mode has no say then.

What the Stock Entry is depends on the direction, and on Receipt Mode in
SAP Integration Settings:

                     Material Receipt (default)   Material Transfer
    onto a van       Material Receipt             Material Transfer
    off a van        Material Issue               Material Transfer
    van to van       Material Transfer            Material Transfer

  - "Material Receipt": only van stock is kept in ERPNext. Stock appears on
    the van and leaves it again, whatever the levels elsewhere.
  - "Material Transfer": the main warehouse is kept in step too, but that
    stock has to exist in ERPNext.

Finding new transfers, retrying the ones that fail and importing each one
whole is shared with the other streams (pulling.py). A pulled transfer
stamps its SAP DocEntry on the Stock Entry (custom_sap_docentry, unique), so
it is mirrored exactly once however it was found.

The integration number is what ties a transfer to the request it came from.
SAP copies it from the request when the same user field exists on both;
'Check SAP User Fields' on the settings screen says whether it does.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    get_settings,
    integration_enabled,
    log_sap,
    odata_text,
    origin_reference,
    pushed_from_here,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap
from stock_addon.stock_addon.sap_integration.pulling import (
    NOTHING_YET,
    Skip,
    enter,
    get_mark,
    newest_docentry,
    poll,
    scan,
    set_mark,
)
from stock_addon.stock_addon.sap_integration.sending import SYNCED

MARK = "last_transfer_checked"       # how far the live sync has got
FLOOR = "last_transfer_docentry"     # what the button does not reach below
# Behind the remark of a transfer sent to SAP, on the one that takes it back.
TAKEN_BACK = "cancelled"


def wanted():
    """Whether transfers are brought in at all: the vans', or everybody's."""
    return integration_enabled("pull_van_transfers") or from_sap("stock_transfers")


# The posted stock transfer (OWTR) is "StockTransfers" on most B1
# installs and "InventoryTransfers" on some. Resolve it against the
# Service Layer's own metadata rather than guessing — and never pick the
# *Request* entity (OWTQ), which is what we PUSH to, not pull from.
# Only names that really are the posted stock transfer (OWTR). Nothing
# else belongs here: probing binds to the first that responds, so a
# near-miss like InventoryGenExits (a goods issue) would silently mirror
# the wrong documents into van warehouses.
PREFERRED_TRANSFER_ENTITIES = (
    "StockTransfers",
    "InventoryTransfers",
    "StockTransfer",
    "InventoryTransfer",
)


def _transfer_entity(client):
    # Probe the real resource paths first — that is the definitive test,
    # and it does not depend on $metadata being parseable.
    found = client.probe_entity(PREFERRED_TRANSFER_ENTITIES)
    if found:
        return found
    # Fallback: scan the metadata for anything transfer-shaped that is not
    # the Request entity (OWTQ — that is the push side) or a draft.
    try:
        available = client.entity_sets()
    except Exception:
        return None
    for name in sorted(available):
        lowered = name.lower()
        if "transfer" in lowered and "request" not in lowered and "draft" not in lowered:
            return name
    return None


# --------------------------------------------------------------- batches
def _ensure_batch(item_code, sap_batch, client):
    """The ERPNext Batch for a SAP one, created if needed, with its dates.

    The app sells the batch that expires first. A batch without an expiry
    date is one it cannot place in that order.

    A batch number belongs to one item in SAP, and to one batch of any item
    in ERPNext. Where two items share a number — the day they were made, say
    — the second gets its item code behind it here, and keeps SAP's number in
    custom_sap_batch_number for the way back.
    """
    number = sap_batch.get("BatchNumber")
    known = ["name", "expiry_date"]
    existing = (
        frappe.db.get_value("Batch", {"custom_sap_batch_number": number, "item": item_code}, known, as_dict=True)
        or frappe.db.get_value("Batch", {"batch_id": number, "item": item_code}, known, as_dict=True))
    if existing and existing.expiry_date:
        return existing.name

    expiry, made = _batch_dates(item_code, sap_batch, client)
    if existing:
        if expiry:
            frappe.db.set_value("Batch", existing.name, "expiry_date", expiry, update_modified=False)
        return existing.name

    taken = frappe.db.exists("Batch", number)
    batch = frappe.get_doc({
        "doctype": "Batch",
        "item": item_code,
        "batch_id": f"{number}-{item_code}" if taken else number,
        "custom_sap_batch_number": number if taken else None,
        "expiry_date": expiry,
    })
    if made:
        batch.manufacturing_date = made
    batch.insert(ignore_permissions=True)
    return batch.name


def _batch_dates(item_code, sap_batch, client):
    """(expiry, manufacturing) of a batch.

    A transfer usually names its batches without their dates: SAP keeps
    those on the batch itself, filled in when the goods were received.
    """
    expiry, made = _date(sap_batch.get("ExpiryDate")), _date(sap_batch.get("ManufacturingDate"))
    if not expiry:
        rows = client.get("BatchNumberDetails", params={
            "$select": "ItemCode,Batch,ExpirationDate,ManufacturingDate",
            "$filter": (f"ItemCode eq {odata_text(item_code)} and "
                        f"Batch eq {odata_text(sap_batch.get('BatchNumber'))}"),
            "$top": 1,
        }).get("value") or []
        if rows:
            expiry = _date(rows[0].get("ExpirationDate"))
            made = made or _date(rows[0].get("ManufacturingDate"))
    return expiry, made


def _date(value):
    return getdate(str(value)[:10]) if value else None


def fill_batch_dates():
    """Give the batches already here the expiry date SAP has for them.

    Daily. Returns how many were filled in."""
    if not integration_enabled():
        return 0
    waiting = frappe.get_all(
        "Batch", filters={"expiry_date": ("is", "not set"), "disabled": 0},
        fields=["name", "batch_id", "custom_sap_batch_number", "item"],
        order_by="creation desc", limit=2000)
    filled, client = 0, SAPClient()
    for start in range(0, len(waiting), 20):
        chunk = {(batch.item, batch.custom_sap_batch_number or batch.batch_id): batch.name
                 for batch in waiting[start:start + 20]}
        numbers = " or ".join(f"Batch eq {odata_text(number)}" for _item, number in chunk)
        for row in client.get_all("BatchNumberDetails", params={
                "$select": "ItemCode,Batch,ExpirationDate", "$filter": numbers}):
            name = chunk.get((row.get("ItemCode"), row.get("Batch")))
            expiry = _date(row.get("ExpirationDate"))
            if name and expiry:
                frappe.db.set_value("Batch", name, "expiry_date", expiry, update_modified=False)
                filled += 1
    if filled:
        log_sap("Pull", "Success", "BatchNumberDetails",
                message=f"{filled} batches given the expiry date SAP has for them")
        frappe.db.commit()
    return filled


# --------------------------------------------------------- one transfer
RECEIPT, ISSUE, TRANSFER = "Material Receipt", "Material Issue", "Material Transfer"


class _Transfers:
    """Turns SAP transfers into Stock Entries, with the settings read once."""

    def __init__(self, client, settings):
        self.client = client
        self.mode = settings.receipt_mode or RECEIPT
        self.default_source = settings.get("default_source_warehouse")
        self.reference_udf = (settings.get("integration_number_udf") or "").strip()
        mappings = settings.warehouse_mappings or []
        self.warehouses = {m.sap_warehouse_code: m.erpnext_warehouse for m in mappings}
        self.vans = {m.sap_warehouse_code for m in mappings if cint(m.is_van_warehouse)}
        self.all_stores = from_sap("stock_transfers")

    def import_one(self, transfer):
        """One SAP transfer, as far as it moves stock onto or off a van."""
        movements = {}
        for line in transfer.get("StockTransferLines") or []:
            movement = self._movement(line, transfer)
            if movement:
                movements.setdefault(movement, []).append(line)
        if not movements:
            raise Skip(_("not in a warehouse kept here") if self.all_stores else _("does not touch a van"))

        docentry = str(cint(transfer.get("DocEntry")))
        if frappe.db.exists("Stock Entry", {"custom_sap_docentry": docentry}):
            raise Skip(_("already here"))
        if self._sent_from_here(transfer, docentry):
            raise Skip(_("originated in ERPNext"))
        by_hand = self._moved_by_hand(transfer)
        if by_hand:
            raise Skip(_("already moved here by {0}").format(by_hand))

        names = [
            self._stock_entry(transfer, movement, movements[movement],
                              # unique per entry, and the first is the plain number
                              docentry if number == 0 else f"{docentry}-{number + 1}")
            for number, movement in enumerate(sorted(movements))
        ]
        return "Stock Entry", names[0]

    def _movement(self, line, transfer):
        source = line.get("FromWarehouseCode") or transfer.get("FromWarehouse")
        target = line.get("WarehouseCode") or transfer.get("ToWarehouse")
        if self.all_stores:
            if source == target:
                return None
            here = (source in self.warehouses, target in self.warehouses)
            return {(True, True): TRANSFER, (False, True): RECEIPT, (True, False): ISSUE}.get(here)
        onto, off = target in self.vans, source in self.vans
        if not (onto or off) or source == target:
            return None
        if self.mode == TRANSFER or (onto and off):
            return TRANSFER
        return RECEIPT if onto else ISSUE

    def _sent_from_here(self, transfer, docentry):
        """Whether this one was made here and sent there, or took such a one
        back.

        Bearing our number is not enough: SAP cancels a transfer by posting
        the opposite one, which can carry the same remark. The number SAP
        gave ours tells the two apart."""
        text = (transfer.get("Comments") or "").strip()
        name = origin_reference(text)
        if not name or not frappe.db.exists("Stock Entry", name):
            return pushed_from_here(_transfer_entity(self.client), docentry, name)
        held = frappe.db.get_value("Stock Entry", name, "custom_sap_docentry")
        return text.endswith(TAKEN_BACK) or not held or held == docentry

    def _origin(self, transfer):
        """The ERPNext request a transfer was made from, when SAP carried it."""
        return (transfer.get(self.reference_udf) or "").strip() if self.reference_udf else ""

    def _moved_by_hand(self, transfer):
        """A Stock Entry somebody made here against the same request. The
        goods have moved once; moving them again would double it."""
        origin = self._origin(transfer)
        if not origin:
            return None
        return frappe.db.get_value(
            "Stock Entry Detail", {"material_request": origin, "docstatus": 1}, "parent")

    def _warehouse(self, code, transfer, side):
        warehouse = self.warehouses.get(code) or self.default_source
        if not warehouse:
            raise ValueError(
                f"transfer {transfer.get('DocNum')}: no ERPNext {side} warehouse is mapped for "
                f"SAP warehouse '{code}', and no Default Source Warehouse is set in SAP "
                "Integration Settings")
        return warehouse

    def _stock_entry(self, transfer, movement, lines, docentry):
        entry = frappe.new_doc("Stock Entry")
        entry.stock_entry_type = movement
        entry.purpose = movement
        entry.posting_date = str(transfer.get("DocDate") or nowdate())[:10]
        entry.set_posting_time = 1
        entry.custom_sap_docentry = docentry
        entry.custom_sap_docnum = str(transfer.get("DocNum") or "")
        entry.custom_sap_sync_status = SYNCED
        entry.custom_from_sap = 1
        # Show where this came from, so the round trip is legible from here
        # rather than only inside SAP.
        origin = self._origin(transfer)
        entry.remarks = _("SAP transfer #{0}{1}").format(
            transfer.get("DocNum") or transfer.get("DocEntry"),
            _(" — from {0}").format(origin) if origin else "",
        )

        for line in lines:
            self._add_line(entry, movement, line, transfer)
        if not entry.get("items"):
            raise ValueError(f"transfer {transfer.get('DocNum')} has no quantities")

        enter(entry)
        return entry.name

    def _add_line(self, entry, movement, line, transfer):
        item_code = line.get("ItemCode")
        stock_uom = frappe.db.get_value("Item", item_code, "stock_uom")
        if not stock_uom:
            raise ValueError(f"item {item_code} on transfer {transfer.get('DocNum')} is not in "
                             "ERPNext — run 'Sync Items' first")

        source = target = None
        if movement != RECEIPT:
            source = self._warehouse(line.get("FromWarehouseCode") or transfer.get("FromWarehouse"),
                                     transfer, "source")
        if movement != ISSUE:
            target = self._warehouse(line.get("WarehouseCode") or transfer.get("ToWarehouse"),
                                     transfer, "target")

        # Everything here is counted in the stock unit; so are SAP's batches.
        quantity = flt(line.get("InventoryQuantity")) or flt(line.get("Quantity"))
        batches = line.get("BatchNumbers") or []
        # one row per batch, or a single row when the item has none
        for batch, qty in [(b, flt(b.get("Quantity"))) for b in batches] or [(None, quantity)]:
            if not qty:
                continue
            row = entry.append("items", {
                "item_code": item_code,
                "qty": qty,
                "transfer_qty": qty,
                "uom": stock_uom,
                "stock_uom": stock_uom,
                "conversion_factor": 1,
                "s_warehouse": source,
                "t_warehouse": target,
                "allow_zero_valuation_rate": 1,
            })
            if batch:
                row.batch_no = _ensure_batch(item_code, batch, self.client)
                if row.meta.get_field("use_serial_batch_fields"):
                    row.use_serial_batch_fields = 1


# ---------------------------------------------------------------- pulling
def pull_van_transfers(triggered_by="manual"):
    """Bring in the SAP transfers that touch a van, or a store that is kept
    here as well. Returns a sentence.

    By hand it looks back over SAP's recent transfers and tries again
    whatever failed; on the timer it asks only for what is new."""
    if not wanted():
        return _("Van transfer pull is disabled in SAP Integration Settings.")

    settings = get_settings()
    if not any(cint(m.is_van_warehouse) or from_sap("stock_transfers")
               for m in settings.warehouse_mappings or []):
        return _("No van warehouses mapped — tick 'Is Van Warehouse' on at least one mapping row.")

    # The timer, the button and the app must not work through the same
    # transfers at once.
    with single_flight("pull:transfers", seconds=300, fresh=True) as lock:
        if not lock.acquired:
            return _("A van stock pull is already running — try again in a minute.")
        client = SAPClient(settings)
        entity = _transfer_entity(client)
        if not entity:
            message = _("No stock-transfer entity found on this SAP install — "
                        "run 'Discover SAP Entities' to see what it exposes.")
            log_sap("Pull", "Failed", "InventoryTransfers", message=message)
            return message

        _continue_from_before()
        handle = _Transfers(client, settings).import_one
        created = poll(entity, MARK, handle, client)
        if not get_mark(FLOOR):
            set_mark(FLOOR, get_mark(MARK))
        if triggered_by == "manual":
            return scan(entity, handle, client, above=get_mark(FLOOR), created=created)
        return _("{0} new van transfers").format(created)


def _continue_from_before():
    """On a site that has been pulling already: carry on after the last
    transfer it brought in.

    What came before that is left as it is, by the button too. Returns off
    the vans were not mirrored then, and people have corrected the stock
    here in their own way since; replaying them would correct it twice.
    "Pull From DocEntry" goes back for them when somebody asks.
    """
    if get_mark(MARK):
        return
    last = frappe.db.sql(
        """
        SELECT MAX(CAST(custom_sap_docentry AS UNSIGNED)) FROM `tabStock Entry`
        WHERE IFNULL(custom_sap_docentry, '') != ''
        """)[0][0]
    if last:
        start = max(cint(last), get_mark(FLOOR))
        set_mark(MARK, start)
        set_mark(FLOOR, start)
    elif get_mark(FLOOR):
        set_mark(MARK, get_mark(FLOOR))


@frappe.whitelist()
def pull_now():
    """On-demand pull, for the Sales Pro app to call before it shows van
    stock (POST /api/method/....stock_pull.pull_now).

    The scheduler already runs every minute; this removes even that wait
    for the one moment freshness actually matters — the rep opening their
    van. Any signed-in user may call it: it takes no input, the
    single-flight lock stops repeated taps stampeding SAP, and a caller
    who is already up to date simply gets "nothing new".
    """
    if frappe.session.user in ("Guest", None):
        raise frappe.PermissionError
    if not wanted():
        return {"ok": False, "message": _("Van stock pull is switched off.")}
    return {"ok": True, "message": pull_van_transfers(triggered_by="on-demand")}


@frappe.whitelist()
def preview_transfers(limit=10):
    """Show SAP's most recent stock transfers and whether each would be
    pulled — without changing anything.

    "checked 0 SAP transfers" only says nothing was newer than the
    high-water mark; it cannot say what SAP holds or why a given transfer
    was not matched. This answers both, and gives the DocEntry to feed to
    'Pull From DocEntry'.
    """
    frappe.only_for(("System Manager", "Administrator"))
    settings = get_settings()
    client = SAPClient(settings)
    entity = _transfer_entity(client)
    if not entity:
        return _("No stock-transfer entity found on this SAP install.")

    transfers = _Transfers(client, settings)
    mark = get_mark(MARK) or get_mark(FLOOR)

    rows = client.get_all(entity, params={
        "$orderby": "DocEntry desc",
        "$top": cint(limit) or 10,
    })

    reference_udf = transfers.reference_udf

    lines = [_("Checked up to DocEntry {0} — the live sync looks at what is above it.").format(mark), ""]
    for row in rows:
        entry = cint(row.get("DocEntry"))
        routes = sorted({
            f"{l.get('FromWarehouseCode') or row.get('FromWarehouse') or '?'} > {l.get('WarehouseCode') or '?'}"
            for l in (row.get("StockTransferLines") or [])
        })
        touches_van = any(transfers._movement(l, row) for l in (row.get("StockTransferLines") or []))
        already = frappe.db.exists("Stock Entry", {"custom_sap_docentry": str(entry)})

        if already:
            verdict = _("already pulled as {0}").format(already)
        elif not touches_van:
            verdict = (_("not in a warehouse kept here") if transfers.all_stores
                       else _("does not touch a van"))
        elif entry <= mark:
            verdict = _("not here — use 'Pull From DocEntry' with {0}, or see the log for why it failed").format(entry)
        else:
            verdict = _("would be pulled")
        # Show whether SAP really carried the integration number across —
        # the one fact that says if the correlation is working, and the
        # thing you otherwise have to open SAP to see.
        origin = (row.get(reference_udf) or "") if reference_udf else ""
        origin_note = f" [{reference_udf}={origin or '(empty)'}]" if reference_udf else ""

        lines.append(
            f"DocEntry {entry} (DocNum {row.get('DocNum')}) {str(row.get('DocDate'))[:10]} "
            f"{', '.join(routes) or 'no lines'}{origin_note} : {verdict}"
        )

    summary = "\n".join(lines)
    log_sap("Pull", "Success", entity, message=summary[:9000])
    return summary


@frappe.whitelist()
def check_integration_fields():
    """Ask SAP whether the configured user fields really exist — on the
    transfer request we push to AND on the stock transfer we pull from.

    The integration number only works if SAP carries it across that
    conversion, and nothing on the ERPNext side can see whether it does.
    A field missing on either half fails silently: the number stays blank
    with nothing on the document to say why. This answers it outright,
    and lists the user fields SAP does have, so a near-miss in the name
    is visible rather than guessed at.
    """
    frappe.only_for(("System Manager", "Administrator"))
    settings = get_settings()
    client = SAPClient(settings)
    request_entity = "InventoryTransferRequests"
    transfer_entity = _transfer_entity(client)

    lines = [
        _("Request (pushed from here): {0}").format(request_entity),
        _("Transfer (pulled from SAP): {0}").format(transfer_entity or _("NOT FOUND on this install")),
        "",
    ]

    for label, field, needs_both in (
        (_("Integration Number"), (settings.get("integration_number_udf") or "").strip(), True),
        (_("Van Flag"), (settings.get("van_request_udf") or "").strip(), False),
    ):
        if not field:
            lines.append(_("{0}: not set in SAP Integration Settings — nothing is stamped or matched.").format(label))
            continue

        # Bypass the cache: this is run precisely after adding the field
        # in SAP, and a ten-minute-old "missing" would be read as failure.
        on_request = client.has_property(request_entity, field, use_cache=False)
        on_transfer = bool(transfer_entity) and client.has_property(transfer_entity, field, use_cache=False)

        lines.append("{0} ('{1}'):".format(label, field))
        lines.append(_("  on {0}: {1}").format(request_entity, _("YES") if on_request else _("NO")))
        lines.append(_("  on {0}: {1}").format(transfer_entity or "?", _("YES") if on_transfer else _("NO")))

        if on_request and on_transfer:
            lines.append(_("  -> Working. Requests carry it and the pull can match on it."))
        elif on_request and needs_both:
            lines.append(_("  -> Half done. SAP accepts it on the request, but it is not on the "
                           "stock transfer, so the pull cannot match it back. Add the same user "
                           "field to the stock transfer in SAP and set it to copy over."))
        elif on_request:
            lines.append(_("  -> Stamped on requests. Not on the transfer, so it cannot be pulled by."))
        elif on_transfer:
            lines.append(_("  -> On the transfer but not the request, so nothing ever writes a value into it."))
        else:
            lines.append(_("  -> Not in SAP under this name. Create it, or correct the name below."))
        lines.append("")

    for entity in [e for e in (request_entity, transfer_entity) if e]:
        found = client.user_fields(entity)
        lines.append(_("User fields seen on {0}: {1}").format(
            entity, ", ".join(found) if found else _("none visible in a sample row")))
    lines.append("")
    lines.append(_("Note: SAP omits empty user fields from a sample row, so that last list "
                   "under-reports. The YES/NO answers above are the reliable ones."))

    summary = "\n".join(lines)
    log_sap("Pull", "Success", transfer_entity or request_entity, message=summary[:9000])
    return summary


@frappe.whitelist()
def pull_from_docentry(docentry):
    """Bring in SAP transfers starting at a specific one.

    The live sync starts from where it was switched on, so a transfer posted
    BEFORE that moment is never seen. This goes back to the given DocEntry
    and works forward from there.

    Transfers already here are skipped on their unique SAP DocEntry stamp,
    so going back cannot double-create stock.
    """
    frappe.only_for(("System Manager", "Administrator"))
    docentry = cint(docentry)
    if docentry < 1:
        frappe.throw(_("Enter the SAP DocEntry of the transfer to pull from."))

    settings = get_settings()
    client = SAPClient(settings)
    entity = _transfer_entity(client)
    if not entity:
        frappe.throw(_("No stock-transfer entity found on this SAP install."))
    with single_flight("pull:transfers", seconds=600, fresh=True) as lock:
        if not lock.acquired:
            frappe.throw(_("A van stock pull is running — try again in a minute."))
        start = docentry - 1 or NOTHING_YET
        set_mark(MARK, start)
        set_mark(FLOOR, min(start, get_mark(FLOOR) or start))
        handle = _Transfers(client, settings).import_one
        newest, created = newest_docentry(client, entity), 0
        for _page in range(20):
            created += poll(entity, MARK, handle, client)
            if get_mark(MARK) >= newest:
                break
    return _("{0} van transfers brought in, up to SAP DocEntry {1}.").format(created, get_mark(MARK))


def scheduled_pull():
    """Kept as an entry point; the sub-minute loop now lives in
    realtime_sync.tick, which drives transfers, invoices and payments
    from one job so they share a worker instead of competing for one.

    Migrate clears the old scheduler entry, but a stale one — or a hand
    call — must not start a second polling loop beside the real tick.
    Delegating means either route ends up in the same lock.
    """
    from stock_addon.stock_addon.sap_integration.realtime_sync import tick
    tick()
