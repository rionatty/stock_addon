# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""ERPNext → SAP B1: what each selling document looks like in SAP.

Wired on on_submit and on_cancel (hooks.py), all guarded by SAP
Integration Settings:

  Sales Order              → /Orders          (timing set by "Send Sales
                             Orders": On Submit / Manual Only / Off)
  Sales Invoice            → /Invoices        (is_return → /CreditNotes)
  Material Request (MT)    → /InventoryTransferRequests
  Payment Entry (Receive)  → /IncomingPayments
  Field Expense (Posted)   → JournalVouchersService_Add (a DRAFT journal
                             entry — a SERVICE action, not an entity set;
                             SAP posts it to the ledger when approved)

This file builds the payloads. Sending them once and only once, retrying
and cancelling is the same for every document and lives in sending.py.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    log_sap,
    odata_text,
    origin_text,
)
from stock_addon.stock_addon.sap_integration.sending import (  # noqa: F401
    Flow,
    cancel_document,
    in_sap,
    mark_in_sap,
    push_document,
    push_pending,
    queue_cancel,
    queue_send,
    register,
    resend_from_log,
    retry_failed,
)


# ------------------------------------------------------------- helpers
def _wh_map():
    settings = get_settings()
    return {m.erpnext_warehouse: m.sap_warehouse_code for m in (settings.warehouse_mappings or [])}


def _sap_warehouse(erp_warehouse, required=False, context=""):
    if not erp_warehouse:
        if required:
            # distinct from "mapped but unknown" — the document simply
            # never named one, so no mapping table entry could help
            raise SAPError(
                f"No {context} warehouse on this document. ERPNext allows a Material "
                "Transfer request without one, but SAP requires it — set it on the "
                "request, or set a Default Source Warehouse in SAP Integration Settings."
            )
        return None
    code = _wh_map().get(erp_warehouse)
    if required and not code:
        raise SAPError(
            f"No SAP warehouse code mapped for ERPNext warehouse '{erp_warehouse}' "
            f"({context}). Add it in SAP Integration Settings → Warehouse Mapping."
        )
    return code


def _cardcode(customer):
    code = frappe.db.get_value("Customer", customer, "custom_sap_cardcode")
    if not code:
        raise SAPError(
            f"Customer '{customer}' has no SAP CardCode. "
            "Run 'Sync Customers' in SAP Integration Settings, or set "
            "custom_sap_cardcode on the customer."
        )
    return code


def _account_code(account, required=True):
    """The SAP G/L code for an ERPNext account.

    "SAP G/L Account" on the account wins; the ERPNext Account Number is
    the fallback for sites where the two charts already use the same
    codes. Everything posted to SAP as a ledger line — incoming payments,
    banking, expense journals — resolves its account through here.
    """
    if not account:
        if required:
            raise SAPError("No account given to resolve a SAP G/L code for.")
        return None

    values = frappe.db.get_value(
        "Account", account, ["custom_sap_gl_account", "account_number"], as_dict=True
    ) or {}
    code = (values.get("custom_sap_gl_account") or values.get("account_number") or "").strip()
    if not code and required:
        raise SAPError(
            f"Account '{account}' has no SAP G/L code. Set 'SAP G/L Account' on "
            "the ERPNext account (or fill its Account Number to reuse that)."
        )
    return code or None


def _sap_items(item_codes):
    """What SAP knows about these items: {ItemCode: row}."""
    codes = sorted({(c or "").strip() for c in item_codes if (c or "").strip()})
    client = SAPClient()
    found = {}
    for start in range(0, len(codes), 20):   # keep each $filter a sane length
        expression = " or ".join(
            f"ItemCode eq {odata_text(code)}" for code in codes[start:start + 20])
        rows = client.get_all("Items", params={
            "$select": "ItemCode,UoMGroupEntry,InventoryUoMEntry",
            "$filter": expression,
        })
        found.update({(row.get("ItemCode") or "").strip(): row for row in rows})
    return found


def _assert_items_in_sap(doc):
    """SAP's row for every item on the document, or an error naming the ones
    it does not have.

    SAP silently DROPS document lines whose item it does not recognise,
    then rejects the document for having no lines ("Item number is
    missing", -5009). Checking first turns that into a message naming the
    actual items — typically ones created in ERPNext that were never
    created in, or synced from, SAP.
    """
    codes = [item.item_code for item in doc.items]
    found = _sap_items(codes)
    missing = sorted({code for code in codes if code and code not in found})
    if missing:
        raise SAPError(
            "These items do not exist in SAP: {0}. They were created in ERPNext "
            "rather than synced from SAP, so SAP discards the lines and rejects the "
            "document. Create them in SAP, or use items that came from the item "
            "sync.".format(", ".join(missing))
        )
    return found


# -------------------------------------------------------- units of measure
NO_UNIT_GROUP = (None, "", -1)       # SAP's "Manual" group is -1


def _sap_units(client):
    """({unit code: AbsEntry}, {unit group: the units in it}), an hour at a time."""
    key = "sap_units"
    cached = frappe.cache().get_value(key, expires=True)
    if cached:
        return cached

    from stock_addon.stock_addon.sap_integration.masters import _normalise, _uom_maps
    entry_to_code, group_lines, group_base = _uom_maps(client)
    entries = {_normalise(code): entry for entry, code in entry_to_code.items()}
    groups = {
        group: {line.get("AlternateUoM") for line in lines} | {group_base.get(group)}
        for group, lines in group_lines.items()
    }
    frappe.cache().set_value(key, (entries, groups), expires_in_sec=3600)
    return entries, groups


def _in_sap_units(item, sap_item, has_batches):
    """(quantity, how many of SAP's units one of ours holds, the fields that
    say which unit it is).

    A bare quantity is read by SAP in the item's own SALES unit. Twelve
    pieces of something SAP sells by the carton went over as twelve cartons,
    and one carton of something it sells by the piece as one piece.
    """
    factor = flt(item.get("conversion_factor")) or 1.0
    stock_qty = abs(flt(item.qty)) * factor

    group = sap_item.get("UoMGroupEntry")
    if group in NO_UNIT_GROUP:
        return stock_qty, factor, {"UseBaseUnits": "tYES"}

    # Batch quantities are counted in the inventory unit, so a line that
    # carries batches is sent in that unit and the two agree.
    if not has_batches and item.get("uom") and item.uom != item.get("stock_uom"):
        from stock_addon.stock_addon.sap_integration.masters import _normalise
        entries, groups = _sap_units(SAPClient())
        entry = entries.get(_normalise(item.uom))
        if entry is not None and entry in groups.get(group, ()):
            return abs(flt(item.qty)), 1.0, {"UoMEntry": entry}

    inventory = sap_item.get("InventoryUoMEntry")
    if inventory in NO_UNIT_GROUP:
        return stock_qty, factor, {"UseBaseUnits": "tYES"}
    return stock_qty, factor, {"UoMEntry": inventory}


def _sap_batch_number(batch):
    """What SAP calls a batch: see stock_pull._ensure_batch."""
    known = frappe.db.get_value(
        "Batch", batch, ["custom_sap_batch_number", "batch_id"], as_dict=True) or {}
    return known.get("custom_sap_batch_number") or known.get("batch_id") or batch


def _batch_numbers_for_row(item):
    """BatchNumbers for an invoice line — handles both the plain batch_no
    field and the v15/v16 Serial and Batch Bundle. Quantities are in the
    stock unit, which is what a bundle holds and what SAP counts batches in."""
    qty = abs(flt(item.qty)) * (flt(item.get("conversion_factor")) or 1.0)
    if item.get("batch_no"):
        return [{"BatchNumber": _sap_batch_number(item.batch_no), "Quantity": qty}]

    bundle = item.get("serial_and_batch_bundle")
    if bundle:
        entries = frappe.get_all(
            "Serial and Batch Entry",
            filters={"parent": bundle, "parenttype": "Serial and Batch Bundle"},
            fields=["batch_no", "qty"],
        )
        out = []
        for entry in entries:
            if not entry.batch_no:
                continue
            out.append({"BatchNumber": _sap_batch_number(entry.batch_no), "Quantity": abs(flt(entry.qty))})
        return out
    return []


# SAP B1 carries five cost-centre dimensions on a document line, named
# CostingCode..CostingCode5. Each is held against the sales person, since
# in route selling the rep IS the dimension — their route, their vehicle,
# their depot.
COSTING_FIELDS = (
    ("custom_sap_costing_code",  "CostingCode"),
    ("custom_sap_costing_code2", "CostingCode2"),
    ("custom_sap_costing_code3", "CostingCode3"),
    ("custom_sap_costing_code4", "CostingCode4"),
    ("custom_sap_costing_code5", "CostingCode5"),
)


def _sales_person_for(doc):
    """The rep a document belongs to, most direct claim first."""
    named = (doc.get("sales_person") or "").strip()      # Field Expense
    if named:
        return named

    for row in doc.get("sales_team") or []:              # Sales Order / Invoice
        if row.get("sales_person"):
            return row.sales_person

    # The customer's own rep — SAP fills this in on every customer sync,
    # so it answers for documents that carry no sales team of their own.
    customer = (doc.get("customer") or "").strip()
    if customer:
        owner = frappe.db.get_value(
            "Sales Team",
            {"parenttype": "Customer", "parent": customer},
            "sales_person",
        )
        if owner:
            return owner

    # Finally whoever created it: the app signs in as the rep.
    employee = frappe.db.get_value("Employee", {"user_id": doc.get("owner")}, "name")
    if employee:
        return frappe.db.get_value("Sales Person", {"employee": employee}, "name")
    return None


def _set_sales_employee(payload, doc):
    """Name the rep on a SAP document header.

    Without SalesPersonCode SAP files the document under "No Sales
    Employee / Buyer", so nothing in SAP can be reported by rep however
    carefully ERPNext records the sales team. The code is the SAP
    SalesEmployeeCode held on the Sales Person, and SAP wants it as an
    integer.
    """
    meta = frappe.get_meta("Sales Person")
    if not meta.get_field("custom_sap_sales_employee_code"):
        return                                  # fixtures not migrated yet

    sales_person = _sales_person_for(doc)
    if not sales_person:
        return

    code = (frappe.db.get_value(
        "Sales Person", sales_person, "custom_sap_sales_employee_code") or "").strip()
    if not code:
        # Say so once an hour per rep: silently filing everything under
        # "no sales employee" is precisely the failure this prevents, and
        # a message per document would drown the log.
        key = f"sap_no_employee_code:{sales_person}"
        if not frappe.cache().get_value(key):
            frappe.cache().set_value(key, 1, expires_in_sec=3600)
            log_sap("Push", "Warning", "SalesPersons", message=(
                f"Sales Person '{sales_person}' has no SAP Sales Employee Code, so "
                "documents are reaching SAP under 'No Sales Employee / Buyer'. Run "
                "'Sync Customers' to match them by name, or fill the code in on the "
                "sales person."))
        return

    try:
        payload["SalesPersonCode"] = int(code)
    except ValueError:
        log_sap("Push", "Warning", "SalesPersons", message=(
            f"Sales Person '{sales_person}' has SAP Sales Employee Code '{code}', "
            "which is not a number — SAP expects SalesEmployeeCode as an integer."))


def _costing_codes(doc):
    """SAP dimension codes to stamp on this document's lines.

    Empty when the rep cannot be resolved or has none set — an absent
    dimension is left out of the payload entirely rather than sent blank,
    so SAP applies whatever rule it would have applied anyway.
    """
    meta = frappe.get_meta("Sales Person")
    fields = [erp for erp, _ in COSTING_FIELDS if meta.get_field(erp)]
    if not fields:
        return {}                       # fixtures not migrated yet

    sales_person = _sales_person_for(doc)
    if not sales_person:
        return {}

    row = frappe.db.get_value("Sales Person", sales_person, fields, as_dict=True) or {}
    return {
        sap: (row.get(erp) or "").strip()
        for erp, sap in COSTING_FIELDS
        if (row.get(erp) or "").strip()
    }


def _is_tax_inclusive(doc):
    """Is the ERPNext rate the price the customer pays (VAT included)?

    SAP always computes VAT itself from the line's tax code, so sending a
    gross price as UnitPrice makes SAP add the tax a second time — the
    document then totals more than the ERPNext invoice.

    Read from the document where possible:
      - tax rows flagged "included in print rate" -> rate is gross
      - ordinary tax rows on top                  -> rate is net
      - no tax rows at all                        -> ambiguous, so the
        "Prices Include Tax" setting decides (default on: retail/van
        prices quote VAT-inclusive, and SAP still applies its own
        default tax code to the line).
    """
    tax_rows = doc.get("taxes") or []
    if tax_rows:
        return any(cint(t.get("included_in_print_rate")) for t in tax_rows)
    return cint(get_settings().get("prices_include_tax"))


def _vat_group_for(doc):
    """SAP VatGroup for the invoice's ERPNext tax template, via the
    Settings → Tax Mapping table. None when unmapped (SAP then applies
    the item/BP default tax)."""
    template = doc.get("taxes_and_charges")
    if not template:
        return None
    for m in (get_settings().get("tax_mappings") or []):
        if m.erpnext_tax_template == template:
            return m.sap_tax_code
    return None


# ----------------------------------------------------- sales documents
def _sales_lines(doc):
    """The lines of an invoice, credit note or order.

    The price follows the tax: where the ERPNext rate already includes VAT
    it goes over as PriceAfterVAT, SAP's gross unit price, and SAP works
    the net and the VAT back out of it. Where it does not, it is the net
    UnitPrice and SAP adds the tax on top. Sending a gross price as
    UnitPrice makes SAP add the tax a second time.
    """
    sap_items = _assert_items_in_sap(doc)
    price_field = "PriceAfterVAT" if _is_tax_inclusive(doc) else "UnitPrice"
    vat_group = _vat_group_for(doc)
    costing = _costing_codes(doc)

    lines = []
    for item in doc.items:
        batches = _batch_numbers_for_row(item)
        quantity, per_unit, unit = _in_sap_units(item, sap_items[item.item_code], bool(batches))
        line = {
            "ItemCode": item.item_code,
            "Quantity": quantity,
            # The rate before any discount given on the whole document: that
            # one goes on the header, as it does here.
            price_field: flt(item.rate) / per_unit,
            **unit,
        }
        if vat_group:
            line["VatGroup"] = vat_group
        warehouse = _sap_warehouse(item.get("warehouse"))
        if warehouse:
            line["WarehouseCode"] = warehouse
        # per-line promise date on an order; SAP keeps its own line ship dates
        if item.get("delivery_date"):
            line["ShipDate"] = str(item.delivery_date)
        if batches:
            line["BatchNumbers"] = batches
        line.update(costing)
        lines.append(line)
    return lines


def _sales_header(doc, date, due_date):
    """What an invoice, a credit note and an order have in common."""
    payload = {
        "CardCode": _cardcode(doc.customer),
        "DocDate": str(date),
        "DocDueDate": str(due_date or date),
        # The bare name, not the label: both the pull and a resend look a
        # document up by it.
        "NumAtCard": doc.name,
        "Comments": origin_text(doc.name)[:254],
        "DocumentLines": _sales_lines(doc),
    }
    _set_currency(payload, doc)
    discount = _document_discount(doc)
    if discount:
        payload["DiscountPercent"] = discount
    _set_sales_employee(payload, doc)
    return payload


def _set_currency(payload, doc):
    """Name the currency and rate of a document that is not in the company's.

    Without them SAP opens it in the customer's or the local currency, and
    USD 100 is booked as UGX 100.
    """
    company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
    currency = doc.get("currency")
    if currency and currency != company_currency:
        payload["DocCurrency"] = currency
        payload["DocRate"] = flt(doc.get("conversion_rate"))


def _document_discount(doc):
    """The discount given on the document as a whole, as SAP's percentage.

    SAP takes it off before tax and ERPNext off the grand or net total, but
    as a share of the document the two are the same.
    """
    discount = abs(flt(doc.get("discount_amount")))
    if not discount:
        return 0
    if (doc.get("apply_discount_on") or "Grand Total") == "Net Total":
        before = abs(flt(doc.get("net_total"))) + discount
    else:
        before = abs(flt(doc.get("grand_total"))) + discount
    return flt(discount / before * 100, 6) if before else 0


def _verify_total(doc, result):
    """Say so when SAP's document comes to a different amount than ours.

    Unmapped tax, a price list rule in SAP or a rounding setting all give a
    perfectly valid SAP document for the wrong money, and nothing else would
    ever mention it.
    """
    sap_total = result.get("DocTotal") if isinstance(result, dict) else None
    if sap_total is None:
        return                                  # SAP was asked not to answer in full
    ours = abs(flt(doc.get("base_rounded_total")) or flt(doc.get("base_grand_total")))
    if abs(ours - abs(flt(sap_total))) <= 1:
        return
    log_sap("Push", "Warning", doc.doctype, doc.doctype, doc.name, result.get("DocEntry"), message=(
        f"{doc.name} totals {ours:,.2f} here, but SAP's document {result.get('DocNum')} totals "
        f"{flt(sap_total):,.2f} (SAP VAT {flt(result.get('VatSum')):,.2f}). Usually the tax template "
        "has no SAP code in the Tax Mapping table, or SAP applied a price or discount of its own."))


def _by_our_number(doc):
    return f"NumAtCard eq {odata_text(doc.name)}"


DOCUMENT_FIELDS = "DocEntry,DocNum,Cancelled,CancelStatus"


def build_sales_invoice(doc):
    return _sales_header(doc, doc.posting_date, doc.get("due_date"))


def build_sales_order(doc):
    # DocDueDate on an order is the delivery promise, not a payment date
    return _sales_header(doc, doc.transaction_date, doc.get("delivery_date"))


def _invoice_entity(doc):
    return "CreditNotes" if cint(doc.is_return) else "Invoices"


def _invoice_flag(doc):
    return "push_credit_notes" if cint(doc.is_return) else "push_sales_invoices"


def _switched_off(doctype):
    return _("Pushing {0} is switched off in SAP Integration Settings.").format(_(doctype))


def sales_order_push_mode():
    """When Sales Orders go to SAP: 'On Submit', 'Manual Only' or 'Off'."""
    return (get_settings().get("sales_order_push") or "On Submit").strip()


def _order_blocked(doc):
    if sales_order_push_mode() == "Off":
        return _("Sending Sales Orders to SAP is switched off in SAP Integration Settings.")
    return None


# A mode rather than a checkbox: "Manual Only" must still allow the button.
register(Flow(
    doctype="Sales Order",
    label="Sales Order",
    # entity naming has bitten us three times — probe rather than assume
    endpoint=lambda doc: SAPClient().probe_entity(("Orders", "SalesOrders")) or "Orders",
    build=build_sales_order,
    automatic=lambda doc: sales_order_push_mode() == "On Submit",
    blocked=_order_blocked,
    find=_by_our_number,
    find_fields=f"{DOCUMENT_FIELDS},DocumentStatus",
    closes=True,
    verify=_verify_total,
))

register(Flow(
    doctype="Sales Invoice",
    label="Sales Invoice",
    endpoint=_invoice_entity,
    build=build_sales_invoice,
    automatic=lambda doc: integration_enabled(_invoice_flag(doc)),
    blocked=lambda doc: None if integration_enabled(_invoice_flag(doc)) else _switched_off(doc.doctype),
    find=_by_our_number,
    find_fields=DOCUMENT_FIELDS,
    verify=_verify_total,
))


# ---------------------------------------------------- transfer request
def _header_warehouse(doc, fieldname, lines, line_key):
    """The SAP code for a transfer's header warehouse, or None.

    Read from the document's own header first. When that is blank —
    ERPNext does not insist on it — the lines answer instead, but only if
    they all name the same warehouse: a request drawing from two sources
    has no single header source, and choosing one would misstate the
    document rather than complete it.
    """
    code = _sap_warehouse(doc.get(fieldname))
    if code:
        return code
    codes = {line.get(line_key) for line in lines if line.get(line_key)}
    return next(iter(codes)) if len(codes) == 1 else None


def _transfer_remark(doc):
    return f"{origin_text(doc.name)} — {doc.get('custom_narration') or 'van stock request'}"[:250]


def _by_transfer_remark(doc):
    """A transfer request has no reference number in SAP, only its remark.

    Only the start of it: the narration after the number can be edited. The
    space at the end keeps request 9 from matching request 91.
    """
    return f"startswith(Comments, {odata_text(origin_text(doc.name) + ' ')})"


def build_transfer_request(doc):
    # ERPNext lets a Material Transfer request leave the source blank (it
    # is picked at Stock Entry time); SAP will not. Fall back to the
    # configured default so desk-created requests still reach SAP.
    default_source = get_settings().get("default_source_warehouse")
    _assert_items_in_sap(doc)
    lines = []
    for item in doc.items:
        from_wh = item.get("from_warehouse") or doc.get("set_from_warehouse") or default_source
        to_wh = item.get("warehouse") or doc.get("set_warehouse")
        lines.append({
            "ItemCode": item.item_code,
            "Quantity": flt(item.get("stock_qty") or item.qty),
            "FromWarehouseCode": _sap_warehouse(from_wh, required=True, context="source"),
            # line-level target — SAP uses WarehouseCode as the TO warehouse
            "WarehouseCode": _sap_warehouse(to_wh, required=True, context="target/van"),
        })

    payload = {
        "DocDate": str(doc.transaction_date),
        "DueDate": str(doc.schedule_date or doc.transaction_date),
        "Comments": _transfer_remark(doc),
        "StockTransferLines": lines,
    }

    # The header warehouses — OWTQ.Filler and OWTQ.ToWhsCode, which SAP
    # calls FromWarehouse and ToWarehouse. Left unset, SAP fills both from
    # its own default and the request reads as a transfer from a warehouse
    # to itself, however correct the lines underneath are. That is what
    # made a pushed request show FG-WHSE at both ends while its lines said
    # Dpot7328.
    #
    # The document's own header wins; failing that the lines decide, but
    # only when they agree. A request drawing from two sources has no
    # single header source, and inventing one would misstate it.
    header_from = _header_warehouse(doc, "set_from_warehouse", lines, "FromWarehouseCode") \
        or _sap_warehouse(default_source)
    header_to = _header_warehouse(doc, "set_warehouse", lines, "WarehouseCode")
    if header_from:
        payload["FromWarehouse"] = header_from
    if header_to:
        payload["ToWarehouse"] = header_to

    # Mark it in SAP as van stock. The pull then finds the resulting
    # transfer by this flag rather than by DocEntry, so stock comes back
    # without anyone having to know a document number.
    settings = get_settings()

    # The correlation key. SAP copies this onto the Stock Transfer when the
    # request is converted, so the pull can find exactly the transfers that
    # originated here — which a flag living only on the request cannot do.
    #
    # Both user fields are checked against SAP before being sent. An
    # unknown property makes Service Layer reject the whole document, so
    # the alternative to checking is a van request that cannot be pushed
    # at all; and a field silently absent from SAP is exactly the failure
    # that leaves the number blank with nothing to show for it.
    reference_udf = (settings.get("integration_number_udf") or "").strip()
    if reference_udf:
        if SAPClient().has_property("InventoryTransferRequests", reference_udf):
            payload[reference_udf] = doc.name
        else:
            log_sap("Push", "Warning", "InventoryTransferRequests",
                    reference_doctype=doc.doctype, reference_name=doc.name, message=(
                        f"Integration number field '{reference_udf}' does not exist on the SAP "
                        "Inventory Transfer Request, so the request was sent without it and the "
                        "pull cannot match it back. Create that user field in SAP (on BOTH the "
                        "transfer request and the stock transfer, set to copy across), or correct "
                        "the name in SAP Integration Settings. Use 'Check SAP User Fields' there "
                        "to see the names SAP actually has."))

    udf = (settings.get("van_request_udf") or "").strip()
    if udf and SAPClient().has_property("InventoryTransferRequests", udf):
        payload[udf] = (settings.get("van_request_udf_value") or "Yes").strip()

    return payload


register(Flow(
    doctype="Material Request",
    label="Stock Transfer Request",
    endpoint=lambda doc: "InventoryTransferRequests",
    build=build_transfer_request,
    automatic=lambda doc: integration_enabled("push_transfer_requests"),
    blocked=lambda doc: None if integration_enabled("push_transfer_requests") else _switched_off(doc.doctype),
    filters={"docstatus": 1, "material_request_type": "Material Transfer"},
    find=_by_transfer_remark,
    # Nor does it have a Cancelled flag: closed is all SAP says of one it cancelled.
    find_fields="DocEntry,DocNum,DocumentStatus",
    closes=True,
))


# --------------------------------------------------- incoming payments
def _sap_date(value):
    """A date SAP will read the same way every time.

    str() on a date already gives ISO, but a value that reached the
    document as a string can arrive as '2026-9-6' and go out unpadded.
    OData wants yyyy-MM-dd, so normalise rather than hope.
    """
    if not value:
        return None
    try:
        return getdate(value).isoformat()
    except Exception:
        return str(value)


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


def _sap_invoice_state(docentries):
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
        rows = client.get_all("Invoices", params={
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


def build_incoming_payment(doc):
    settings = get_settings()
    _assert_local_currency(doc)

    # The account the money actually landed in — each route/van has its
    # own cash account and banking has its own bank account, so the SAP
    # posting must follow the ERPNext account rather than one global
    # code. The setting is only the fallback for accounts not yet mapped.
    account_code = _account_code(doc.get("paid_to"), required=False) or settings.sap_cash_account
    if not account_code:
        raise SAPError(
            f"Account '{doc.get('paid_to')}' has no SAP G/L code, and no fallback "
            "is set in SAP Integration Settings (SAP Cash G/L Account Code)."
        )

    # SAP splits the payment by instrument: cash goes in CashAccount,
    # anything through a bank goes in TransferAccount with the date and
    # amount, or the document simply will not post.
    is_bank = frappe.db.get_value("Account", doc.get("paid_to"), "account_type") == "Bank"
    payload = {
        "CardCode": _cardcode(doc.party),
        "DocDate": _sap_date(doc.posting_date),
        "Remarks": origin_text(doc.name)[:250],
    }
    if is_bank:
        payload["TransferAccount"] = account_code
        payload["TransferSum"] = flt(doc.paid_amount)
        payload["TransferDate"] = _sap_date(doc.get("reference_date") or doc.posting_date)
        if doc.get("reference_no"):
            payload["TransferReference"] = str(doc.reference_no)[:50]
    else:
        payload["CashAccount"] = account_code
        payload["CashSum"] = flt(doc.paid_amount)

    # Which ERPNext references could point at a SAP invoice at all.
    # Credit notes (is_return) and invoices that never reached SAP cannot.
    # One line per invoice: ERPNext has a row for each of its instalments.
    wanted, unmapped = {}, []
    for ref in doc.get("references", []):
        if ref.reference_doctype != "Sales Invoice":
            unmapped.append(f"{ref.reference_doctype} {ref.reference_name}")
            continue
        docentry, is_return = frappe.db.get_value(
            "Sales Invoice", ref.reference_name, ["custom_sap_docentry", "is_return"]
        ) or (None, 0)
        if cint(is_return) or not docentry:
            unmapped.append(ref.reference_name)
            continue
        amount, _name = wanted.get(cint(docentry), (0, None))
        wanted[cint(docentry)] = (amount + flt(ref.allocated_amount), ref.reference_name)

    # Ask SAP what is still open before applying anything. A single line
    # naming a settled invoice makes SAP reject the ENTIRE payment.
    state = {}
    if wanted:
        try:
            state = _sap_invoice_state(wanted)
        except Exception as e:
            # Reading failed — post the allocation as ERPNext has it
            # rather than silently changing where the money goes.
            log_sap("Push", "Warning", "IncomingPayments", doc.doctype, doc.name, message=(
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
            invoices.append({"DocEntry": entry, "SumApplied": applied, "InvoiceType": "it_Invoice"})
            left = flt(left - applied, 6)

    if invoices:
        payload["PaymentInvoices"] = invoices

    # Whatever is not applied — surplus, or an invoice SAP has already
    # settled — is deliberately left off. SAP then posts the difference
    # ON ACCOUNT against the customer, which is what a customer paying
    # more than they were invoiced should produce. Say so, because the
    # SAP payment will not match the ERPNext allocation line for line.
    applied_total = sum(flt(line["SumApplied"]) for line in invoices)
    on_account = flt(doc.paid_amount) - applied_total
    if on_account > 0.005:
        notes.append(f"{on_account} left unapplied — SAP posts it on account for "
                     f"{payload['CardCode']}")
    if notes:
        log_sap("Push", "Warning", "IncomingPayments", doc.doctype, doc.name,
                message=("Payment {0}: ".format(doc.name) + "; ".join(notes)))

    return payload


register(Flow(
    doctype="Payment Entry",
    label="Incoming Payment",
    endpoint=lambda doc: "IncomingPayments",
    build=build_incoming_payment,
    applies=lambda doc: doc.get("payment_type") == "Receive" and doc.get("party_type") == "Customer",
    automatic=lambda doc: integration_enabled("push_incoming_payments"),
    blocked=lambda doc: None if integration_enabled("push_incoming_payments") else _switched_off(doc.doctype),
    filters={"docstatus": 1, "payment_type": "Receive", "party_type": "Customer"},
    find=lambda doc: f"Remarks eq {odata_text(origin_text(doc.name))}",
))


# ------------------------------------------------------ expense as JV
def build_expense_voucher(doc):
    # SAP B1 Memo/LineMemo columns are nvarchar(50) — hard limit.
    costing = _costing_codes(doc)
    lines, total = [], 0.0
    for row in doc.expense_items:
        if flt(row.amount) <= 0:  # mirror make_journal_entry's > 0 filter
            continue
        lines.append(dict({
            "AccountCode": _account_code(row.expense_account),
            "Debit": flt(row.amount),
            "Credit": 0,
            "LineMemo": (row.description or row.expense_type or doc.name)[:50],
        }, **costing))
        total += flt(row.amount)
    if not lines:
        raise SAPError(f"Field Expense {doc.name} has no positive expense lines to post.")
    lines.append(dict({
        "AccountCode": _account_code(doc.paid_from_account),
        "Debit": 0,
        "Credit": total,
        "LineMemo": f"Field Expense {doc.name}"[:50],
    }, **costing))

    # A Journal Voucher, not a Journal Entry. The DI reference is explicit
    # about the difference: a voucher is a DRAFT for journal entries and
    # "no values are created in the general ledger" until somebody in SAP
    # posts it. Field expenses claimed from a phone are reviewed before
    # they hit the ledger, which is the whole reason the setting has
    # always been called "Push Expenses as Journal Vouchers".
    #
    # The shape follows the object: JournalVouchers holds JournalEntries,
    # which holds the lines (JournalVouchers.JournalEntries.Lines in the
    # DI API), so the entry is nested rather than sent flat.
    # The service takes the voucher wrapping ONE journal entry — singular
    # JournalVoucher.JournalEntry, not a collection. A voucher is a draft:
    # SAP posts it to the ledger when somebody approves it, which is the
    # whole reason expenses claimed on a phone go this way rather than
    # straight to /JournalEntries.
    posting_date = str(doc.expense_date)
    return {
        "JournalVoucher": {
            "JournalEntry": {
                "ReferenceDate": posting_date,
                "DueDate": posting_date,
                "Memo": f"SalesPro {doc.name}"[:50],
                "JournalEntryLines": lines,
            },
        },
    }


# Journal vouchers are not an entity collection — SAP exposes them as a
# SERVICE action. That is why probing /JournalVouchers only ever returned
# "Unrecognized resource path": there is no such resource to GET. The
# action takes the voucher wrapped around a single journal entry.
VOUCHER_SERVICE = "JournalVouchersService_Add"


def _voucher_entity():
    """The path that creates a journal voucher.

    A setting still wins, so an install that names its service
    differently can be pointed at it without a code change.
    """
    return (get_settings().get("expense_voucher_entity") or "").strip() or VOUCHER_SERVICE


register(Flow(
    doctype="Field Expense",
    label="Expense Journal Voucher",
    endpoint=lambda doc: _voucher_entity(),
    build=build_expense_voucher,
    automatic=lambda doc: integration_enabled("push_expense_journals"),
    blocked=lambda doc: None if integration_enabled("push_expense_journals") else _switched_off(doc.doctype),
    filters={"status": "Posted"},
    # A voucher is a draft: SAP offers no way to list them, so one whose
    # answer was lost is left for a person to look for ("Check in SAP").
    cancels=False,
))


# ----------------------------------------------------------------- hooks
def on_document_submit(doc, method=None):
    """on_submit of every document that goes to SAP."""
    queue_send(doc)


def on_document_cancel(doc, method=None):
    """on_cancel of every document that goes to SAP."""
    queue_cancel(doc)


def on_field_expense_posted(doc):
    """Called from field_expense.make_journal_entry after posting."""
    queue_send(doc)
