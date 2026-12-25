# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Making things, both ways.

    in SAP                                  here
    /ProductTrees                           BOM
    /ProductionOrders                       Work Order
    /InventoryGenExits   for an order       Stock Entry, Material Consumption for Manufacture
    /InventoryGenEntries for an order       Stock Entry, Manufacture

SAP has one bill of materials for an item, under the item's own code, and it is
changed in place. Here a new BOM takes the place of the one before, which stays
for whatever is still being made with it. The BOM that carries SAP's number is
the last one the two agreed on: by that one it can be told which side has
changed since.

A production order is copied when it is released. Until then it is a plan, and
SAP's people still change it.

The entry that finishes goods here also takes out their materials. In SAP those
are two documents. SAP can take the materials out by itself when the goods come
in ("backflush"); for an order that is worked on here that is switched off, or
they would be taken out twice.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    SAPUnsure,
    log_left_out,
    log_sap,
    note_pushed,
    odata_text,
    origin_reference,
    origin_text,
    pushed_from_here,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.directions import from_sap, not_sent, to_sap
from stock_addon.stock_addon.sap_integration.document_pull import CLOSED_WITHIN, once_every
from stock_addon.stock_addon.sap_integration.lookups import (
    company,
    item_for,
    too_old,
    warehouse_for,
)
from stock_addon.stock_addon.sap_integration.pulling import (
    POSITIONS,
    Followed,
    Skip,
    Source,
    Stream,
    enter,
    import_one,
    register_followed,
    register_stream,
)
from stock_addon.stock_addon.sap_integration.sending import (
    CHECK,
    FAILED,
    PENDING,
    SYNCED,
    Flow,
    goes_first,
    in_sap,
    is_in_sap,
    queue_send,
    register,
)
from stock_addon.stock_addon.sap_integration.stock_moves import (
    BESIDES,
    ISSUES,
    PRODUCTION_ORDER,
    RECEIPTS,
    _by_comments,
    _with_dates,
    add_goods,
    build_transfer,
    goods_line,
    moves_in_sap,
    new_entry,
    put_movements,
    refuse_goods,
    save_entry,
    undo_movements,
    undo_transfer,
)
from stock_addon.stock_addon.sap_integration.stock_pull import (
    ISSUE,
    RECEIPT,
    _transfer_entity,
)
from stock_addon.stock_addon.sap_integration.transactions import (
    _assert_items_in_sap,
    _batch_numbers_for_row,
    _costing_codes,
    _need_in_sap,
    _sap_date,
    _sap_items,
    _sap_warehouse,
    _wh_map,
)

TREES, ORDERS = "ProductTrees", "ProductionOrders"
RECIPE = "iProductionTree"              # a TreeType. The others are sets of goods that are sold together
PLANNED, RELEASED, CLOSED, CANCELLED = "boposPlanned", "boposReleased", "boposClosed", "boposCancelled"
STANDARD, SPECIAL, TAKING_APART = "bopotStandard", "bopotSpecial", "bopotDisassembly"
BY_HAND, BY_ITSELF = "im_Manual", "im_Backflush"
CONSUMPTION, MANUFACTURE = "Material Consumption for Manufacture", "Manufacture"
TO_THE_FLOOR, DISASSEMBLE = "Material Transfer for Manufacture", "Disassemble"

READ_METHOD = "stock_addon.stock_addon.sap_integration.production.sync_bills_of_materials"
RELEASED_WITHIN = 14                    # days back a release is noticed


# --------------------------------------------------------- what goes into it
def _parts(lines, quantity):
    """The materials among the lines of a bill or an order of SAP's. There can
    also be machine hours, remarks, and by-products: those are less than none."""
    return [line for line in lines or []
            if line.get("ItemType") in (None, "", "pit_Item") and flt(line.get(quantity)) > 0]


def _recipe(made, parts):
    """{item: (how much of it goes into one, the warehouses of SAP's it comes
    from)}, of [(item, quantity in its stock unit, warehouse)]."""
    recipe = {}
    for item, quantity, warehouse in parts:
        amount, stores = recipe.get(item, (0, frozenset()))
        recipe[item] = (amount + flt(quantity) / made, stores | ({warehouse} if warehouse else frozenset()))
    return recipe


def _recipe_here(quantity, rows, mapped):
    return _recipe(flt(quantity) or 1, (
        (row.item_code, flt(row.stock_qty) or flt(row.qty) * (flt(row.conversion_factor) or 1),
         mapped.get(row.source_warehouse)) for row in rows))


def _recipe_there(tree):
    from stock_addon.stock_addon.sap_integration.masters import resolve_item
    return _recipe(_made(tree), (
        (resolve_item(line.get("ItemCode")) or line.get("ItemCode"), line.get("Quantity"),
         line.get("Warehouse") if warehouse_for(line.get("Warehouse")) else None)
        for line in _parts(tree.get("ProductTreeLines"), "Quantity")))


def _made(tree):
    return flt(tree.get("Quantity")) or 1


def _same(one, other, made=1):
    """Whether two recipes come to the same. SAP keeps six decimals of what goes
    into `made` of it. A warehouse counts where both of them name one."""
    return one.keys() == other.keys() and all(
        abs(one[item][0] - other[item][0]) * made <= 1e-6 + 1e-5 * made * max(one[item][0], other[item][0])
        and (not one[item][1] or not other[item][1] or one[item][1] == other[item][1])
        for item in one)


def _in_words(recipe):
    return ", ".join(f"{amount:g} x {item}" for item, (amount, _stores) in recipe.items())


# ------------------------------------------------- bills of materials: coming in
def read_bills():
    """The scheduled reading. Making the first few hundred takes longer than
    that worker has."""
    frappe.enqueue(READ_METHOD, queue="long", timeout=3600)


def read_bills_now():
    """The button."""
    if not from_sap("bills_of_materials"):
        return _("'Bills of Materials' in SAP Integration Settings does not bring anything from SAP.")
    frappe.enqueue(READ_METHOD, queue="long", timeout=3600, tell=frappe.session.user)
    return _("SAP's bills of materials are being read. A message says so when it is done, and the SAP "
             "Integration Log has the result.")


def sync_bills_of_materials(tell=None):
    """Bring the BOMs here in step with SAP's. Returns a sentence."""
    with single_flight("bills_of_materials", seconds=1800, fresh=True) as lock:
        if not lock.acquired:
            message = _("The bills of materials are being read already — try again in a moment.")
        else:
            message = _read_bills(lock)
    if tell:
        frappe.publish_realtime("msgprint", message, user=tell)
    return message


def _read_bills(lock):
    trees = _parts_first(SAPClient().get_all(TREES, params={
        "$select": "TreeCode,TreeType,Quantity,Warehouse,ProductTreeLines",
        "$filter": f"TreeType eq '{RECIPE}'"}))
    bills, counts, problems = _Bills(), {"made": 0, "changed": 0, "tied": 0}, []
    for done, tree in enumerate(trees):
        if done % 50 == 0:
            lock.extend()
        frappe.db.savepoint("sap_bill")
        try:
            outcome = bills.settle(tree)
        except Exception as e:
            frappe.db.rollback(save_point="sap_bill")
            frappe.clear_messages()
            problems.append(f"{tree.get('TreeCode')}: {str(e)[:400] or type(e).__name__}")
            continue
        if outcome:
            counts[outcome] += 1
            # One at a time: a worker that dies keeps what it had done.
            frappe.db.commit()
    message = _("Bills of materials synced from SAP: {made} made, {changed} changed, {tied} tied to one already "
                "here, {scanned} scanned").format(scanned=len(trees), **counts)
    message += log_left_out(TREES, problems)
    if any(counts.values()):
        log_sap("Masters", "Success", TREES, message=message)
    frappe.db.commit()
    return message


def _parts_first(trees):
    """A part that is made here as well needs its own bill before the bill of
    what it goes into."""
    by_code, ordered, met = {tree.get("TreeCode"): tree for tree in trees}, [], set()

    def visit(code):
        if code in met or code not in by_code:
            return
        met.add(code)
        for line in _parts(by_code[code].get("ProductTreeLines"), "Quantity"):
            visit(line.get("ItemCode"))
        ordered.append(by_code[code])

    for code in by_code:
        visit(code)
    return ordered


class _Bills:
    """The BOMs that are here, item by item, the newest first."""

    def __init__(self):
        mapped, rows = _wh_map(), {}
        for row in frappe.get_all(
                "BOM Item", filters={"parenttype": "BOM", "docstatus": (">", 0)}, order_by="idx asc",
                fields=["parent", "item_code", "qty", "stock_qty", "conversion_factor", "source_warehouse"]):
            rows.setdefault(row.parent, []).append(row)
        self.of = {}
        for bom in frappe.get_all(
                "BOM", filters={"company": company(), "docstatus": (">", 0)}, order_by="creation desc",
                fields=["name", "item", "quantity", "is_default", "is_active", "custom_sap_docentry",
                        "custom_sap_sync_status"]):
            bom.recipe = _recipe_here(bom.quantity, rows.get(bom.name, ()), mapped)
            self.of.setdefault(bom.item, []).append(bom)

    def settle(self, tree):
        """Bring one item's BOM in step with SAP's. Says what was done, or "" """
        code, there, made = tree["TreeCode"].strip(), _recipe_there(tree), _made(tree)
        item = item_for(code)
        if not there:
            return ""                           # nothing on it that a BOM here can hold
        ours = self.of.get(item, [])
        current = next((bom for bom in ours if cint(bom.is_default) and cint(bom.is_active)), None)
        if current and _same(current.recipe, there, made):
            if current.custom_sap_docentry == code and current.custom_sap_sync_status == SYNCED:
                return ""
            _stamp(current.name, code)
            _only_one(item, current.name)
            return "tied"
        if any(bom.custom_sap_docentry == code and _same(bom.recipe, there, made) for bom in ours):
            # SAP's is what it was. The one here has changed: it goes there by
            # itself, where that is switched on.
            return ""

        # It was changed in SAP. Where both were, SAP's counts.
        earlier = next((bom for bom in ours if cint(bom.is_active) and _same(bom.recipe, there, made)), None)
        if earlier:
            name = earlier.name
            _stamp(name, code)
            doc = frappe.get_doc("BOM", name)
            doc.is_default = 1
            doc.flags.ignore_permissions = True
            doc.save(ignore_permissions=True)
        else:
            name = _make_bom(item, made, [
                (item_for(line["ItemCode"]), flt(line["Quantity"]), warehouse_for(line.get("Warehouse")))
                for line in _parts(tree["ProductTreeLines"], "Quantity")],
                code=code, store=warehouse_for(tree.get("Warehouse")))
            besides = _no_place_for(tree)
            if besides:
                log_sap("Masters", "Warning", TREES, "BOM", name, code, _(
                    "{0} is made of the materials only. SAP's bill also has {1}").format(name, ", ".join(besides)))
        _only_one(item, name)
        _in_place_of([bom.name for bom in ours if bom.name != name], name)
        return "changed" if ours else "made"


def _stamp(name, code):
    frappe.db.set_value("BOM", name, {
        "custom_sap_docentry": code, "custom_sap_docnum": code, "custom_sap_sync_status": SYNCED,
    }, update_modified=False)


def _only_one(item, name):
    """This is the one SAP has. The item's other BOMs are not in SAP any more,
    nor on their way there."""
    for other in frappe.get_all("BOM", pluck="name", filters={
            "item": item, "name": ("!=", name), "custom_sap_sync_status": ("is", "set")}):
        frappe.db.set_value("BOM", other, {
            "custom_sap_docentry": None, "custom_sap_docnum": None, "custom_sap_sync_status": None,
        }, update_modified=False)


def _in_place_of(old, new):
    """SAP's bills name a part, and mean the bill it has today. Those here name
    the very BOM: ERPNext's own tool puts the new one there."""
    for name in old:
        if frappe.db.exists("BOM Item", {"bom_no": name, "docstatus": 1, "parenttype": "BOM"}):
            log = frappe.get_doc({"doctype": "BOM Update Log", "update_type": "Replace BOM",
                                  "current_bom": name, "new_bom": new})
            log.flags.ignore_permissions = True
            log.submit()


def _make_bom(item, quantity, parts, code=None, store=None):
    """A BOM that says what SAP says. `parts` is [(item, quantity in its stock
    unit, warehouse)]. Without a `code` it is for one order only, and SAP has no
    bill like it."""
    firm = company()
    doc = frappe.new_doc("BOM")
    doc.update({
        "item": item, "quantity": quantity, "company": firm, "conversion_rate": 1,
        "currency": frappe.get_cached_value("Company", firm, "default_currency"),
        "is_active": 1, "is_default": 1, "with_operations": 0,
        "custom_from_sap": 1, "custom_sap_sync_status": SYNCED,
        "custom_sap_docentry": code, "custom_sap_docnum": code,
    })
    if store and doc.meta.has_field("default_target_warehouse"):
        doc.default_target_warehouse = store
    for part, amount, warehouse in parts:
        unit = frappe.get_cached_value("Item", part, "stock_uom")
        doc.append("items", {"item_code": part, "qty": amount, "uom": unit, "stock_uom": unit,
                             "conversion_factor": 1, "source_warehouse": warehouse})
    enter(doc)
    return doc.name


def _no_place_for(tree):
    """What is on a bill of SAP's besides materials."""
    besides = []
    for line in tree.get("ProductTreeLines") or []:
        what, quantity = line.get("ItemCode"), flt(line.get("Quantity"))
        if line.get("ItemType") == "pit_Resource":
            besides.append(_("{0} of the resource {1}").format(f"{quantity:g}", what))
        elif quantity < 0:
            besides.append(_("{0} of the by-product {1}").format(f"{-quantity:g}", what))
        elif flt(line.get("AdditionalQuantity")):
            besides.append(_("{0} of {1} for every order, however much is made").format(
                f"{flt(line['AdditionalQuantity']):g}", what))
    return besides


# --------------------------------------------------- bills of materials: going out
def on_bom_changed(doc, method=None):
    """on_update_after_submit. SAP has one bill for an item: the one that is the
    default here. Making another one the default changes it there."""
    if not (doc.has_value_changed("is_default") or doc.has_value_changed("is_active")):
        return
    if cint(doc.is_default) and cint(doc.is_active) and in_sap(doc):
        _only_one(doc.item, doc.name)           # back to what SAP has
    queue_send(doc)


def _put_tree(doc, afresh=False):
    client, code, mapped = SAPClient(), doc.item, _wh_map()
    parts = doc.get("items")
    _need_in_sap([code, *(row.item_code for row in parts)])
    ours, tree = _recipe_here(doc.quantity, parts, mapped), client.get_one(TREES, code)
    if not tree:
        store = mapped.get(doc.get("default_target_warehouse"))
        client.post(TREES, {
            "TreeCode": code, "TreeType": RECIPE, "Quantity": flt(doc.quantity),
            **({"Warehouse": store} if store else {}),
            "ProductTreeLines": _tree_lines(doc, {}, mapped)})
    elif tree.get("TreeType") != RECIPE:
        raise SAPError(f"SAP already has a bill of materials for {code}, and it is not one for making it "
                       f"({tree.get('TreeType')}). An item has one only: remove that one in SAP first.")
    elif not _same(ours, _recipe_there(tree), _made(tree)):
        _refuse_to_overwrite(tree, code, mapped)
        client.patch(TREES, code, {
            "Quantity": flt(doc.quantity), "ProductTreeLines": _tree_lines(doc, tree, mapped)}, replace_lists=True)
    _only_one(code, doc.name)
    return code, code


def _refuse_to_overwrite(tree, code, mapped):
    """Where SAP's bill is not the one the two agreed on last, somebody changed
    it over there, and nobody here has seen that yet."""
    there = _recipe_there(tree)
    agreed = [frappe.get_doc("BOM", name) for name in frappe.get_all(
        "BOM", filters={"item": code, "custom_sap_docentry": code}, pluck="name")]
    if not there or any(_same(_recipe_here(bom.quantity, bom.get("items"), mapped), there, _made(tree)) for bom in agreed):
        return
    if from_sap("bills_of_materials"):
        raise SAPError(
            f"SAP's bill of materials for {code} was changed there as well, to {_in_words(there)} for one. SAP's "
            "counts: it becomes the default BOM here with the next 'Sync Bills of Materials'. Make this one the "
            "default again after that, if it should take the place of SAP's.")
    log_sap("Push", "Warning", TREES, sap_docentry=code, message=(
        f"SAP had another bill of materials for {code}: {_in_words(there)} for one. The one from here has taken "
        "its place."))


def _tree_lines(doc, tree, mapped):
    """The lines of SAP's bill, with what is on the BOM. What SAP knows of a part
    besides how much of it, and whatever else is on its bill, stays as it is."""
    there, scale = {}, flt(doc.quantity) / _made(tree)
    lines = tree.get("ProductTreeLines") or []
    for line in _parts(lines, "Quantity"):
        there.setdefault(line.get("ItemCode"), []).append(line)
    methods = None
    kept = []
    for row in doc.get("items"):
        known = there.get(row.item_code)
        line = dict(known.pop(0)) if known else {"ItemCode": row.item_code}
        line["Quantity"] = flt(flt(row.stock_qty) or flt(row.qty) * (flt(row.conversion_factor) or 1), 6)
        if mapped.get(row.source_warehouse):
            line["Warehouse"] = mapped[row.source_warehouse]
        if not line.get("IssueMethod"):
            methods = _issue_methods(doc) if methods is None else methods
            line["IssueMethod"] = methods.get(row.item_code)
        kept.append(line)
    parts = _parts(lines, "Quantity")
    for line in lines:
        if line not in parts:
            kept.append(dict(line, Quantity=flt(flt(line.get("Quantity")) * scale, 6)))
    return [{key: value for key, value in line.items() if value is not None} for line in kept]


def _issue_methods(doc):
    """{ItemCode: how SAP takes it out of stock}. By hand, where that is entered
    here: SAP would do it a second time when the goods come in."""
    codes = [row.item_code for row in doc.get("items")]
    if to_sap("production_entries"):
        return dict.fromkeys(codes, BY_HAND)
    try:
        return {code: item.get("IssueMethod") for code, item in _sap_items(codes, "IssueMethod").items()}
    except SAPError as e:
        if not e.refused:
            raise
        return {}                               # not to be had there: then SAP decides


register(Flow(
    doctype="BOM",
    label="Bill of Materials",
    endpoint=lambda doc: TREES,
    build=None,
    filters={"docstatus": 1, "is_default": 1, "is_active": 1},
    automatic=lambda doc: to_sap("bills_of_materials"),
    blocked=lambda doc: not_sent("bills_of_materials"),
    key="TreeCode",
    number="TreeCode",
    put=_put_tree,
    # The next BOM of the item takes its place in SAP. Until there is one,
    # SAP's stays: whatever is made with it over there is not affected.
    cancels=False,
))


# --------------------------------------------------- production orders: coming in
ORDER = Source(ORDERS, "AbsoluteEntry", "DocumentNumber")


def import_order(row):
    """One of SAP's production orders as a submitted Work Order."""
    status = row.get("ProductionOrderStatus")
    if status == PLANNED:
        raise Skip(_("not released yet"))
    if status == CLOSED:
        raise Skip(_("finished with in SAP"))
    if too_old(row, "PostingDate"):
        raise Skip(_("older than the Pull Documents From date"))
    return "Work Order", _enter_order(row)


def _enter_order(row):
    entry, origin = cint(row.get("AbsoluteEntry")), origin_reference(row.get("Remarks"))
    if frappe.db.exists("Work Order", {"custom_sap_docentry": str(entry)}):
        raise Skip(_("already here"))
    if origin and frappe.db.exists("Work Order", origin):
        raise Skip(_("originated in ERPNext"))
    if pushed_from_here(ORDERS, entry, origin):
        raise Skip(_("sent from here a moment ago"))
    if row.get("ProductionOrderStatus") == CANCELLED:
        raise Skip(_("cancelled in SAP"))
    if row.get("ProductionOrderType") == TAKING_APART:
        raise Skip(_("for taking something apart"))
    store = warehouse_for(row.get("Warehouse"))
    if not store:
        raise Skip(_("not in a warehouse kept here"))

    item, quantity = item_for(row.get("ItemNo")), flt(row.get("PlannedQuantity"))
    needs = {}
    for line in _parts(row.get("ProductionOrderLines"), "PlannedQuantity"):
        part = item_for(line.get("ItemNo"))
        # ERPNext counts what is used by the item, not by the row.
        need = needs.setdefault(part, frappe._dict(quantity=0, warehouse=warehouse_for(line.get("Warehouse"))))
        need.quantity += flt(line.get("PlannedQuantity"))

    started = str(row.get("StartDate") or row.get("PostingDate") or nowdate())[:10]
    order = frappe.new_doc("Work Order")
    order.update({
        "production_item": item, "qty": quantity, "company": company(),
        "stock_uom": frappe.get_cached_value("Item", item, "stock_uom"),
        "bom_no": _bom_for(item, quantity, needs),
        "fg_warehouse": store,
        # What SAP takes out goes straight into the goods. And what it is made
        # of is on SAP's order: nothing is to be looked up behind the parts.
        "skip_transfer": 1, "from_wip_warehouse": 0, "use_multi_level_bom": 0,
        "planned_start_date": started,
        "expected_delivery_date": str(row.get("DueDate") or started)[:10],
        "custom_from_sap": 1, "custom_sap_sync_status": SYNCED,
        "custom_sap_docentry": str(entry), "custom_sap_docnum": str(row.get("DocumentNumber") or ""),
    })
    for part, need in needs.items():
        known = frappe.get_cached_value(
            "Item", part, ["item_name", "description", "stock_uom", "include_item_in_manufacturing"], as_dict=True)
        order.append("required_items", {
            "item_code": part, "required_qty": need.quantity, "source_warehouse": need.warehouse,
            "item_name": known.item_name, "description": known.description, "stock_uom": known.stock_uom,
            "include_item_in_manufacturing": known.include_item_in_manufacturing})
    enter(order)
    return order.name


def _bom_for(item, quantity, needs):
    """ERPNext makes nothing without a BOM. The materials of the order are SAP's
    whatever this one says."""
    found = (frappe.db.get_value("BOM", {"item": item, "docstatus": 1, "is_active": 1, "is_default": 1}, "name")
             or frappe.db.get_value("BOM", {"item": item, "docstatus": 1, "is_active": 1}, "name"))
    if found:
        return found
    # Work on goods that are not right yet: they go into it themselves. A BOM
    # cannot say that.
    parts = [(part, need.quantity, need.warehouse) for part, need in needs.items() if part != item]
    if not parts:
        raise ValueError(f"SAP's production order names no materials, and there is no BOM for {item} here")
    return _make_bom(item, quantity, parts)


def take_released():
    """Orders released after the poll had been past them. Returns how many came
    in. A planned order is left alone, and releasing it changes nothing the
    poll would see."""
    began = frappe.db.get_value(POSITIONS, ORDERS, "creation")
    if not began:
        return 0
    start = max(getdate(began), getdate(add_days(nowdate(), -RELEASED_WITHIN)))
    client = SAPClient()
    entries = [cint(row.get("AbsoluteEntry")) for row in client.get_all(ORDERS, params={
        "$select": "AbsoluteEntry",
        "$filter": (f"ProductionOrderStatus eq '{RELEASED}' and "
                    f"(ReleaseDate ge '{start}' or PostingDate ge '{start}')"),
        "$orderby": "AbsoluteEntry desc",
        "$top": 500,
    })]
    here = set(frappe.get_all("Work Order", pluck="custom_sap_docentry", filters={
        "custom_sap_docentry": ("in", [str(entry) for entry in entries] or ["-"])}))
    created = 0
    for entry in reversed(entries):
        # Once a day is enough for one that is not for here. One that fails is
        # in the log, and tried again from there.
        if str(entry) in here or not once_every(f"{ORDERS}:{entry}", 86400):
            continue
        row = client.get_one(ORDERS, entry)
        created += bool(row) and import_one(ORDER, row, import_order)[0] == "created"
        frappe.db.commit()
    return created


def _orders_here(entries):
    """{SAP's key: the Work Order}, for these production orders of SAP's."""
    found, missing = {}, {}
    for entry in entries:
        name = frappe.db.get_value("Work Order", {"custom_sap_docentry": str(entry), "docstatus": 1}, "name")
        if not name:
            row = SAPClient().get_one(ORDERS, entry) or {}
            name = origin_reference(row.get("Remarks"))
            if not name or not frappe.db.exists("Work Order", {"name": name, "docstatus": 1}):
                missing[entry], name = row, None
        found[entry] = name
    if from_sap("production_orders") and any(missing.values()):
        # The goods came first: the order was only just released, or it is
        # older than all this.
        with single_flight(f"pull:{ORDERS}", seconds=120) as lock:
            if not lock.acquired:
                raise ValueError("SAP's production orders are being brought in at this moment. This one follows "
                                 "by itself")
            lock.until_saved()
            for entry, row in missing.items():
                # Somebody may have brought it in just now. Reading it so as to
                # change it shows what is there, not what was when this began.
                found[entry] = frappe.db.get_value(
                    "Work Order", {"custom_sap_docentry": str(entry), "docstatus": 1}, "name", for_update=True)
                if found[entry] or not row:
                    continue
                try:
                    found[entry] = _enter_order(row)
                except Skip:
                    continue
                log_sap("Pull", "Success", ORDERS, "Work Order", found[entry], entry,
                        f"SAP document {row.get('DocumentNumber')} brought in as {found[entry]}")
    return {entry: frappe.db.get_value(
        "Work Order", name, ["name", "production_item", "bom_no", "qty", "produced_qty", "process_loss_qty"],
        as_dict=True) for entry, name in found.items() if name}


# ------------------------------------------- materials used and goods made: coming in
def import_movement(entity, row, lines):
    """A goods issue or goods receipt of SAP's that has to do with a production
    order. Returns the first of what it became: it can be for several."""
    if not from_sap("production_entries"):
        raise Skip(_("for a production order"))
    refuse_goods(entity, row)
    kept = {}
    for line in lines:
        # A resource is hours, not goods.
        if line.get("ItemType") != "dit_Resource" and warehouse_for(line.get("WarehouseCode")):
            order = cint(line.get("BaseEntry")) if cint(line.get("BaseType")) == PRODUCTION_ORDER else 0
            kept.setdefault(order, []).append(line)
    if not kept:
        raise Skip(_("not in a warehouse kept here"))
    names, orders = [], _orders_here([entry for entry in kept if entry])
    for entry, group in kept.items():
        order, by_purpose = orders.get(entry), {}
        for line in group:
            by_purpose.setdefault(_purpose(entity, line, order), []).append(line)
        for purpose, part in by_purpose.items():
            names.append(_enter_movement(entity, row, order, purpose, part, len(names) + 1))
    return "Stock Entry", names[0]


def _purpose(entity, line, order):
    """What a line is here. Goods that were rejected, a by-product, or materials
    that came back are in stock again, but none of it is what the order is for."""
    plain = RECEIPT if entity == RECEIPTS else ISSUE
    if not order:
        return plain
    is_product = item_for(line.get("ItemCode")) == order.production_item
    if entity == ISSUES:
        return plain if is_product else CONSUMPTION
    return MANUFACTURE if is_product and line.get("TransactionType") != "botrntReject" else plain


def _enter_movement(entity, row, order, purpose, lines, place):
    entry, receiving = new_entry(entity, row, purpose), entity == RECEIPTS
    if place > 1:
        entry.custom_sap_docentry += f"/{place}"            # see Followed.several
    making = purpose == MANUFACTURE
    if purpose in (CONSUMPTION, MANUFACTURE):
        entry.update({"work_order": order.name, "bom_no": order.bom_no, "from_bom": 1, "use_multi_level_bom": 0,
                      "fg_completed_qty": flt(order.qty)})
    for line in lines:
        cost = flt(line.get("LineTotal")) if receiving else 0
        if making and not cost:
            cost = _cost_of_one(order.bom_no) * (flt(line.get("InventoryQuantity")) or flt(line.get("Quantity")))
        add_goods(entry, line, receiving, cost=cost, **({"is_finished_item": 1} if making else {}))
    if making:
        entry.fg_completed_qty = sum(flt(item.qty) for item in entry.get("items"))
        _make_room(order, entry.fg_completed_qty)
    return save_entry(entry)[1]


def _cost_of_one(bom):
    cost, quantity = frappe.db.get_value("BOM", bom, ["total_cost", "quantity"]) or (0, 0)
    return flt(cost) / (flt(quantity) or 1)


def _make_room(order, quantity):
    """SAP lets more be made than was planned. ERPNext does not."""
    wanted = flt(flt(order.produced_qty) + flt(order.process_loss_qty) + quantity, 6)
    if wanted > flt(order.qty, 6):
        frappe.db.set_value("Work Order", order.name, "qty", wanted)
        log_sap("Pull", "Warning", RECEIPTS, "Work Order", order.name, message=(
            f"SAP has made {wanted:g} for {order.name}, which was for {flt(order.qty):g}. It is for {wanted:g} now."))


# --------------------------------------------------- production orders: going out
def _put_order(doc, afresh=False):
    client = SAPClient()
    row = _order_there(client, doc, cancelled_too=not afresh)
    if not row:
        row = client.post(ORDERS, _order_payload(client, doc))
        note_pushed(ORDERS, row.get("AbsoluteEntry"), doc.name)
    entry = row.get("AbsoluteEntry")
    if entry is None:
        raise SAPUnsure(f"{ORDERS}: SAP's answer names no document ({str(row)[:300]})")
    if row.get("ProductionOrderStatus") in (None, PLANNED):
        client.patch(ORDERS, entry, {"ProductionOrderStatus": RELEASED})
    return entry, row.get("DocumentNumber")


def _order_there(client, doc, cancelled_too=False):
    rows = client.get(ORDERS, params={
        "$select": "AbsoluteEntry,DocumentNumber,ProductionOrderStatus",
        "$filter": f"Remarks eq {odata_text(origin_text(doc.name))}",
        "$orderby": "AbsoluteEntry desc", "$top": 5}).get("value") or []
    found = next((row for row in rows if row.get("ProductionOrderStatus") != CANCELLED), None)
    if not found and rows and cancelled_too:
        # Somebody cancelled it there. Only by hand is another one made.
        found = rows[0]
        doc.flags.cancelled_there = True
    return found


def _order_payload(client, doc):
    goes_first("BOM", doc.bom_no, retry=True)
    mapped, quantity = _wh_map(), flt(doc.qty)
    # Where the materials leave SAP's sight: the store they are in, or the
    # shop floor where that is a warehouse of SAP's as well.
    floor = mapped.get(doc.get("wip_warehouse")) if not cint(doc.skip_transfer) or cint(
        doc.get("from_wip_warehouse")) else None
    needs = [(row.item_code, flt(row.required_qty), floor or mapped.get(row.source_warehouse))
             for row in doc.get("required_items") if flt(row.required_qty) > 0]
    _need_in_sap([doc.production_item, *(item for item, _quantity, _store in needs)])

    started, today = getdate(doc.planned_start_date), getdate(nowdate())
    payload = {
        "ItemNo": doc.production_item,
        "PlannedQuantity": quantity,
        "Warehouse": _sap_warehouse(doc.fg_warehouse, required=True, context="target"),
        "PostingDate": _sap_date(min(started, today)),
        "StartDate": _sap_date(started),
        "DueDate": _sap_date(max(started, today, getdate(doc.get("expected_delivery_date") or started))),
        "Remarks": origin_text(doc.name),
    }
    tree = client.get_one(TREES, doc.production_item) or {}
    if tree.get("TreeType") == RECIPE and _same(_recipe(quantity, needs), _recipe_there(tree), _made(tree)) \
            and all(line.get("IssueMethod") != BY_ITSELF for line in _parts(tree["ProductTreeLines"], "Quantity")):
        return {**payload, "ProductionOrderType": STANDARD}         # SAP takes the lines from its bill

    lines = [{
        "ItemNo": item, "ItemType": "pit_Item", "BaseQuantity": flt(amount / quantity, 6), "PlannedQuantity": amount,
        **({"Warehouse": store} if store else {}), "ProductionOrderIssueType": BY_HAND,
    } for item, amount, store in needs]
    for line in tree.get("ProductTreeLines") or [] if tree.get("TreeType") == RECIPE else []:
        if line.get("ItemType") == "pit_Resource":
            # The hours it takes: SAP puts them in the cost.
            each = flt(line.get("Quantity")) / _made(tree)
            lines.append({"ItemNo": line["ItemCode"], "ItemType": "pit_Resource", "BaseQuantity": flt(each, 6),
                          "PlannedQuantity": flt(each * quantity, 6), "Warehouse": line.get("Warehouse"),
                          "ProductionOrderIssueType": line.get("IssueMethod") or BY_ITSELF})
    return {**payload, "ProductionOrderType": SPECIAL, "ProductionOrderLines": lines}


def _cancel_order(doc):
    client = SAPClient()
    held = cint(doc.custom_sap_docentry)
    row = client.get_one(ORDERS, held, "AbsoluteEntry,ProductionOrderStatus") if held else _order_there(client, doc)
    if row and row.get("ProductionOrderStatus") != CANCELLED:
        client.cancel(ORDERS, row["AbsoluteEntry"])


register(Flow(
    doctype="Work Order",
    label="Production Order",
    endpoint=lambda doc: ORDERS,
    build=None,
    # Work that is reported step by step has goods of its own after each step.
    # SAP has an order for the whole of it only.
    applies=lambda doc: bool(_wh_map().get(doc.fg_warehouse)) and not cint(doc.get("track_semi_finished_goods")),
    automatic=lambda doc: to_sap("production_orders"),
    blocked=lambda doc: not_sent("production_orders"),
    key="AbsoluteEntry",
    number="DocumentNumber",
    put=_put_order,
    undo=_cancel_order,
))


# ------------------------------------------------------------------ closing
def close_what_sap_closed():
    """Close the Work Orders SAP has closed. Returns how many. What was made
    and used until then stands, and can still come in."""
    waiting = {"docstatus": 1, "custom_sap_docentry": ("is", "set"), "status": ("not in", ["Closed", "Completed"])}
    if not frappe.db.exists("Work Order", waiting):
        return 0
    closed = [str(cint(row.get("AbsoluteEntry"))) for row in SAPClient().get_all(ORDERS, params={
        "$select": "AbsoluteEntry",
        "$filter": f"ProductionOrderStatus eq '{CLOSED}' and ClosingDate ge '{add_days(nowdate(), -CLOSED_WITHIN)}'"})]
    names = frappe.get_all("Work Order", pluck="name", filters={
        **waiting, "custom_sap_docentry": ("in", closed)}) if closed else []
    for name in names:
        order = frappe.get_doc("Work Order", name)
        order.flags.ignore_permissions = True
        # What the Close button does. It has no name for that in version 15.
        order.update_status("Closed")
        (getattr(order, "on_close_or_cancel", None) or order.update_planned_qty)()
        frappe.db.commit()
    return len(names)


def close_what_was_closed_here():
    """Close the production orders in SAP whose Work Order was closed. Returns
    how many. One that is only completed stays open there, for whoever settles
    what it cost."""
    if not to_sap("production_orders"):
        return 0
    closed = {cint(order.custom_sap_docentry): order.name for order in frappe.get_all(
        "Work Order", fields=["name", "custom_sap_docentry"], filters={
            "docstatus": 1, "status": "Closed", "custom_from_sap": 0, "custom_sap_docentry": ("is", "set"),
            "modified": (">", add_days(nowdate(), -CLOSED_WITHIN))})}
    done, entries, client = 0, sorted(closed), None
    for start in range(0, len(entries), 20):
        client = client or SAPClient()
        which = " or ".join(f"AbsoluteEntry eq {entry}" for entry in entries[start:start + 20])
        for row in client.get_all(ORDERS, params={
                "$select": "AbsoluteEntry,DocumentNumber",
                "$filter": f"ProductionOrderStatus eq '{RELEASED}' and ({which})"}):
            done += _close_in_sap(client, closed[cint(row["AbsoluteEntry"])], row)
    return done


def _close_in_sap(client, name, row):
    entry = row["AbsoluteEntry"]
    # SAP takes nothing more for a closed order.
    if frappe.db.exists("Stock Entry", {"work_order": name, "docstatus": 1,
                                        "custom_sap_sync_status": ("in", [PENDING, FAILED, CHECK])}):
        return 0
    if not once_every(f"close:{ORDERS}:{entry}", 86400):
        return 0                                # refused earlier today
    try:
        client.patch(ORDERS, entry, {"ProductionOrderStatus": CLOSED})
    except SAPError as e:
        if not e.refused:
            raise
        log_sap("Push", "Warning", ORDERS, "Work Order", name, entry, (
            f"{name} was closed here, but SAP would not close its production order {row.get('DocumentNumber')}: "
            f"{str(e)[:600]}"))
        frappe.db.commit()
        return 0
    log_sap("Push", "Success", ORDERS, "Work Order", name, entry,
            f"Production order {row.get('DocumentNumber')} closed in SAP, because {name} was closed here")
    frappe.db.commit()
    return 1


# --------------------------------------------- materials used and goods made: going out
def _put_production(doc, afresh=False):
    """A Stock Entry of production as what SAP has instead: an issue of what
    went into the goods, and a receipt of the goods.

    For a Work Order that SAP knows they are issued and received for its order.
    Otherwise they are plain goods out and in."""
    entry = doc.purpose != DISASSEMBLE and doc.work_order and is_in_sap("Work Order", doc.work_order)
    return put_movements(doc, afresh, _for_order(doc, entry) if entry else _for_none(doc))


def _for_none(doc):
    sap_items, costing = _assert_items_in_sap(doc), _costing_codes(doc)
    out, into = [], []
    for row, source, target in moves_in_sap(doc):
        if source:
            out.append(goods_line(row, sap_items[row.item_code], row.s_warehouse, costing, None))
        if target:
            into.append(goods_line(row, sap_items[row.item_code], row.t_warehouse, costing, _cost(row)))
    return [(ISSUES, out), (RECEIPTS, into)]


def _cost(row):
    return flt(row.valuation_rate or row.basic_rate)


def _for_order(doc, entry):
    sap_items, moves = _assert_items_in_sap(doc), moves_in_sap(doc)
    product = frappe.db.get_value("Work Order", doc.work_order, "production_item")
    order = _Order(entry)
    order.issue_by_hand()
    order.make_room_for([row for row, source, _target in moves if source])
    out, into, besides = [], [], []
    for row, source, target in moves:
        if source:
            out.append(_order_line(entry, row, source, order.line_for(row, -1)))
        if not target:
            continue
        if row.item_code == product:
            into.append(_order_line(entry, row, target))
        elif order.has(row.item_code):          # materials that came back, or a by-product SAP expects
            into.append(_order_line(entry, row, target, order.line_for(row, 1)))
        else:
            besides.append(goods_line(row, sap_items[row.item_code], row.t_warehouse, _costing_codes(doc), _cost(row)))
    return [(ISSUES, out), (RECEIPTS, into), (RECEIPTS, besides, BESIDES)]


def _stock_quantity(row):
    return flt(row.get("transfer_qty")) or flt(row.qty) * (flt(row.conversion_factor) or 1)


def _order_line(entry, row, warehouse, number=None):
    """A line for a line of SAP's order; without a number, for the goods the
    order is for. SAP takes the item and its unit from there: that is the unit
    it is kept in."""
    line = {"BaseType": PRODUCTION_ORDER, "BaseEntry": entry, "Quantity": _stock_quantity(row),
            "WarehouseCode": warehouse}
    if number is not None:
        line["BaseLine"] = number
    batches = _batch_numbers_for_row(row)
    if batches:
        line["BatchNumbers"] = _with_dates(batches, row)
    return line


class _Order:
    """A production order in SAP, line by line."""

    def __init__(self, entry):
        self.client, self.entry = SAPClient(), entry
        self._read()

    def _read(self):
        row = self.client.get_one(ORDERS, self.entry)
        if not row:
            raise SAPError(f"SAP has no production order with number {self.entry} inside any more.")
        self.number, self.planned = row.get("DocumentNumber"), flt(row.get("PlannedQuantity")) or 1
        self.lines = [line for line in row.get("ProductionOrderLines") or []
                      if line.get("ItemType") in (None, "", "pit_Item")]
        # what is still to go into it, line by line
        self.left = {line["LineNumber"]: flt(line.get("PlannedQuantity")) - flt(line.get("IssuedQuantity"))
                     for line in self.lines}

    def has(self, item):
        return any(line.get("ItemNo") == item for line in self.lines)

    def line_for(self, row, sign):
        """The number of the line this belongs to: where an item is on it twice,
        the one that lacks the most, or has the most to give back."""
        number = max((line["LineNumber"] for line in self.lines if line.get("ItemNo") == row.item_code),
                     key=lambda each: -sign * self.left[each])
        self.left[number] += sign * _stock_quantity(row)
        return number

    def issue_by_hand(self):
        waiting = [line for line in self.lines if line.get("ProductionOrderIssueType") == BY_ITSELF]
        if not waiting:
            return
        before = len(self.lines)
        self.client.patch(ORDERS, self.entry, {"ProductionOrderLines": [
            {"LineNumber": line["LineNumber"], "ProductionOrderIssueType": BY_HAND} for line in waiting]})
        self._read()
        if len(self.lines) != before or any(
                line.get("ProductionOrderIssueType") == BY_ITSELF for line in self.lines):
            raise SAPError(
                f"SAP takes the materials of its production order {self.number} out by itself when the goods come "
                "in, and so does this entry. Set the issue method of its lines to Manual in SAP; this is sent "
                "again by itself.")

    def make_room_for(self, rows):
        """Put what was used, and is not on SAP's order, on it."""
        missing = {}
        for row in rows:
            if not self.has(row.item_code):
                missing[row.item_code] = missing.get(row.item_code, 0) + _stock_quantity(row)
        if not missing:
            return
        self.client.patch(ORDERS, self.entry, {"ProductionOrderLines": [
            {"ItemNo": item, "ItemType": "pit_Item", "BaseQuantity": flt(quantity / self.planned, 6),
             "PlannedQuantity": quantity, "ProductionOrderIssueType": BY_HAND}
            for item, quantity in missing.items()]})
        self._read()
        left_out = [item for item in missing if not self.has(item)]
        if left_out:
            raise SAPError(f"{', '.join(left_out)} was used, and is not on SAP's production order {self.number}. "
                           "Add it there; this is sent again by itself.")


def _stays_in_sap(doc):
    """To a shop floor that is a warehouse of SAP's as well."""
    moves = moves_in_sap(doc)
    return bool(moves) and all(source and target for _row, source, target in moves)


# First: where it is a transfer over there, it is not an issue.
register(Flow(
    doctype="Stock Entry",
    label="Transfer to Production",
    endpoint=lambda doc: _transfer_entity(SAPClient()) or "StockTransfers",
    build=build_transfer,
    applies=lambda doc: doc.purpose == TO_THE_FLOOR and _stays_in_sap(doc),
    automatic=lambda doc: to_sap("production_entries"),
    blocked=lambda doc: not_sent("production_entries"),
    filters={"docstatus": 1, "purpose": TO_THE_FLOOR},
    find=_by_comments,
    find_fields="DocEntry,DocNum",
    undo=undo_transfer,
))
for _each in (TO_THE_FLOOR, CONSUMPTION, MANUFACTURE, DISASSEMBLE):
    register(Flow(
        doctype="Stock Entry",
        label=_each,
        endpoint=lambda doc: ISSUES,
        build=None,
        applies=lambda doc, purpose=_each: doc.purpose == purpose and bool(moves_in_sap(doc)),
        automatic=lambda doc: to_sap("production_entries"),
        blocked=lambda doc: not_sent("production_entries"),
        filters={"docstatus": 1, "purpose": _each},
        put=_put_production,
        undo=undo_movements,
    ))


# ------------------------------------------------------------- registered
register_stream(Stream(source=ORDER, order=28, on=lambda: from_sap("production_orders"), handle=import_order,
                       later=take_released))
# After what was made and used for it.
register_followed(Followed(source=ORDER, doctype="Work Order", order=40,
                           cancelled=f"ProductionOrderStatus eq '{CANCELLED}'"))
