# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP B1 → ERPNext master data sync.

- Items:      /Items (what is sold or, where that is switched on, raw
              materials and everything else as well; optionally limited
              to given SAP item group codes). item_code == SAP ItemCode,
              so transaction push needs no item mapping at all.
- Customers and suppliers: see partners.py.
- Sales Persons: /SalesPersons — created in ERPNext if missing so the
              customer's route/rep is visible.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    single_flight,
    get_settings,
    integration_enabled,
    log_sap,
)
from stock_addon.stock_addon.sap_integration.directions import BOTH, FROM_SAP, OFF, direction


def _bool(sap_value):
    return sap_value == "tYES"


def _first_leaf(doctype):
    return frappe.db.get_value(doctype, {"is_group": 0}, "name")


def _root_group(doctype, parent_field):
    # ("is", "not set") compiles to IS NULL OR '' — a plain IN ('', NULL)
    # never matches NULL parents.
    from frappe.utils.nestedset import get_root_of
    try:
        return get_root_of(doctype)
    except Exception:
        return frappe.db.get_value(
            doctype, {"is_group": 1, parent_field: ("is", "not set")}, "name"
        )


def _ensure_uom(uom_name):
    uom_name = (uom_name or "").strip() or "Nos"
    if not frappe.db.exists("UOM", uom_name):
        frappe.get_doc({"doctype": "UOM", "uom_name": uom_name}).insert(ignore_permissions=True)
    return uom_name


def _ensure_tree_leaf(doctype, name_field, parent_field, leaf_name):
    """Create a leaf node (e.g. an Item Group / Customer Group mirroring a
    SAP group) under the tree root if it doesn't exist. Returns its name,
    or None when it can't be created."""
    leaf_name = (leaf_name or "").strip()
    if not leaf_name:
        return None
    # return the STORED docname (exists() matches case-insensitively on
    # MariaDB — returning the SAP casing would make every re-home
    # comparison a phantom diff that rewrites on each sync)
    stored = frappe.db.get_value(doctype, leaf_name, "name")
    if stored:
        return stored
    from frappe.utils.nestedset import get_root_of
    try:
        root = get_root_of(doctype)
        frappe.get_doc({
            "doctype": doctype,
            name_field: leaf_name,
            parent_field: root,
            "is_group": 0,
        }).insert(ignore_permissions=True)
        return leaf_name
    except Exception:
        frappe.log_error(frappe.get_traceback(), f"SAP sync: could not create {doctype} '{leaf_name}'")
        return None


# ----------------------------------------------------- uoms and groups
def _uom_maps(client):
    """Returns (entry_to_code, group_lines, group_base):
    entry_to_code: SAP UoM AbsEntry -> UoM code
    group_lines:   SAP UoM group AbsEntry -> its definition rows
    group_base:    SAP UoM group AbsEntry -> base UoM AbsEntry."""
    uoms = client.get_all("UnitOfMeasurements", params={"$select": "AbsEntry,Code,Name"})
    entry_to_code = {u.get("AbsEntry"): (u.get("Code") or u.get("Name")) for u in uoms}
    groups = client.get_all("UnitOfMeasurementGroups", params={
        "$select": "AbsEntry,BaseUoM,UoMGroupDefinitionCollection",
    })
    group_lines = {g.get("AbsEntry"): (g.get("UoMGroupDefinitionCollection") or []) for g in groups}
    group_base = {g.get("AbsEntry"): g.get("BaseUoM") for g in groups}
    return entry_to_code, group_lines, group_base


def resolve_item(sap_code):
    """The ERPNext item for a SAP ItemCode, or None.

    Items synced from here are named after their SAP code, so the docname
    usually IS the code — but an item that existed before the
    integration, or a site that names items by series, carries the code
    in item_code under a different docname. Checking only the docname
    reports a present item as missing, which reads as "sync the items"
    when syncing will never help.
    """
    code = (sap_code or "").strip()
    if not code:
        return None
    if frappe.db.exists("Item", code):
        return code
    return frappe.db.get_value("Item", {"item_code": code}, "name")


def _normalise(text):
    """Fold case and whitespace so 'Bakers  Flour ' == 'bakers flour'."""
    return " ".join((text or "").split()).casefold()


def _adoption_index(series_prefixes):
    """Series-named items indexed by normalised name and by barcode.

    Built once per run so a SAP item can find a pre-existing record for
    the same product and rename it, instead of creating a second item
    alongside it. Exact-name matching alone missed twins that differed
    only by case or spacing.
    """
    by_name, by_barcode = {}, {}
    if not series_prefixes:
        return by_name, by_barcode

    conditions = " OR ".join(["item.name LIKE %s"] * len(series_prefixes))
    values = tuple(p + "%" for p in series_prefixes)
    rows = frappe.db.sql(
        f"""
        SELECT item.name, item.item_name
        FROM `tabItem` item
        WHERE ({conditions})
          AND IFNULL(item.variant_of, '') = ''
        """,
        values, as_dict=True,
    )
    for row in rows:
        by_name.setdefault(_normalise(row.item_name), []).append(row.name)

    barcodes = frappe.db.sql(
        f"""
        SELECT barcode.parent AS name, barcode.barcode
        FROM `tabItem Barcode` barcode
        JOIN `tabItem` item ON item.name = barcode.parent
        WHERE ({conditions})
        """,
        values, as_dict=True,
    )
    for row in barcodes:
        code = (row.barcode or "").strip()
        if code:
            by_barcode.setdefault(code, []).append(row.name)
    return by_name, by_barcode


def _next_uoms_idx(item_code):
    return (frappe.db.sql(
        """SELECT COALESCE(MAX(idx), 0) FROM `tabUOM Conversion Detail`
           WHERE parent = %s AND parentfield = 'uoms'""", (item_code,)
    )[0][0] or 0) + 1


def _apply_uom_conversions(item_code, stock_uom, group_entry, inventory_uom_entry,
                           entry_to_code, group_lines, group_base):
    """Mirror a SAP UoM group onto the Item's UOM Conversion table.

    SAP group lines define '1 <alt> = BaseQuantity/AlternateQuantity <base>',
    but ERPNext's conversion_factor is expressed in the ITEM'S stock UoM.
    Since B1 9.0 an item's inventory UoM may be any member of the group —
    when it isn't the base, every factor is rebased by the inventory UoM's
    own factor so quantities convert correctly."""
    lines = group_lines.get(group_entry, [])
    base_entry = group_base.get(group_entry)

    # factor of the item's inventory (stock) UoM relative to the group base
    inv_factor = 1.0
    if inventory_uom_entry and base_entry and inventory_uom_entry != base_entry:
        inv_factor = 0.0
        for line in lines:
            if line.get("AlternateUoM") == inventory_uom_entry:
                alt_qty = flt(line.get("AlternateQuantity")) or 1
                inv_factor = flt(line.get("BaseQuantity")) / alt_qty
                break
        if inv_factor <= 0:
            # inventory UoM not resolvable inside its group — writing factors
            # here would corrupt every conversion, so skip and log
            frappe.log_error(
                f"Item {item_code}: SAP inventory UoM (entry {inventory_uom_entry}) not "
                f"found in UoM group {group_entry}; conversions skipped.",
                "SAP UOM sync")
            return 0

    changed = 0
    # ERPNext expects the stock UOM itself present with factor 1
    if not frappe.db.exists("UOM Conversion Detail",
                            {"parent": item_code, "parenttype": "Item", "uom": stock_uom}):
        frappe.get_doc({
            "doctype": "UOM Conversion Detail", "parenttype": "Item",
            "parentfield": "uoms", "parent": item_code, "idx": _next_uoms_idx(item_code),
            "uom": stock_uom, "conversion_factor": 1,
        }).insert(ignore_permissions=True)

    targets = []
    for line in lines:
        alt_code = entry_to_code.get(line.get("AlternateUoM"))
        alt_qty = flt(line.get("AlternateQuantity")) or 1
        base_factor = flt(line.get("BaseQuantity")) / alt_qty
        if alt_code and base_factor > 0:
            targets.append((alt_code, base_factor / inv_factor))
    # when the stock UoM is an alternate, the group's base UoM is itself a
    # sellable unit — include it, rebased
    if inv_factor != 1.0 and base_entry:
        base_code = entry_to_code.get(base_entry)
        if base_code:
            targets.append((base_code, 1.0 / inv_factor))

    for alt_code, factor in targets:
        uom_name = _ensure_uom(alt_code)
        if uom_name == stock_uom or factor <= 0:
            continue
        existing = frappe.db.get_value(
            "UOM Conversion Detail",
            {"parent": item_code, "parenttype": "Item", "uom": uom_name},
            ["name", "conversion_factor"], as_dict=True,
        )
        if existing:
            if abs(flt(existing.conversion_factor) - factor) > 1e-9:
                frappe.db.set_value("UOM Conversion Detail", existing.name,
                                    "conversion_factor", factor, update_modified=False)
                changed += 1
        else:
            frappe.get_doc({
                "doctype": "UOM Conversion Detail", "parenttype": "Item",
                "parentfield": "uoms", "parent": item_code, "idx": _next_uoms_idx(item_code),
                "uom": uom_name, "conversion_factor": factor,
            }).insert(ignore_permissions=True)
            changed += 1

    if changed:
        frappe.clear_document_cache("Item", item_code)
    return changed


# --------------------------------------------------------------- items
def sync_items():
    with single_flight("items", fresh=True) as lock:
        if not lock.acquired:
            return _("An item sync is already running — try again in a moment.")
        return _sync_items()


class _Barcodes:
    """The barcodes SAP has on its items. Only ever added: one that somebody
    put on an item here may be on the shelf already."""

    def __init__(self, wanted, entry_to_code):
        self.wanted, self.units, self.added, self.taken = wanted, entry_to_code, 0, []
        self.of, self.count = {}, {}
        for row in frappe.get_all("Item Barcode", fields=["barcode", "parent"]) if wanted else ():
            self.of[row.barcode] = row.parent
            self.count[row.parent] = self.count.get(row.parent, 0) + 1

    def add(self, item, row):
        if not self.wanted:
            return
        lines = row.get("ItemBarCodeCollection") or [{"BarCode": row.get("BarCode")}]
        for line in lines:
            barcode = (line.get("BarCode") or "").strip()
            holder = self.of.get(barcode)
            if not barcode or holder == item:
                continue
            if holder:
                # ERPNext has one item to a barcode. SAP does not mind two.
                self.taken.append(f"{barcode}: on {holder} and, in SAP, on {item}")
                continue
            self.count[item] = self.count.get(item, 0) + 1
            unit = self.units.get(line.get("UoMEntry"))
            frappe.get_doc({
                "doctype": "Item Barcode", "parenttype": "Item", "parentfield": "barcodes",
                "parent": item, "idx": self.count[item], "barcode": barcode,
                "uom": _ensure_uom(unit) if unit else None,
            }).insert(ignore_permissions=True)
            self.of[barcode] = item
            self.added += 1
            frappe.clear_document_cache("Item", item)


def _item_changes(row, current, name, group, all_kinds, follow_blocks):
    """What SAP says differently about an item that is here already."""
    changes = {}
    if current.item_name != name:
        changes["item_name"] = name
    # SAP is the master: whenever its group resolves, it wins —
    # but never re-home on a failed resolution (fallback)
    if group and current.item_group != group:
        changes["item_group"] = group
    if all_kinds:
        for field, prop in (("is_sales_item", "SalesItem"), ("is_purchase_item", "PurchaseItem")):
            if cint(current[field]) != _bool(row.get(prop)):
                changes[field] = int(_bool(row.get(prop)))
    if follow_blocks:
        from stock_addon.stock_addon.sap_integration.partners import is_blocked
        if is_blocked(row):
            if not cint(current.disabled):
                changes.update(disabled=1, custom_sap_blocked=1)
        elif cint(current.custom_sap_blocked):
            # Only what SAP blocked. One disabled by somebody here stays so.
            changes.update(disabled=0, custom_sap_blocked=0)
    return changes


def _sync_items():
    from stock_addon.stock_addon.sap_integration.partners import is_blocked

    settings = get_settings()
    client = SAPClient(settings)
    all_kinds = integration_enabled("sync_all_items")
    follow_blocks = integration_enabled("sync_blocked_items")
    with_barcodes = integration_enabled("sync_item_barcodes")

    # A fixed asset is an item too over there, and is not one here.
    filters = ["ItemType ne 'itFixedAssets'" if all_kinds else "SalesItem eq 'tYES'"]
    group_codes = [c.strip() for c in (settings.sap_item_group_codes or "").split(",") if c.strip()]
    if group_codes:
        group_filter = " or ".join(f"ItemsGroupCode eq {int(c)}" for c in group_codes)
        filters.append(f"({group_filter})")

    rows = client.get_all("Items", params={
        "$select": "ItemCode,ItemName,InventoryUOM,ManageBatchNumbers,ItemsGroupCode,Frozen,Valid,"
                   "FrozenFrom,FrozenTo,ValidFrom,ValidTo,SalesItem,PurchaseItem,InventoryItem,"
                   "UoMGroupEntry,InventoryUoMEntry,BarCode"
                   + (",ItemBarCodeCollection" if with_barcodes else ""),
        "$filter": " and ".join(filters),
    })

    # UoM groups — a failure here must not sink the item sync itself
    entry_to_code, group_lines, group_base = {}, {}, {}
    try:
        entry_to_code, group_lines, group_base = _uom_maps(client)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "SAP UoM groups fetch failed")

    # real SAP item groups (Number -> GroupName), mirrored 1:1 so items
    # keep exactly the grouping they have in SAP. Resolved ONCE per run —
    # a group that fails to create is logged once, not once per item.
    resolved_item_groups = {}
    try:
        for number, group_name in {
            g.get("Number"): g.get("GroupName")
            for g in client.get_all("ItemGroups", params={"$select": "Number,GroupName"})
        }.items():
            resolved_item_groups[number] = _ensure_tree_leaf(
                "Item Group", "item_group_name", "parent_item_group", group_name
            )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "SAP ItemGroups fetch failed")

    default_group = settings.default_item_group or _first_leaf("Item Group")
    # all codes in this SAP pull — guards the self-heal rename below from
    # ever touching a different SAP item that shares the same name
    sap_codes = {r.get("ItemCode") for r in rows if r.get("ItemCode")}
    # naming-series prefixes (e.g. "STO-ITEM-") — the self-heal only ever
    # renames items whose docname came from the series, i.e. actual
    # victims of the old autoname behaviour, never deliberately-coded items
    series_options = (frappe.get_meta("Item").get_field("naming_series").options or "") \
        if frappe.get_meta("Item").get_field("naming_series") else ""
    series_prefixes = [o.split(".")[0] for o in series_options.split("\n") if o.strip()] or ["STO-ITEM-"]
    adopt_by_name, adopt_by_barcode = _adoption_index(series_prefixes)
    created = updated = renamed = conversions = skipped = 0
    barcodes = _Barcodes(with_barcodes, entry_to_code)
    for row in rows:
        code = row.get("ItemCode")
        name = (row.get("ItemName") or code or "").strip()
        if not code:
            continue
        if follow_blocks:
            if is_blocked(row) and not frappe.db.exists("Item", code):
                continue
        elif row.get("Frozen") == "tYES" or row.get("Valid") == "tNO":
            continue
        stock_uom = _ensure_uom(row.get("InventoryUOM"))
        # the item's REAL SAP group, mirrored into ERPNext (fallback: default)
        resolved_group = resolved_item_groups.get(row.get("ItemsGroupCode"))
        item_group = resolved_group or default_group

        exists = frappe.db.exists("Item", code)
        if not exists:
            # Adopt a pre-existing record for this same product instead of
            # creating a twin beside it. Candidates are series-named items
            # (victims of the old autoname behaviour) matched by barcode
            # first, then by normalised name. A match is CLAIMED — popped
            # from the index — so two SAP items can never adopt the same
            # ERPNext record.
            barcode = (row.get("BarCode") or "").strip()
            candidates = adopt_by_barcode.pop(barcode, None) if barcode else None
            if not candidates:
                candidates = adopt_by_name.pop(_normalise(name), None)

            if candidates and len(candidates) == 1 and candidates[0] != code \
                    and candidates[0] not in sap_codes:
                try:
                    from frappe.model.rename_doc import rename_doc as _rename_doc
                    _rename_doc(doctype="Item", old=candidates[0], new=code,
                                ignore_permissions=True, show_alert=False,
                                rebuild_search=False)
                    renamed += 1
                except Exception:
                    frappe.log_error(frappe.get_traceback(),
                                     f"SAP item adopt-rename failed: {candidates[0]} -> {code}")
                exists = frappe.db.exists("Item", code)

        if exists:
            current = frappe.db.get_value(
                "Item", code, ["item_name", "item_group", "is_sales_item", "is_purchase_item", "disabled",
                               "custom_sap_blocked"], as_dict=True)
            changes = _item_changes(row, current, name, resolved_group, all_kinds, follow_blocks)
            if changes:
                frappe.db.set_value("Item", code, changes, update_modified=False)
                updated += 1
        else:
            # set_name pins the docname to the SAP code, bypassing
            # Item.autoname — so the site's "Item Naming By" setting can
            # never rename synced items again
            kept = row.get("InventoryItem") != "tNO"        # SAP keeps no stock of a service
            doc = frappe.get_doc({
                "doctype": "Item",
                "item_code": code,
                "item_name": name,
                "item_group": item_group,
                "stock_uom": stock_uom,
                "is_stock_item": int(kept),
                "has_batch_no": 1 if kept and _bool(row.get("ManageBatchNumbers")) else 0,
                "is_sales_item": int(_bool(row.get("SalesItem"))),
            })
            if all_kinds:
                doc.is_purchase_item = int(_bool(row.get("PurchaseItem")))
            # set_name pins the docname before autoname can run, so
            # doc.name == doc.item_code == the SAP code, always.
            # A concurrent run that created it a moment ago surfaces as a
            # duplicate here — treat that as "already synced", never as a
            # reason to abort the whole run or to write a second record.
            try:
                doc.insert(ignore_permissions=True, set_name=code)
                created += 1
            except frappe.DuplicateEntryError:
                frappe.db.rollback()
                skipped += 1
                continue
            except Exception:
                frappe.db.rollback()
                frappe.log_error(frappe.get_traceback(), f"SAP item sync failed for {code}")
                skipped += 1
                continue
        # auto-map the item's SAP UoM group (cartons/pieces etc.)
        if row.get("UoMGroupEntry") in group_lines:
            try:
                conversions += _apply_uom_conversions(
                    code, stock_uom, row["UoMGroupEntry"], row.get("InventoryUoMEntry"),
                    entry_to_code, group_lines, group_base
                )
            except Exception:
                frappe.log_error(frappe.get_traceback(), f"UOM conversion sync failed for {code}")
        barcodes.add(code, row)

    msg = _("Items synced from SAP: {0} created, {1} updated, {2} renamed to their SAP code, "
            "{3} UOM conversions mapped, {4} skipped, {5} scanned").format(
        created, updated, renamed, conversions, skipped, len(rows))
    if with_barcodes:
        msg += ", " + _("{0} barcodes added").format(barcodes.added)
    if barcodes.taken:
        msg += ". " + _("{0} barcodes left out, because ERPNext allows each on one item only: {1}").format(
            len(barcodes.taken), "; ".join(barcodes.taken[:10]))
    log_sap("Masters", "Success", "Items", message=msg)
    frappe.db.commit()
    return msg


# --------------------------------------------------------------- taxes
def _current_rate(lines):
    """The rate effective TODAY — not simply the last row, which may be a
    pre-loaded future rate change."""
    if not lines:
        return 0
    current = getdate(today())
    dated = []
    for line in lines:
        try:
            dated.append((getdate(line.get("Effectivefrom")), flt(line.get("Rate"))))
        except Exception:
            dated.append((current, flt(line.get("Rate"))))
    dated.sort(key=lambda pair: pair[0])
    effective = [rate for eff_date, rate in dated if eff_date <= current]
    return effective[-1] if effective else dated[0][1]


def sync_taxes():
    """Pull active SAP VAT groups into Settings → Tax Mapping. The back
    office links each code to an ERPNext Sales Taxes and Charges Template,
    or a Purchase one for the VAT on what is bought; invoice lines then
    carry the SAP VatGroup."""
    with single_flight("taxes", fresh=True) as lock:
        if not lock.acquired:
            return _("A tax sync is already running — try again in a moment.")
        return _sync_taxes()


def _sync_taxes():
    settings = frappe.get_doc("SAP Integration Settings")
    client = SAPClient(settings)
    params = {"$select": "Code,Name,Category,Inactive,VatGroups_Lines"}
    if all(direction(field) == OFF for field in ("purchase_orders", "goods_receipts", "supplier_invoices")):
        # The codes for what is bought are of no use then, and /Invoices
        # rejects them.
        params["$filter"] = "Category eq 'bovcOutputTax'"
    rows = client.get_all("VatGroups", params=params)

    existing = {m.sap_tax_code: m for m in (settings.tax_mappings or [])}
    added = refreshed = 0
    for row in rows:
        if row.get("Inactive") == "tYES":
            continue
        code = row.get("Code")
        if not code:
            continue
        rate = _current_rate(row.get("VatGroups_Lines") or [])
        if code in existing:
            m = existing[code]
            if m.tax_name != row.get("Name") or flt(m.rate) != rate:
                m.tax_name, m.rate, m.category = row.get("Name"), rate, row.get("Category")
                refreshed += 1
        else:
            settings.append("tax_mappings", {
                "sap_tax_code": code,
                "tax_name": row.get("Name"),
                "rate": rate,
                "category": row.get("Category"),
            })
            added += 1

    # Only when something changed: saving marks the settings as edited, and
    # whoever has them open is then refused their own save.
    if added or refreshed:
        settings.flags.ignore_permissions = True
        settings.save()
    msg = _("Tax codes synced from SAP: {0} added, {1} refreshed, {2} scanned").format(
        added, refreshed, len(rows))
    log_sap("Masters", "Success", "VatGroups", message=msg)
    frappe.db.commit()
    return msg


# ------------------------------------------- uniform customer codes
# SAP B1 OCRD.CardCode is nvarchar(15) and is the business partner's
# identity. ERPNext sites that name customers by Customer Name end up
# with IDs like "NDIBAIRIRA MARIA" — too long, with spaces — which SAP
# rejects outright. This gives every un-coded customer a uniform code
# (prefix + running number) and makes it the ERPNext ID as well, so the
# two systems address the same partner the same way.
SAP_CARDCODE_MAX = 15


def _next_code_number(prefix):
    """Continue the sequence from the highest existing <prefix><digits>.

    Leads and suppliers are scanned as well as customers. A lead keeps its CardCode
    when it converts — SAP changes the partner's type rather than making
    a new one — so a code issued to a lead is a code no customer may ever
    be given. Scanning only customers would hand the same code out twice
    and SAP would reject the conversion for a duplicate nothing here
    could explain.
    """
    highest = 0
    for doctype in ("Customer", "Supplier", "Lead"):
        if not frappe.get_meta(doctype).get_field("custom_sap_cardcode"):
            continue
        rows = frappe.db.sql(
            """
            SELECT custom_sap_cardcode FROM `tab{0}`
            WHERE custom_sap_cardcode LIKE %s
            """.format(doctype),
            (prefix + "%",),
        )
        for (code,) in rows:
            tail = (code or "")[len(prefix):]
            if tail.isdigit():
                highest = max(highest, int(tail))
    return highest + 1


@frappe.whitelist()
def assign_customer_codes(limit=500):
    """Assign a uniform SAP CardCode to every customer that lacks one,
    and rename the customer to it. Idempotent — customers that already
    have a code are skipped."""
    frappe.only_for(("System Manager", "Administrator"))

    settings = get_settings()
    prefix = ((settings.get("customer_code_prefix") or "C").strip().upper())
    if not prefix.isalnum():
        frappe.throw(_("Customer Code Prefix must be letters/numbers only."))

    names = frappe.get_all(
        "Customer",
        or_filters=[
            ["custom_sap_cardcode", "is", "not set"],
            ["custom_sap_cardcode", "=", ""],
        ],
        pluck="name",
        limit=int(limit),
        order_by="creation asc",
    )

    number = _next_code_number(prefix)
    assigned = failed = 0
    for name in names:
        # find the next free code (a manual entry may already hold one)
        code = f"{prefix}{number:05d}"
        while frappe.db.exists("Customer", code) or frappe.db.exists(
            "Customer", {"custom_sap_cardcode": code}
        ):
            number += 1
            code = f"{prefix}{number:05d}"
        if len(code) > SAP_CARDCODE_MAX:
            frappe.throw(
                _("Generated code {0} exceeds SAP's {1}-character CardCode limit — use a shorter prefix.")
                .format(code, SAP_CARDCODE_MAX)
            )

        try:
            frappe.db.set_value("Customer", name, "custom_sap_cardcode", code,
                                update_modified=False)
            if name != code:
                from frappe.model.rename_doc import rename_doc as _rename_doc
                _rename_doc(doctype="Customer", old=name, new=code,
                            ignore_permissions=True, show_alert=False,
                            rebuild_search=False)
            assigned += 1
            number += 1
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(frappe.get_traceback(),
                             f"SAP customer code assignment failed for {name}")
            failed += 1

    msg = _("Customer codes assigned: {0} coded, {1} failed ({2} scanned)").format(
        assigned, failed, len(names))
    log_sap("Masters", "Failed" if failed else "Success", "assign_customer_codes", message=msg)
    return msg


# ---------------------------------------------------------- currencies
def sync_currencies():
    """Pull SAP currencies and make sure each exists and is enabled in
    ERPNext, so customer currencies from SAP always resolve."""
    with single_flight("currencies", fresh=True) as lock:
        if not lock.acquired:
            return _("A currency sync is already running — try again in a moment.")
        return _sync_currencies()


def _sync_currencies():
    client = SAPClient()
    rows = client.get_all("Currencies", params={"$select": "Code,Name"})
    enabled = created = 0
    for row in rows:
        code = (row.get("Code") or "").strip()
        if not code or len(code) > 5 or code == "##":
            continue
        if frappe.db.exists("Currency", code):
            if not frappe.db.get_value("Currency", code, "enabled"):
                frappe.db.set_value("Currency", code, "enabled", 1, update_modified=False)
                enabled += 1
        else:
            frappe.get_doc({
                "doctype": "Currency",
                "currency_name": code,
                "enabled": 1,
            }).insert(ignore_permissions=True)
            created += 1
    msg = _("Currencies synced from SAP: {0} created, {1} enabled, {2} scanned").format(
        created, enabled, len(rows))
    log_sap("Masters", "Success", "Currencies", message=msg)
    frappe.db.commit()
    return msg


# ------------------------------------------------------- sales persons
def sync_sales_persons(client=None):
    """Returns {SalesEmployeeCode: ERPNext Sales Person name}.

    Existing records win. A route is set up here once — WAKISO-ROUTE with
    its van warehouse, serving warehouse, cash account, route names and
    employee link — and creating a second Sales Person from SAP's own
    spelling of the name would leave two records for one rep, only one of
    which the app can use. So a SAP employee is matched to what is already
    here: first on the SAP code stamped on the record, then on the name
    (case and spacing folded), and a new record only when neither finds
    anything.

    A match by name stamps the code onto the record, so the link survives
    somebody renaming the rep on either side.
    """
    client = client or SAPClient()
    rows = client.get_all("SalesPersons", params={
        "$select": "SalesEmployeeCode,SalesEmployeeName,Active",
    })
    root = _root_group("Sales Person", "parent_sales_person")

    # The code field arrives with the fixtures; a sync running before they
    # are applied must fall back to matching on the name rather than
    # blowing up on an unknown column.
    has_code = bool(frappe.get_meta("Sales Person").get_field("custom_sap_sales_employee_code"))

    fields = ["name", "sales_person_name"]
    if has_code:
        fields.append("custom_sap_sales_employee_code")
    known = frappe.get_all("Sales Person", fields=fields)

    by_code = {
        str(r.get("custom_sap_sales_employee_code")).strip(): r.name
        for r in known
        if (r.get("custom_sap_sales_employee_code") or "").strip()
    }
    by_name = {}
    for r in known:
        for candidate in (r.sales_person_name, r.name):
            key = _normalise(candidate)
            if key:
                by_name.setdefault(key, r.name)

    mapping = {}
    for row in rows:
        code = row.get("SalesEmployeeCode")
        name = (row.get("SalesEmployeeName") or "").strip()
        if not name or code in (None, -1):  # -1 = "No Sales Employee"
            continue

        existing = by_code.get(str(code).strip()) or by_name.get(_normalise(name))
        if existing:
            if not (frappe.db.get_value("Sales Person", existing,
                                        "custom_sap_sales_employee_code") or "").strip():
                frappe.db.set_value("Sales Person", existing,
                                    "custom_sap_sales_employee_code", str(code),
                                    update_modified=False)
            mapping[code] = existing
            continue

        doc = frappe.get_doc({
            "doctype": "Sales Person",
            "sales_person_name": name,
            "parent_sales_person": root,
            "is_group": 0,
            "enabled": 1 if row.get("Active") in (None, "tYES") else 0,
            "custom_sap_sales_employee_code": str(code),
        })
        # don't auto-provision a cost center/warehouse per synced rep
        doc.flags.skip_auto_provision = True
        doc.insert(ignore_permissions=True)
        by_code[str(code)] = doc.name
        by_name.setdefault(_normalise(name), doc.name)
        mapping[code] = doc.name

    return mapping


def _set_customer_sales_team(customer, sales_person):
    """Point a customer's Sales Team at one rep, at 100%.

    This is the field that matters. custom_sap_salesperson records SAP's
    answer but nothing reads it: the Sales Pro app filters customers with
    ['sales_team.sales_person', '=', <rep>], the Customers tab on Sales
    Person reads the same table, and a Sales Order picks its sales team up
    from there too. Writing only the custom field left every one of them
    blank.

    Written as child rows rather than through a document save because this
    runs for every customer on an hourly sync — a save would re-validate
    and re-version each one. SAP owns the whole table here (one rep, at
    100%), so there is nothing a save would add. ERPNext requires the
    percentages to total exactly 100, which one row at 100 satisfies.

    Returns 1 when something changed.
    """
    rows = frappe.get_all(
        "Sales Team",
        filters={"parenttype": "Customer", "parent": customer},
        fields=["name", "sales_person", "allocated_percentage"],
    )
    if (len(rows) == 1 and rows[0].sales_person == sales_person
            and flt(rows[0].allocated_percentage) == 100):
        return 0

    frappe.db.delete("Sales Team", {"parenttype": "Customer", "parent": customer})
    frappe.get_doc({
        "doctype": "Sales Team",
        "parenttype": "Customer",
        "parent": customer,
        "parentfield": "sales_team",
        "sales_person": sales_person,
        "allocated_percentage": 100,
        "idx": 1,
    }).insert(ignore_permissions=True)
    return 1


# ---------------------------------------------- customers and suppliers
def sync_customers():
    """Every customer in SAP. What the interval runs is partners.tick."""
    from stock_addon.stock_addon.sap_integration.partners import sync
    return sync("Customer")


def sync_suppliers():
    from stock_addon.stock_addon.sap_integration.partners import sync
    return sync("Supplier")


# ----------------------------------------------------------- scheduler
# Each master, the switch that enables it, the field holding its interval
# in minutes, and what that interval is when nobody has set one.
#
# Separate intervals because the cost is wildly different: currencies and
# tax codes are a handful of rows, while items sweeps every sales item
# with its UoM groups and pricing walks every item's price on every list.
# One shared interval would either hammer SAP with the expensive ones or
# hold back the cheap ones for no reason.
MASTER_JOBS = (
    ("items",      "sync_items",      "sync_interval_items",      5),
    ("customers",  "sync_customers",  "sync_interval_customers",  5),
    ("suppliers",  "sync_suppliers",  "sync_interval_suppliers",  5),
    ("taxes",      "sync_taxes",      "sync_interval_taxes",      5),
    ("currencies", "sync_currencies", "sync_interval_currencies", 5),
    ("pricing",    "sync_pricing",    "sync_interval_pricing",    5),
    # These have no interval to set: they change rarely, or cost too much to ask.
    ("accounts",       "sync_chart_of_accounts", "", 60),
    ("cost_centres",   "sync_cost_centres",      "", 60),
    ("exchange_rates", "sync_exchange_rates",    "", 15),
    ("bills",          "bills_of_materials",     "", 60),
    ("assets",         "sync_fixed_assets",      "", 1440),
)

DEFAULT_MASTER_INTERVAL = 5


def _master_runner(key):
    if key == "pricing":
        from stock_addon.stock_addon.sap_integration.pricing import sync_pricing
        return sync_pricing
    if key in ("customers", "suppliers"):
        from stock_addon.stock_addon.sap_integration.partners import tick
        return lambda: tick("Customer" if key == "customers" else "Supplier")
    if key == "bills":
        from stock_addon.stock_addon.sap_integration.production import read_bills
        return read_bills
    from stock_addon.stock_addon.sap_integration import accounts
    return {
        "items": sync_items,
        "taxes": sync_taxes,
        "currencies": sync_currencies,
        "accounts": accounts.sync_chart_of_accounts,
        "cost_centres": accounts.sync_cost_centres,
        "exchange_rates": accounts.sync_exchange_rates,
        "assets": accounts.sync_fixed_assets,
    }[key]


def _interval_minutes(settings, fieldname, default):
    """Blank or zero means the default.

    A DocType default never reaches a Single that already exists, so an
    unset field reads as 0 — which must mean "the default", not "run
    every tick".
    """
    minutes = cint(settings.get(fieldname)) if fieldname else 0
    return minutes if minutes > 0 else default


def _due(key, minutes):
    """Is this master due, and claim it if so.

    The cache entry IS the timer: it is written with the interval as its
    lifetime, so while it exists the master is not due. Claimed before
    running rather than after, so a slow sweep cannot be started again by
    the next tick — the interval measures start to start.
    """
    marker = f"sap_master_due:{key}"
    if frappe.cache().get_value(marker):
        return False
    frappe.cache().set_value(marker, 1, expires_in_sec=max(1, minutes) * 60)
    return True


def scheduled_masters_sync():
    """Per-minute tick. Each master runs on its own interval.

    Deliberately NOT part of realtime_sync.tick: that one sleeps through
    its minute polling, and a master sweep taking longer than a moment
    would stall van transfers behind it. This job instead does nothing at
    all on most ticks — a handful of cache reads — and only occupies a
    worker on the minutes something is actually due.
    """
    if not integration_enabled("auto_sync_masters"):
        return

    settings = get_settings()
    for key, flag, field, default in MASTER_JOBS:
        # A switch, or which way something goes.
        if not cint(settings.get(flag)) and settings.get(flag) not in (FROM_SAP, BOTH):
            continue
        if not _due(key, _interval_minutes(settings, field, default)):
            continue
        try:
            _master_runner(key)()
        except Exception:
            # One master failing must not stop the others — they are
            # independent syncs that happen to share a tick.
            frappe.log_error(frappe.get_traceback(), f"SAP scheduled sync: {key}")
            log_sap("Masters", "Failed", key, message=frappe.get_traceback()[-2000:])
