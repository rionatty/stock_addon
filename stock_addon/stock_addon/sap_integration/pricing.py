# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP B1 → ERPNext price determination.

SAP resolves a line price in this order, first match wins:

    1. Special Prices for the business partner
    2. Discount Groups
    3. Period and Volume Discounts
    4. the Price List assigned to the partner

ERPNext reproduces that with Pricing Rule ``priority`` (higher wins) and
"apply multiple pricing rules" left OFF, so exactly one tier applies —
the same first-match-wins behaviour:

    tier                        ERPNext                       priority
    Special Price               Item Price (customer-scoped)   19 - 20
                                + Pricing Rule (absolute Rate)
    Discount Group              Pricing Rule (%)               11 - 16
    Period and Volume Discount  Pricing Rule (dates + qty)      9 - 10
    Price List                  Item Price                      base

Special prices are written twice on purpose: as a customer-scoped Item
Price so the Sales Pro app (which reads Item Price directly) shows the
right number, and as an absolute-rate Pricing Rule so it outranks the
lower tiers instead of being discounted again on top.

Tiers 1 and 3 are one object in SAP. SpecialPrices holds a price for an
item and either one business partner, or — with no partner named — everybody
on a price list, which is what the Period and Volume Discounts window edits.

Every record is keyed deterministically on its SAP identity, so
re-syncing updates in place and never duplicates. A rule SAP no longer has
is switched off here, not deleted: past documents still refer to it. The
Item Price written beside a special price is deleted with it: nothing refers
to those, and one left behind goes on being charged.
"""

import hashlib
from collections import Counter
from functools import cached_property

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    DATABASE_BUSY,
    SAPClient,
    SAPError,
    single_flight,
    integration_enabled,
    log_sap,
)
from stock_addon.stock_addon.sap_integration.masters import _uom_maps

# Two rules of equal priority that both match make ERPNext refuse the sale
# ("Multiple Price Rules exist with same criteria"), so inside a tier the
# narrower one ranks above: a dated price over the undated one, a discount
# for one customer over one for their group, that over one for everybody, and
# in each of them the one on an item over the one on its group.
PRIORITY_SPECIAL_PRICE = {"dated": "20", "always": "19"}
PRIORITY_DISCOUNT_GROUP = {
    "Customer": {"Item Code": "16", "Item Group": "15"},
    "Customer Group": {"Item Code": "14", "Item Group": "13"},
    "": {"Item Code": "12", "Item Group": "11"},
}
PRIORITY_PERIOD_VOLUME = {"dated": "10", "always": "9"}

# What ERPNext itself takes an empty "valid from" to mean. Left empty on a new
# record it becomes today, and a price that always held would then begin after
# the dated one that is meant to come before it.
SINCE_EVER = getdate("2000-01-01")

# Fixed identifiers: frappe interpolates savepoint names straight into SQL.
SAVEPOINT = "stock_addon_pricing"
ITEM_PRICE_SAVEPOINT = "stock_addon_item_price"


# ------------------------------------------------------------ helpers
def _docname(*parts):
    """Deterministic, filesystem-safe Pricing Rule name from SAP keys."""
    raw = "SAP-" + "-".join(str(p) for p in parts if p not in (None, ""))
    safe = "".join(c if (c.isalnum() or c in "-_") else "-" for c in raw)
    if safe != raw or len(safe) > 140:
        # "A/1" and "A 1" are two items, and must not share a rule
        safe = f"{safe[:130]}-{hashlib.sha1(raw.encode()).hexdigest()[:8]}"
    return safe


def _company():
    return (
        frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
        or frappe.db.get_value("Company", {}, "name")
    )


def _price_list_map(client=None):
    """SAP PriceListNo -> ERPNext Price List name (only lists in use here:
    ERPNext takes no price for a list that is switched off)."""
    client = client or SAPClient()
    mapping = {}
    # no $select: field names vary by B1 version and a bad one is a 400
    for row in client.get_all("PriceLists"):
        number, name = row.get("PriceListNo"), (row.get("PriceListName") or "").strip()
        if number is None or not name:
            continue
        existing = frappe.db.get_value("Price List", {"name": name, "enabled": 1}, "name")
        if existing:
            mapping[number] = existing
    return mapping


def _date(value):
    if not value:
        return None
    try:
        return getdate(str(value)[:10])
    except Exception:
        return None


def _key(code):
    """The database pays no attention to case, so nor may a lookup in memory."""
    return (code or "").strip().casefold()


class _Run:
    """One pass over SAP's prices.

    There is a price for every item on every list, looked at every few
    minutes. What that needs to know over and over is read here, once.
    """

    def __init__(self):
        self.client = SAPClient()
        self.trouble = []

    def attempt(self, label, fn, *args, **kwargs):
        """One price or rule ERPNext will not take must not keep all those
        behind it from arriving."""
        frappe.db.savepoint(SAVEPOINT)
        try:
            return fn(*args, **kwargs)
        except DATABASE_BUSY:
            raise
        except Exception as e:
            frappe.db.rollback(save_point=SAVEPOINT)
            frappe.clear_last_message()
            self.trouble.append(f"{label}: {frappe.utils.strip_html(str(e))[:200]}")
            return None

    # ------------------------------------------------ what is here
    @cached_property
    def items(self):
        rows = frappe.get_all("Item", fields=["name", "item_code", "stock_uom", "item_group"])
        # An item goes by its name first, then by its code: see
        # masters.resolve_item for why the two can differ.
        return {_key(row[field]): row for field in ("item_code", "name")
                for row in rows if row[field]}

    def item(self, code):
        return self.items.get(_key(code))

    @cached_property
    def customers(self):
        rows = frappe.get_all(
            "Customer", filters={"custom_sap_cardcode": ("is", "set")},
            fields=["name", "custom_sap_cardcode", "default_price_list"])
        return {_key(row.custom_sap_cardcode): row for row in rows}

    def customer(self, card_code):
        return self.customers.get(_key(card_code))

    @cached_property
    def currencies(self):
        """{price list: the currency its prices are in}."""
        return dict(frappe.get_all(
            "Price List", filters={"enabled": 1}, fields=["name", "currency"], as_list=True))

    @cached_property
    def default_list(self):
        return frappe.db.get_single_value("Selling Settings", "selling_price_list")

    def list_of(self, customer):
        """(the price list a customer buys from, its currency)"""
        price_list = customer.default_price_list or self.default_list
        return price_list, self.currencies.get(price_list)

    @cached_property
    def item_groups(self):
        return {_key(name): name for name in frappe.get_all("Item Group", pluck="name")}

    @cached_property
    def customer_groups(self):
        return {_key(name): name for name in frappe.get_all("Customer Group", pluck="name")}

    # ------------------------------------------------ what is in SAP
    @cached_property
    def price_lists(self):
        return _price_list_map(self.client)

    @cached_property
    def priced_items(self):
        rows = self.client.get_all("Items", params={
            "$select": "ItemCode,ItemPrices,Valid,Frozen",
            "$filter": "SalesItem eq 'tYES'",
        })
        return [row for row in rows if row.get("Frozen") != "tYES" and row.get("Valid") != "tNO"]

    @cached_property
    def special_prices(self):
        # no $select: the nested ranges come only with the whole row
        return [row for row in self.client.get_all("SpecialPrices") if row.get("Valid") != "tNO"]

    @cached_property
    def units(self):
        """{item: (the unit SAP prices it in, how many stock units that holds)}
        for the items that have a unit group.

        A carton's price written as the price of a piece is twelve times too
        high."""
        try:
            rows = self.client.get_all("Items", params={
                "$select": "ItemCode,UoMGroupEntry,InventoryUoMEntry,PricingUnit",
                "$filter": "UoMGroupEntry ne -1",
            })
        except SAPError as e:
            if not e.refused:
                raise
            return {}                   # before 9.3 the stock unit was the only one

        units, groups = {}, None
        for row in rows:
            kept, priced = cint(row.get("InventoryUoMEntry")), cint(row.get("PricingUnit"))
            if priced <= 0 or priced == kept:
                units[_key(row.get("ItemCode"))] = (kept, 1.0)
                continue
            groups = groups or _uom_maps(self.client)
            group = row.get("UoMGroupEntry")
            holds = {line.get("AlternateUoM"): flt(line.get("BaseQuantity")) / (flt(line.get("AlternateQuantity")) or 1)
                     for line in groups[1].get(group) or []}
            holds.setdefault(groups[2].get(group), 1.0)
            known = holds.get(priced) and holds.get(kept)
            units[_key(row.get("ItemCode"))] = (priced, holds[priced] / holds[kept] if known else None)
        return units

    @cached_property
    def unit_names(self):
        """{SAP's number for a unit: its name here}"""
        here = {_key(name): name for name in frappe.get_all("UOM", pluck="name")}
        return {number: here[_key(name)] for number, name in _uom_maps(self.client)[0].items()
                if _key(name) in here}

    @cached_property
    def conversions(self):
        """{(item, unit): how many stock units it holds}"""
        return {(row.parent, row.uom): flt(row.conversion_factor) for row in frappe.get_all(
            "UOM Conversion Detail", filters={"parenttype": "Item"},
            fields=["parent", "uom", "conversion_factor"])}

    def unit(self, item_code):
        """(the unit its prices are in, how many stock units that holds: None
        when SAP's group does not say, and no price can be worked out)."""
        return self.units.get(_key(item_code), (None, 1.0))


# The fields ERPNext itself uses to decide two Item Prices are the same
# document (item_price.py check_duplicates). Ours has to agree with it,
# or we look for a row it will later object to.
ITEM_PRICE_KEY = ("uom", "valid_from", "valid_upto", "customer", "supplier",
                  "batch_no", "packing_unit")

# On the Item Price written beside a special price: the rule it belongs to.
SPECIAL_PRICE_FIELD = "custom_sap_special_price"


def _price_per_unit():
    """Whether an Item Price here keeps a unit of its own. Where ERPNext puts
    the item's stock unit on every one, the price of a carton would be charged
    for a piece."""
    field = frappe.get_meta("Item Price").get_field("uom")
    return bool(field and (not field.fetch_from or cint(field.fetch_if_empty)))


def _same_key(row, wanted, skip=()):
    """Compare on ERPNext's terms: an unset field matches NULL *or* empty.

    Predicting what ERPNext will store has been wrong three times now —
    customer arrived as NULL where we looked for "", uom is fetched from
    the item's stock UOM before the check runs, and valid_from defaults
    to today. Fields in `skip` are ones we did not ask for and therefore
    cannot predict; _find_clash below is what catches anything still
    mis-modelled, by asking after the fact instead of guessing before.
    """
    for field in ITEM_PRICE_KEY:
        if field in skip:
            continue
        ours, theirs = wanted.get(field), row.get(field)
        if field == "packing_unit":
            if flt(ours) != flt(theirs):
                return False
            continue
        if (ours or "") != (theirs or ""):
            return False
    return True


def _find_clash(doc):
    """The stored row ERPNext just called a duplicate of `doc`.

    Read from the DOCUMENT's own values, not from what we meant to write:
    by the time check_duplicates throws, frappe has already fetched uom
    from the item and stamped valid_from with today's default, and those
    resolved values are what it compared. Asking the document is the one
    version of the key that cannot drift from ERPNext's.
    """
    wanted = {field: doc.get(field) for field in ITEM_PRICE_KEY}
    for row in frappe.get_all(
            "Item Price", filters={"item_code": doc.item_code, "price_list": doc.price_list},
            fields=["name", "price_list_rate", *ITEM_PRICE_KEY]):
        if row.name != doc.name and _same_key(row, wanted):
            return row
    return None


class _ItemPrices:
    """The Item Prices there are, read in one go, and how new ones get in."""

    def __init__(self, run, **filters):
        self.run = run
        self.marked = bool(frappe.get_meta("Item Price").get_field(SPECIAL_PRICE_FIELD))
        # Compare rates at the field's own precision. Plain float equality
        # calls 1000.0 and 1000.0000001 different, which rewrites rows on
        # every run and reports price changes that never happened.
        self.precision = frappe.get_precision("Item Price", "price_list_rate") or 2
        self.fields = ["name", "item_code", "price_list", "price_list_rate", *ITEM_PRICE_KEY]
        if self.marked:
            self.fields.append(SPECIAL_PRICE_FIELD)
        self.rows, self.special = {}, set()
        for row in frappe.get_all("Item Price", filters=filters, fields=self.fields):
            self.rows.setdefault(row.item_code, []).append(row)

    def same_rate(self, row, rate):
        return flt(row.price_list_rate, self.precision) == flt(rate, self.precision)

    def write(self, item, price_list, rate, uom=None, only_change=False):
        """The price of an item on a list, for everybody. Says what it did.

        `uom`: the price of that unit, not of the one it is kept in.
        `only_change`: one that is not here is not wanted either."""
        # uom is NOT ours to leave blank. Item Price declares
        # fetch_from = item_code.stock_uom, and frappe applies that in
        # _validate_links() — which insert() calls BEFORE the validate that
        # runs check_duplicates. So the row ERPNext compares always carries
        # the item's stock UOM, and looking one up as blank never matches it:
        # we insert, and ERPNext throws on the duplicate we just failed to
        # find. Ask for the same value it will fetch.
        wanted = {"uom": uom or item.stock_uom, "packing_unit": 0}
        # valid_from defaults to Today, so a row written on any earlier run
        # carries that run's date, and matching on it would add a fresh row
        # every day. Where there are several the latest is the one in force:
        # changing another leaves the old price being charged.
        today = getdate(nowdate())
        in_force = [row for row in self.rows.get(item.name, [])
                    if row.price_list == price_list and _same_key(row, wanted, skip=("valid_from",))
                    and (row.valid_from or SINCE_EVER) <= today]
        if in_force:
            row = max(in_force, key=lambda row: row.valid_from or SINCE_EVER)
            if self.same_rate(row, rate):
                return "unchanged"
            return self.change(row, price_list_rate=flt(rate))
        if only_change:
            return "unchanged"
        return self.run.attempt(f"{item.name} on {price_list}", self.add, item, price_list, rate,
                                **({"uom": uom} if uom else {}))

    def change(self, row, **values):
        frappe.db.set_value("Item Price", row.name, values, update_modified=False)
        row.update(values)
        return "updated"

    def add(self, item, price_list, rate, **values):
        doc = frappe.get_doc({
            "doctype": "Item Price",
            "item_code": item.name,
            "price_list": price_list,
            "price_list_rate": flt(rate),
            "selling": 1,
            # Set it rather than letting the fetch decide silently, so the row
            # written is the row that was looked for.
            "uom": item.stock_uom,
            **values,
        })
        # If ERPNext still considers this a duplicate, believe it rather than
        # our model of its rules, and update the row it points at.
        frappe.db.savepoint(ITEM_PRICE_SAVEPOINT)
        try:
            doc.insert(ignore_permissions=True)
        except frappe.ValidationError:
            frappe.db.rollback(save_point=ITEM_PRICE_SAVEPOINT)
            clash = _find_clash(doc)
            if not clash:
                raise                    # a different validation problem — say so
            frappe.clear_last_message()
            rows = self.rows.setdefault(item.name, [])
            known = [row for row in rows if row.name == clash.name]
            if not known:
                rows.append(clash)
            return self.change((known or [clash])[0], price_list_rate=flt(rate), **values)
        self.rows.setdefault(item.name, []).append(
            frappe._dict({field: doc.get(field) for field in self.fields}))
        return "added"

    def write_special(self, item, price_list, rate, rule, customer, valid_from, valid_upto):
        """The price of an item for one customer, known by the rule it goes with."""
        self.special.add(rule)
        ours = [row for row in self.rows.get(item.name, []) if row.get(SPECIAL_PRICE_FIELD) == rule]
        if not ours:
            # Written before rows were marked. One without dates then began
            # the day it was written, whatever day that was.
            wanted = {"uom": item.stock_uom, "customer": customer, "packing_unit": 0,
                      "valid_from": valid_from, "valid_upto": valid_upto}
            ours = [row for row in self.rows.get(item.name, [])
                    if row.price_list == price_list and not row.get(SPECIAL_PRICE_FIELD)
                    and _same_key(row, wanted, skip=("valid_from",) if valid_from == SINCE_EVER else ())]
        self.delete(ours[1:])

        values = {"price_list": price_list, "valid_from": valid_from, "valid_upto": valid_upto}
        if self.marked:
            values[SPECIAL_PRICE_FIELD] = rule
        if not ours:
            values.pop("price_list")
            return self.run.attempt(f"{item.name} for {customer}", self.add, item, price_list, rate,
                                    customer=customer, **values)
        changed = {field: value for field, value in values.items() if (ours[0].get(field) or None) != (value or None)}
        if not self.same_rate(ours[0], rate):
            changed["price_list_rate"] = flt(rate)
        return self.change(ours[0], **changed) if changed else "unchanged"

    def delete(self, rows):
        rows = {row.name: row for row in rows}
        for name, row in rows.items():
            frappe.delete_doc("Item Price", name, ignore_permissions=True)
            self.rows[row.item_code].remove(row)
        return len(rows)

    def delete_the_rest(self, rules):
        """A special price SAP dropped must stop being charged from the vans
        too, and the phone knows it only from the Item Price."""
        gone = [row for rows in self.rows.values() for row in rows
                if row.get(SPECIAL_PRICE_FIELD) and row.get(SPECIAL_PRICE_FIELD) not in self.special]
        for rule in rules.stale():
            # Written before rows were marked: known by what the rule says.
            gone += [row for item_code in rule.get("items") or [] for row in self.rows.get(item_code, [])
                     if not row.get(SPECIAL_PRICE_FIELD) and row.customer == rule.customer
                     and self.same_rate(row, rule.rate) and row.valid_upto == rule.valid_upto
                     and not flt(rule.min_qty)]
        return self.delete(gone)


# What a rule here can differ in from what SAP says.
RULE_FIELDS = (
    "title", "disable", "apply_on", "applicable_for", "customer", "customer_group", "for_price_list",
    "rate_or_discount", "rate", "discount_percentage", "currency", "min_qty", "max_qty", "valid_from",
    "valid_upto", "priority", "company", "selling", "price_or_product_discount", "apply_multiple_pricing_rules",
)


class _Rules:
    """The Pricing Rules one tier writes in a run, so what SAP no longer has
    can be told from what it still does, and what changed from the thousands
    that did not."""

    def __init__(self, run, tier):
        self.run, self.tier, self.seen, self.written = run, tier, set(), 0
        self.company = _company()
        self.currency = frappe.db.get_value("Company", self.company, "default_currency")
        ours = ("like", f"SAP-{tier}-%")
        self.known = {row.name: row for row in frappe.get_all(
            "Pricing Rule", filters={"name": ours}, fields=["name", *RULE_FIELDS])}
        for table, field, key in (("Pricing Rule Item Code", "item_code", "items"),
                                  ("Pricing Rule Item Group", "item_group", "item_groups")):
            for row in frappe.get_all(table, filters={"parent": ours, "parenttype": "Pricing Rule"},
                                      fields=["parent", field], order_by="idx asc"):
                if row.parent in self.known:
                    self.known[row.parent].setdefault(key, []).append(row[field])

    def name(self, *key):
        return _docname(self.tier, *key)

    def write(self, name, values, items=(), item_groups=()):
        """Create or refresh a Pricing Rule under a deterministic name."""
        payload = {
            "disable": 0,
            "selling": 1,
            "price_or_product_discount": "Price",
            "apply_multiple_pricing_rules": 0,
            "company": self.company,
            # A percentage has one too: of several rules that fit, ERPNext
            # drops those in another currency than the document's before it
            # looks at the priority.
            "currency": self.currency,
            **values,
            "valid_from": values.get("valid_from") or SINCE_EVER,
        }
        self.seen.add(name)
        self.written += 1
        known = self.known.get(name)
        if known and _already_right(known, payload, items, item_groups):
            return
        self.run.attempt(name, self.save, name, payload, items, item_groups)

    def save(self, name, payload, items, item_groups):
        known = name in self.known
        doc = frappe.get_doc("Pricing Rule", name) if known else frappe.new_doc("Pricing Rule")
        doc.update(payload)
        doc.set("items", [{"item_code": item} for item in items])
        doc.set("item_groups", [{"item_group": group} for group in item_groups])
        doc.flags.ignore_mandatory = True
        if known:
            doc.save(ignore_permissions=True)
        else:
            doc.insert(ignore_permissions=True, set_name=name)

    def stale(self):
        return [rule for name, rule in self.known.items() if not rule.disable and name not in self.seen]

    def switch_off_the_rest(self):
        """A discount SAP dropped must stop being given here as well."""
        stale = self.stale()
        for rule in stale:
            frappe.db.set_value("Pricing Rule", rule.name, "disable", 1)
        return len(stale)


def _already_right(known, payload, items, item_groups):
    """Whether saving the rule would change nothing."""
    def same(ours, wanted):
        if isinstance(wanted, float):
            return flt(ours, 6) == flt(wanted, 6)
        return (ours or None) == (wanted or None)

    return (all(same(known.get(field), value) for field, value in payload.items())
            and (known.get("items") or []) == list(items)
            and (known.get("item_groups") or []) == list(item_groups))


# ------------------------------------------------------- 4. price list
def _list_currency(run, row):
    """The currency most of the prices on a SAP list are in. SAP names one for
    the list as well, but only as what a new price on it starts out with."""
    used = Counter(
        entry.get("Currency") for item in run.priced_items for entry in item.get("ItemPrices") or []
        if entry.get("PriceList") == row.get("PriceListNo") and flt(entry.get("Price")) > 0)
    for code in [code for code, _times in used.most_common(1)] + [row.get("DefaultPrimeCurrency")]:
        if code and frappe.db.exists("Currency", code):
            return code
    return frappe.db.get_default("currency") or "UGX"


def sync_price_lists(run):
    """SAP price lists -> ERPNext Price Lists (the base tier)."""
    rows = run.client.get_all("PriceLists")
    created = 0
    for row in rows:
        name = (row.get("PriceListName") or "").strip()
        if row.get("Active") == "tNO" or not name or frappe.db.exists("Price List", name):
            continue
        if run.attempt(name, frappe.get_doc({
            "doctype": "Price List",
            "price_list_name": name,
            "selling": 1,
            "buying": 0,
            "enabled": 1,
            "currency": _list_currency(run, row),
        }).insert, ignore_permissions=True):
            created += 1
    frappe.db.commit()                  # the steps after this count on them
    return f"price lists: {created} created, {len(rows)} scanned"


def sync_item_prices(run):
    """Each item's price on each SAP list -> Item Price."""
    if not run.price_lists:
        return "item prices: skipped (no SAP price lists matched ERPNext)"

    prices = _ItemPrices(run, customer=("is", "not set"), price_list=("in", list(set(run.price_lists.values()))))
    done, foreign = Counter(), Counter()
    per_unit = integration_enabled("sync_uom_prices")
    if per_unit and not _price_per_unit():
        per_unit = False
        run.trouble.append("prices per unit: this ERPNext keeps every Item Price in the item's stock unit")
    for row in run.priced_items:
        item = run.item(row.get("ItemCode"))
        if not item:
            done["no item"] += 1
            continue
        _unit, holds = run.unit(row.get("ItemCode"))
        if not holds:
            run.trouble.append(f"{item.name}: its SAP unit group does not say how many stock units "
                               "there are in the unit it is priced in")
            continue
        for entry in row.get("ItemPrices") or []:
            price_list = run.price_lists.get(entry.get("PriceList"))
            if not price_list:
                continue                      # a SAP list ERPNext does not have
            price = flt(entry.get("Price"))
            if price <= 0:
                # SAP lists every price list against every item, with or
                # without a price. None is not a price of zero, and a 0.00
                # Item Price is worse than no row: it wins over the list the
                # item really belongs to.
                done["unpriced"] += 1
                continue
            currency = entry.get("Currency")
            if currency and currency != run.currencies.get(price_list):
                # 5 dollars must not become 5 shillings
                foreign[currency, price_list] += 1
                continue
            done[prices.write(item, price_list, price / holds)] += 1
            if per_unit:
                _unit_prices(run, prices, item, price_list, price / holds, entry, done)
    frappe.db.commit()
    detail = "".join(
        f", {number} left out (priced in {currency}; '{price_list}' is kept in {run.currencies.get(price_list)} here)"
        for (currency, price_list), number in foreign.items())
    if done["no item"]:
        detail += f", {done['no item']} items not in ERPNext"
    return (f"item prices: {done['added']} added, {done['updated']} price changes, "
            f"{done['unchanged']} already correct, {done['unpriced']} skipped (no price on that list){detail}")


def _unit_prices(run, prices, item, price_list, rate, entry, done):
    """What SAP charges for a carton, where that is not twelve times a piece.

    ERPNext works the rest out by itself. A row written for each would only be
    one more to keep in step.
    """
    for line in entry.get("UoMPrices") or []:
        price, unit = flt(line.get("Price")), run.unit_names.get(line.get("UoMEntry"))
        holds = run.conversions.get((item.name, unit))
        if price <= 0 or not holds or unit == item.stock_uom:
            continue
        if line.get("Currency") and line.get("Currency") != run.currencies.get(price_list):
            continue
        ordinary = abs(price - rate * holds) < 0.01 * max(1, holds)
        done[prices.write(item, price_list, price, uom=unit, only_change=ordinary)] += 1


# ------------------------------- 1. special prices, 3. period and volume
def _tiers(row, unit=None, holds=1.0):
    """Every price one SpecialPrices row stands for, per stock unit.

    The row has a price of its own, any number of date ranges, and inside
    each range any number of quantity breaks. A range or a break that names
    no price of its own means the one above it.

    A break ends where the next one starts: ERPNext would otherwise find
    both "10 or more" and "50 or more" true at 60. One in another unit than
    the item is priced in is left out: SAP does not say which of the two its
    price is for.
    """
    price, currency = flt(row.get("Price")), row.get("Currency")
    yield frappe._dict(
        when="always", price=price / holds, currency=currency, discount=flt(row.get("DiscountPercent")),
        min_qty=0, max_qty=0, valid_from=_date(row.get("ValidFrom")), valid_upto=_date(row.get("ValidTo")))

    for area in row.get("SpecialPriceDataAreas") or []:
        area_price = flt(area.get("SpecialPrice")) or price
        steps = [(0, area_price, flt(area.get("Discount")))]
        steps += sorted(
            (flt(step.get("Quantity")) * holds, flt(step.get("SpecialPrice")) or area_price,
             flt(step.get("Discountin")))
            for step in area.get("SpecialPriceQuantityAreas") or []
            if flt(step.get("Quantity")) > 0 and (cint(step.get("UoMEntry")) <= 0 or step.get("UoMEntry") == unit))
        for number, (min_qty, step_price, discount) in enumerate(steps):
            following = steps[number + 1][0] if number + 1 < len(steps) else 0
            yield frappe._dict(
                when="dated", price=step_price / holds, currency=area.get("PriceCurrency") or currency,
                discount=discount, min_qty=min_qty, max_qty=flt(following - 0.001, 3) if following else 0,
                valid_from=_date(area.get("DateFrom")), valid_upto=_date(area.get("Dateto")))


def _tier_key(tier):
    """What tells the tiers of one row apart, for the name of their rules."""
    quantity = f"{tier.min_qty:.3f}".rstrip("0").rstrip(".")
    return (quantity, tier.valid_from or "", "dated" if tier.when == "dated" else "")


def _outside(tier, dated):
    """The first day the undated price is itself in force, or None.

    The phone takes the price that began last, so the undated one must not
    begin on the day of a dated one, nor while one lasts."""
    start = tier.valid_from or SINCE_EVER
    for other in sorted(dated, key=lambda other: other.valid_from or SINCE_EVER):
        if (other.valid_from or SINCE_EVER) <= start and (not other.valid_upto or start <= other.valid_upto):
            if not other.valid_upto:
                return None
            start = getdate(add_days(other.valid_upto, 1))
    return None if tier.valid_upto and start > tier.valid_upto else start


def _all_customers(card_code):
    """No partner on the row means it is for everybody on the price list.
    SAP's table holds that as '*' and the list's number."""
    code = (card_code or "").strip()
    return not code or code.startswith("*")


def sync_special_prices(run):
    """Special Prices for one business partner — the top tier.

    Written as a customer-scoped Item Price (so the mobile app shows it)
    AND as an absolute-rate Pricing Rule of the highest priority, which is what
    stops a Discount Group from discounting the special price again.
    """
    rows = [row for row in run.special_prices if not _all_customers(row.get("CardCode"))]
    prices, rules, done = _ItemPrices(run, customer=("is", "set")), _Rules(run, "SP"), Counter()
    for row in rows:
        item, customer = run.item(row.get("ItemCode")), run.customer(row.get("CardCode"))
        unit, holds = run.unit(row.get("ItemCode"))
        # a silent skip here is why a run can report "0 written, N scanned"
        if not (customer and item and holds):
            done["unknown CardCode" if not customer else "unknown ItemCode" if not item else "unknown unit"] += 1
            continue

        price_list, kept_in = run.list_of(customer)
        tiers = [tier for tier in _tiers(row, unit, holds) if tier.price > 0]
        dated = [tier for tier in tiers if tier.when == "dated" and not tier.min_qty]
        for tier in tiers:
            name = rules.name(row.get("CardCode"), row.get("ItemCode"), *_tier_key(tier))
            currency = tier.currency or kept_in
            rules.write(
                name,
                {
                    "title": f"SAP Special Price {row.get('CardCode')} {row.get('ItemCode')}"[:140],
                    "apply_on": "Item Code",
                    "applicable_for": "Customer",
                    "customer": customer.name,
                    "rate_or_discount": "Rate",
                    "rate": tier.price,
                    "min_qty": tier.min_qty,
                    "max_qty": tier.max_qty,
                    "valid_from": tier.valid_from,
                    "valid_upto": tier.valid_upto,
                    "priority": PRIORITY_SPECIAL_PRICE[tier.when],
                    # ERPNext gives the rate only in this currency
                    "currency": currency or rules.currency,
                },
                items=[item.name],
            )
            # The phone knows no quantity breaks, and ERPNext's Item Price
            # has no field for one: those are the rule's alone.
            start = _outside(tier, dated) if tier.when == "always" else tier.valid_from or SINCE_EVER
            if tier.min_qty or not start or not kept_in or currency != kept_in:
                continue
            done[prices.write_special(item, price_list, tier.price, name, customer.name, start, tier.valid_upto)] += 1

    dropped = prices.delete_the_rest(rules)
    gone = rules.switch_off_the_rest()
    frappe.db.commit()
    skipped = ", ".join(f"{done[why]} {why}" for why in ("unknown CardCode", "unknown ItemCode", "unknown unit") if done[why])
    return (f"special prices: {done['added'] + done['updated']} item prices written, {dropped} removed, "
            f"{rules.written} rules, {gone} switched off, {len(rows)} scanned"
            + (f" (skipped: {skipped})" if skipped else ""))


def sync_period_volume(run):
    """Period and Volume Discounts: the same prices for everybody on a list."""
    rows = [row for row in run.special_prices if _all_customers(row.get("CardCode"))]
    rules, no_list, foreign = _Rules(run, "PV"), 0, 0
    for row in rows:
        item, number = run.item(row.get("ItemCode")), row.get("PriceListNum")
        unit, holds = run.unit(row.get("ItemCode"))
        if not (item and holds):
            continue
        price_list = run.price_lists.get(number)
        if not price_list:
            # Without its list the price would apply to every customer.
            no_list += 1
            continue

        base = flt(row.get("Price")) / holds
        for tier in _tiers(row, unit, holds):
            if tier.discount > 0:
                worth = {"rate_or_discount": "Discount Percentage", "discount_percentage": tier.discount}
            elif tier.price <= 0 or tier.price == base:
                continue                # the list price itself: nothing to add
            elif tier.currency and tier.currency != run.currencies.get(price_list):
                foreign += 1
                continue
            else:
                worth = {"rate_or_discount": "Rate", "rate": tier.price}
            rules.write(
                rules.name(number, row.get("ItemCode"), *_tier_key(tier)),
                {
                    "title": f"SAP Period/Volume {row.get('ItemCode')}"[:140],
                    "apply_on": "Item Code",
                    "min_qty": tier.min_qty,
                    "max_qty": tier.max_qty,
                    "valid_from": tier.valid_from,
                    "valid_upto": tier.valid_upto,
                    "for_price_list": price_list,
                    # ERPNext refuses a rule in another currency than its list
                    "currency": run.currencies.get(price_list),
                    "priority": PRIORITY_PERIOD_VOLUME[tier.when],
                    **worth,
                },
                items=[item.name],
            )
    gone = rules.switch_off_the_rest()
    frappe.db.commit()
    skipped = ", ".join(filter(None, (
        no_list and f"{no_list} on a price list not in ERPNext",
        foreign and f"{foreign} in another currency than their list has here")))
    return (f"period/volume: {rules.written} rules, {gone} switched off, {len(rows)} scanned"
            + (f" (skipped: {skipped})" if skipped else ""))


# -------------------------------------------------- 2. discount groups
def _together(relation, one, other):
    """What two discounts on the same item come to. SAP keeps how with the
    customer, and takes the lowest unless told otherwise."""
    if relation == "dgrHighestDiscount":
        return max(one, other)
    if relation == "dgrAverageDiscount":
        return (one + other) / 2
    if relation == "dgrDiscountTotals":
        return min(one + other, 100.0)
    if relation == "dgrMultipliedDiscount":
        return 100 - (100 - one) * (100 - other) / 100
    return min(one, other)


def sync_discount_groups(run):
    """Discount Groups — a percentage for a partner over an item group.

    They hang off the business partner in SAP. Newer versions add a window
    of their own, EnhancedDiscountGroups, which can also name a whole
    customer group or everybody; where SAP serves it, it is the full list
    and the partner's own copy is not read as well.
    """
    group_names = {row.get("Number"): row.get("GroupName")
                   for row in run.client.get_all("ItemGroups", params={"$select": "Number,GroupName"})}
    rules, scanned, other = _Rules(run, "DG"), 0, 0

    def group_named(code):
        return run.item_groups.get(_key(group_names.get(cint(code))))

    def write(key, who, relation, lines, date_from=None, date_to=None):
        """The discounts of one customer, customer group or everybody, as
        (what kind, its code, percentage)."""
        nonlocal other
        lines = [line for line in lines if line[2] > 0]
        on_groups = {group_named(code): discount for kind, code, discount in lines if kind == "dgboItemGroups"}
        for kind, code, discount in lines:
            if kind == "dgboItemGroups":
                apply_on, group = "Item Group", group_named(code)
                target = {"item_groups": [group]} if group else None
            elif kind == "dgboItems":
                apply_on, item = "Item Code", run.item(code)
                target = {"items": [item.name]} if item else None
                if item and item.item_group in on_groups:
                    discount = _together(relation, discount, on_groups[item.item_group])
            else:
                other += 1              # by manufacturer or item property
                continue
            if not target:
                continue
            rules.write(
                rules.name(key, kind.replace("dgbo", ""), code),
                {
                    "title": f"SAP Discount Group {key} {code}"[:140],
                    "apply_on": apply_on,
                    "rate_or_discount": "Discount Percentage",
                    "discount_percentage": discount,
                    "valid_from": date_from,
                    "valid_upto": date_to,
                    "priority": PRIORITY_DISCOUNT_GROUP[who["applicable_for"]][apply_on],
                    **who,
                },
                **target,
            )

    def one(customer):
        return {"applicable_for": "Customer", "customer": customer.name,
                "currency": run.list_of(customer)[1] or rules.currency}

    try:
        window = run.client.get_all("EnhancedDiscountGroups")
    except SAPError as e:
        # Only "there is no such thing" sends us to the partners' own copies.
        # Taking a SAP that is away for a moment to mean the same would switch
        # off every discount that is not on a partner.
        if not e.refused:
            raise
        window = None

    if window is not None:
        customer_groups = {row.get("Code"): row.get("Name") for row in run.client.get_all(
            "BusinessPartnerGroups", params={"$select": "Code,Name"})}
        for row in window:
            scanned += 1
            if row.get("Active") == "tNO":
                continue
            who, kind, code = None, row.get("Type"), row.get("ObjectCode")
            if kind == "dgt_AllBPs":
                who = {"applicable_for": ""}
            elif kind == "dgt_CustomerGroup":
                name = run.customer_groups.get(_key(customer_groups.get(cint(code))))
                who = {"applicable_for": "Customer Group", "customer_group": name} if name else None
            elif kind == "dgt_SpecificBP":
                customer = run.customer(code)
                who = one(customer) if customer else None
            if who:
                write(row.get("AbsEntry"), who, row.get("DiscountRelations"), [
                    (line.get("ObjectType"), line.get("ObjectCode"), flt(line.get("Discount")))
                    for line in row.get("DiscountGroupLineCollection") or []
                ], _date(row.get("ValidFrom")), _date(row.get("ValidTo")))
    else:
        for row in run.client.get_all("BusinessPartners", params={
                "$select": "CardCode,DiscountRelations,DiscountGroups", "$filter": "CardType eq 'cCustomer'"}):
            lines = row.get("DiscountGroups") or []
            scanned += len(lines)
            customer = run.customer(row.get("CardCode")) if lines else None
            if customer:
                write(row.get("CardCode"), one(customer), row.get("DiscountRelations"), [
                    (line.get("BaseObjectType"), line.get("ObjectEntry"), flt(line.get("DiscountPercentage")))
                    for line in lines])

    gone = rules.switch_off_the_rest()
    frappe.db.commit()
    detail = (f" ({other} by manufacturer or item property, which ERPNext has no rule for)"
              if other else "")
    return f"discount groups: {rules.written} rules, {gone} switched off, {scanned} scanned{detail}"


# -------------------------------------------------------- orchestrator
TIERS = [
    ("price_lists", sync_price_lists),
    ("item_prices", sync_item_prices),
    ("special_prices", sync_special_prices),
    ("discount_groups", sync_discount_groups),
    ("period_volume", sync_period_volume),
]


def sync_pricing():
    """Run every pricing tier. A tier whose SAP entity is not exposed on
    this install is reported and skipped — it must not take the rest of
    the pricing sync down with it."""
    if not integration_enabled():
        return _("SAP integration is disabled — enable it in SAP Integration Settings first.")

    with single_flight("pricing", fresh=True) as lock:
        if not lock.acquired:
            return _("A pricing sync is already running — try again in a moment.")
        return _sync_pricing()


def _sync_pricing():
    run = _Run()
    results, failures = [], 0
    for label, fn in TIERS:
        try:
            results.append(fn(run))
        except Exception as e:
            failures += 1
            results.append(f"{label}: FAILED ({str(e)[:120]})")
            log_sap("Masters", "Failed", label, message=frappe.get_traceback()[-2000:])
    if run.trouble:
        results.append(f"{len(run.trouble)} not taken: " + "; ".join(run.trouble[:10]))

    summary = " | ".join(results)
    log_sap("Masters", "Failed" if failures else "Warning" if run.trouble else "Success",
            "sync_pricing", message=summary)
    frappe.db.commit()
    return summary


def scheduled_pricing_sync():
    """Kept as an entry point. Pricing is now one of the masters driven by
    masters.scheduled_masters_sync, on its own interval, so a stale
    scheduler row pointing here lands in the same place instead of
    running a second sweep beside it."""
    from stock_addon.stock_addon.sap_integration.masters import scheduled_masters_sync
    scheduled_masters_sync()


@frappe.whitelist()
def discover_entities(keyword=None):
    """List the EntitySets this SAP install exposes.

    Entity naming differs between B1 versions — this is the quickest way
    to find what a tier should actually bind to when a sync reports
    "no matching entity".
    """
    frappe.only_for(("System Manager", "Administrator"))
    names = SAPClient().entity_sets()
    if keyword:
        needle = keyword.lower()
        names = [n for n in names if needle in n.lower()]
    log_sap("Masters", "Success", "$metadata",
            message=f"{len(names)} entity sets: {', '.join(names)}"[:9000])
    return f"{len(names)} entity sets found — full list written to the SAP Integration Log:\n" + \
           ", ".join(names[:60]) + (" …" if len(names) > 60 else "")
