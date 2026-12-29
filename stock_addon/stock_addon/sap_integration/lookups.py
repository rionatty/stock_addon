# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Which record here is which record in SAP.

Everything that comes in from SAP names its customer, items, warehouses,
accounts and VAT groups by SAP's codes. This is the one place that says what
those are here.
"""

import frappe
from frappe import _
from frappe.utils import cint, getdate, nowdate

from stock_addon.stock_addon.sap_integration.connection import SAPClient, SAPError, get_settings, is_cancelled
from stock_addon.stock_addon.sap_integration.pulling import Skip


def company():
    return (frappe.defaults.get_user_default("Company")
            or frappe.db.get_single_value("Global Defaults", "default_company")
            or frappe.db.get_value("Company", {}, "name"))


# ---------------------------------------------------------------- parties
def party_for(party_type, card_code):
    """The Customer or Supplier with this CardCode, or an error saying where
    it should have come from."""
    code = (card_code or "").strip()
    name = code and (frappe.db.get_value(party_type, {"custom_sap_cardcode": code}, "name")
                     or frappe.db.get_value(party_type, code, "name"))
    if not name:
        raise ValueError(_("no ERPNext {0} has CardCode {1} — run Sync {2}").format(
            _(party_type).lower(), card_code, _(f"{party_type}s")))
    return name


# ------------------------------------------------------------------ items
def item_for(sap_code):
    """The Item with this SAP code, or an error saying why it may be missing.

    One definition of "which item is this", shared with the pricing sync:
    see masters.resolve_item."""
    from stock_addon.stock_addon.sap_integration.masters import resolve_item
    code = (sap_code or "").strip()
    item = resolve_item(code)
    if not item:
        raise ValueError(f"item '{code}' is not in ERPNext. {_why_no_item()}")
    return item


def _why_no_item():
    """In the words of the setting that decided it."""
    settings = get_settings()
    groups = (settings.get("sap_item_group_codes") or "").strip()
    sales_only = not cint(settings.get("sync_all_items"))
    if groups:
        return (f"'Sync Items' only brings SAP items that are {'sales items AND ' if sales_only else ''}in "
                f"item group(s) {groups} — an item outside that filter never arrives. Widen 'SAP Item "
                "Group Codes' in SAP Integration Settings, or create the item here")
    if sales_only:
        return ("'Sync Items' only brings SAP items flagged as sales items — one that is not will never "
                "arrive. Switch on 'Sync All Items' in SAP Integration Settings, flag it in SAP, or "
                "create the item here")
    return "Run 'Sync Items', or create the item here"


# ------------------------------------------------------------- warehouses
def warehouse_for(sap_code):
    """The Warehouse mapped to this SAP one, or None."""
    code = (sap_code or "").strip()
    if not code:
        return None
    for row in get_settings().get("warehouse_mappings") or []:
        if (row.sap_warehouse_code or "").strip() == code:
            return row.erpnext_warehouse
    return None


def need_warehouse(sap_code):
    """The same, for what cannot be entered without one."""
    warehouse = warehouse_for(sap_code)
    if not warehouse:
        raise ValueError(f"SAP warehouse '{sap_code or '?'}' is not in the Warehouse Mapping table of "
                         "SAP Integration Settings — add it there")
    return warehouse


# --------------------------------------------------------------- accounts
def account_for(sap_code):
    """The Account for a SAP G/L code, or None. Never a group: nothing can be
    posted to one."""
    code = (sap_code or "").strip()
    if not code:
        return None
    return (frappe.db.get_value("Account", {"custom_sap_gl_account": code, "is_group": 0}, "name")
            or frappe.db.get_value("Account", {"account_number": code, "is_group": 0}, "name"))


# SAP has five kinds of cost centre ("dimensions"), and a line can name one of
# each. Which of them is a Cost Center here is decided when they are synced.
DIMENSIONS = ("CostingCode", "CostingCode2", "CostingCode3", "CostingCode4", "CostingCode5")


def cost_centre_for(line):
    """The Cost Center a SAP line is booked to, or None: then ERPNext uses the
    one it would have used anyway."""
    if not frappe.get_meta("Cost Center").has_field("custom_sap_cost_centre"):
        return None
    for field in DIMENSIONS:
        code = (line.get(field) or "").strip()
        found = code and frappe.db.get_value(
            "Cost Center", {"custom_sap_cost_centre": code, "is_group": 0, "disabled": 0}, "name")
        if found:
            return found
    return None


def dimension_for(cost_centre):
    """The same the other way: {"CostingCode2": "ROUTE1"}, or {} where SAP
    does not have this one."""
    if not cost_centre or not frappe.get_meta("Cost Center").has_field("custom_sap_cost_centre"):
        return {}
    code, dimension = frappe.db.get_value(
        "Cost Center", cost_centre, ["custom_sap_cost_centre", "custom_sap_dimension"]) or (None, None)
    return {DIMENSIONS[max(1, min(5, cint(dimension))) - 1]: code} if code else {}


# ------------------------------------------------------------- currencies
def sap_currency(currency):
    """What SAP calls a currency of ours.

    Its codes are typed in by hand: the dollar can be USD over there, or US$,
    or $. The international code beside it says which one it is.
    """
    for fresh in (False, True):          # kept for an hour, and it may be new there
        rows = _sap_currencies(fresh)
        for field in ("Code", "DocumentsCode"):
            for row in rows:
                if row[field].upper() == currency.upper():
                    return row["Code"]
    if not rows:
        return currency                  # SAP will not show its list
    raise SAPError(
        f"SAP has no currency {currency}. It has {', '.join(row['Code'] for row in rows)}. Add {currency} there, "
        f"under Administration > Setup > Financials > Currencies, or enter {currency} as the International Code "
        "of the one that is meant.")


def _sap_currencies(fresh=False):
    key = "sap_currencies"
    rows = None if fresh else frappe.cache().get_value(key, expires=True)
    if rows is None:
        try:
            found = SAPClient().get_all("Currencies")
        except SAPError as e:
            if not e.refused:
                raise
            found = []
        rows = [{field: (row.get(field) or "").strip() for field in ("Code", "DocumentsCode")} for row in found]
        frappe.cache().set_value(key, rows, expires_in_sec=3600)
    return rows


# -------------------------------------------------------------------- tax
def tax_template_for(vat_group, buying=False):
    """The tax template mapped to a SAP VAT group, or None."""
    code = (vat_group or "").strip()
    if not code:
        return None
    field = "erpnext_purchase_tax_template" if buying else "erpnext_tax_template"
    for row in get_settings().get("tax_mappings") or []:
        if (row.sap_tax_code or "").strip() == code:
            return row.get(field)
    return None


def tax_is_in_prices(doc):
    """Is the rate on this selling document what the customer pays, VAT and all?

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
    return bool(cint(get_settings().get("prices_include_tax")))


# ------------------------------------------------------- what is not wanted
def since(settings=None):
    """Oldest document date worth importing.

    Falls back to the go-live date so switching this on does not drag in
    years of SAP history on the first run.
    """
    settings = settings or get_settings()
    return getdate(settings.get("document_pull_from_date") or settings.get("go_live_date") or nowdate())


def too_old(row, field="DocDate"):
    date = str(row.get(field) or "")[:10]
    if not date:
        return False
    try:
        return getdate(date) < since()
    except Exception:
        return False


def refuse_unwanted(row, field="DocDate"):
    """The reasons that hold for every kind of document."""
    if too_old(row, field):
        raise Skip(_("older than the Pull Documents From date"))
    if is_cancelled(row):
        raise Skip(_("cancelled in SAP"))
