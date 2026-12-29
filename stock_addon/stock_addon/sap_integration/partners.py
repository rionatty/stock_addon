# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Customers and suppliers, between ERPNext and SAP.

SAP keeps both as business partners, told apart by a CardType, so one
description of each kind (Kind) is all that differs here.

SAP is the master, and sending is a switch of its own for each kind. With it
on, a partner made here is created in SAP, and a change made here goes there.
Which side a change came from is told by a third value: what the two last
agreed on, kept with the partner. SAP's value is another one than that: SAP
changed it, and SAP wins. Only ours is: it was changed here.

  - Reading asks SAP for what it changed since yesterday, and for everything
    a few times a day. Only what differs is written.
  - A new partner gets its CardCode at once, and is named after it, so nothing
    is renamed later under a phone that is already selling to it.
  - Partners blocked in SAP are not brought in. With "Blocked partners"
    switched on, one that is here already is disabled, and enabled again.
"""

import json
import re
import zlib
from dataclasses import dataclass
from functools import cached_property

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, today

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    get_settings,
    integration_enabled,
    log_sap,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.directions import switched_off
from stock_addon.stock_addon.sap_integration.lookups import sap_currency
from stock_addon.stock_addon.sap_integration.refusals import explained
from stock_addon.stock_addon.sap_integration.sending import (
    FAILED,
    PENDING,
    SYNCED,
    Flow,
    queue_send,
    register,
    send,
    stamp,
    why_not,
)

ENTITY = "BusinessPartners"
CARDCODE_MAX = 15                       # OCRD.CardCode
CHUNK = 500
FULL_EVERY = 6 * 3600                   # seconds between two readings of everything
LONG = 6 * 3600                         # what the first one may take

SYNC_METHOD = "stock_addon.stock_addon.sap_integration.partners.sync"
CHANGES_METHOD = "stock_addon.stock_addon.sap_integration.partners.send_changes"


@dataclass(frozen=True)
class Kind:
    doctype: str
    card_type: str
    noun: str
    lock: str
    pull: str                           # the switches
    push: str
    prefix: str                         # settings, and what they are when blank
    default_prefix: str
    default_group: str
    group_doctype: str
    group_type: str

    @property
    def low(self):
        return self.doctype.lower()     # customer_name, supplier_group, ...

    @property
    def selling(self):
        return self.doctype == "Customer"


CUSTOMER = Kind(
    doctype="Customer", card_type="cCustomer", noun="Customers", lock="customers",
    pull="sync_customers", push="push_customers", prefix="customer_code_prefix", default_prefix="C",
    default_group="default_customer_group", group_doctype="Customer Group", group_type="bbpgt_CustomerGroup")
SUPPLIER = Kind(
    doctype="Supplier", card_type="cSupplier", noun="Suppliers", lock="suppliers",
    pull="sync_suppliers", push="push_suppliers", prefix="supplier_code_prefix", default_prefix="S",
    default_group="default_supplier_group", group_doctype="Supplier Group", group_type="bbpgt_VendorGroup")
KINDS = {kind.doctype: kind for kind in (CUSTOMER, SUPPLIER)}

# How much of ours SAP can hold. Anything longer would come back shorter, and
# look like a change made there.
LENGTHS = {"name": 100, "tax_id": 32, "mobile_no": 50, "phone": 50, "email_id": 100}
ADDRESS_LENGTHS = {"address_line1": 100, "address_line2": 100, "city": 100, "county": 100, "pincode": 20}
CONTACT = ("mobile_no", "phone", "email_id")
ADDRESS = "address|"                    # how an address is told from the other values


# ------------------------------------------------------------- the codes
def next_code(doctype="Customer"):
    """The next free CardCode, which nobody else is given meanwhile.

    Leads, customers and suppliers are all partners in SAP: one code, one
    partner, whatever it is.
    """
    from stock_addon.stock_addon.sap_integration.masters import _next_code_number

    kind = KINDS[doctype]
    prefix = (get_settings().get(kind.prefix) or kind.default_prefix).strip().upper()
    cache = frappe.cache()
    key = cache.make_key(f"sap_card_code:{prefix}")
    while True:
        # Two phones saving a customer in the same second do not see each
        # other's code in the database yet. The counter does.
        number = cint(cache.incrby(key, 1))
        highest = _next_code_number(prefix) - 1
        if number <= highest:
            number = cint(cache.incrby(key, highest - number + 1))
        code = f"{prefix}{number:05d}"
        if len(code) > CARDCODE_MAX:
            raise SAPError(_("Generated code {0} exceeds SAP's {1}-character CardCode limit — use a "
                             "shorter prefix.").format(code, CARDCODE_MAX))
        if not any(frappe.db.exists(each, code) for each in KINDS):
            return code


def before_partner_insert(doc, method=None):
    """Give a new partner its code while it has no name yet."""
    kind = KINDS[doc.doctype]
    if not integration_enabled(kind.push) or (doc.get("custom_sap_cardcode") or "").strip():
        return
    lead = doc.get("lead_name")
    code = lead and frappe.db.get_value("Lead", lead, "custom_sap_cardcode")
    if code and frappe.db.exists(doc.doctype, {"custom_sap_cardcode": code}):
        code = None
    doc.custom_sap_cardcode = code or next_code(doc.doctype)
    doc.flags.named_after_code = True


def name_partner(doc, method=None):
    """The CardCode is the name too, whatever 'Customer Naming By' says."""
    if doc.flags.named_after_code and not frappe.db.exists(doc.doctype, doc.custom_sap_cardcode):
        doc.name = doc.custom_sap_cardcode


# ---------------------------------------------------------- what is where
def _clean(value):
    return " ".join(str(value or "").split())


def _valid(text, check):
    """The first thing in a field that passes. SAP lets people type
    '0772 123456 / 0701 654321' where Frappe wants one number."""
    parts = (_clean(part) for part in re.split(r"[/;,]|\bor\b", str(text or "")))
    return next((part for part in parts if part and check(part)), "")


def _phone(text):
    from frappe.utils import validate_phone_number
    return _valid(text, validate_phone_number)[:LENGTHS["phone"]]


def _email(text):
    from frappe.utils import validate_email_address
    return _valid(text, validate_email_address)[:LENGTHS["email_id"]]


def _mark(value):
    """A value as it is remembered and compared: short, and always text."""
    if isinstance(value, dict):
        filled = {key: _clean(each).casefold() for key, each in value.items() if _clean(each)}
        return f"{zlib.crc32(json.dumps(filled, sort_keys=True).encode()):08x}" if filled else ""
    if isinstance(value, int | float):
        return str(flt(value, 2)) if value else ""
    return _clean(value)


def _in_range(start, end):
    now = getdate(today())
    return (not start or getdate(start) <= now) and (not end or getdate(end) >= now)


def is_blocked(row):
    """Whether SAP lets nobody sell to it, or buy from it, today."""
    if row.get("Frozen") == "tYES":
        return _in_range(row.get("FrozenFrom"), row.get("FrozenTo"))
    if row.get("Valid") == "tNO":
        return True
    return not _in_range(row.get("ValidFrom"), row.get("ValidTo"))


class _Run:
    """One reading or sending: the lists it needs are fetched once."""

    def __init__(self, kind, client=None):
        self.kind, self.settings = kind, get_settings()
        self.client = client or SAPClient(self.settings)
        self.sending = integration_enabled(kind.push)
        self.details = integration_enabled("sync_partner_details")
        self.with_terms = integration_enabled("sync_payment_terms")
        self.with_limits = kind.selling and integration_enabled("sync_credit_limits")
        self.with_blocked = integration_enabled("sync_blocked_partners")
        self.meta = frappe.get_meta(kind.doctype)
        self.created = self.updated = self.renamed = self.reassigned = self.sent = 0
        self.problems = []

    # ------------------------------------------------- lists read once
    def _list(self, title, read, otherwise):
        """Without this list its field is left as it is. That is no reason to
        go without all the others."""
        try:
            return read()
        except Exception:
            frappe.log_error(title=f"SAP {self.kind.noun}: {title}", message=frappe.get_traceback())
            return otherwise

    @cached_property
    def sales_persons(self):
        from stock_addon.stock_addon.sap_integration.masters import sync_sales_persons
        return self._list("sales persons", lambda: sync_sales_persons(self.client), {})

    @cached_property
    def price_lists(self):
        # Without this every customer falls back to Standard Selling
        # regardless of the list they are on in SAP.
        from stock_addon.stock_addon.sap_integration.pricing import _price_list_map
        return self._list("price lists", lambda: _price_list_map(self.client), {})

    @cached_property
    def sap_groups(self):
        """{SAP's code: its name}"""
        return self._list("groups", lambda: {
            row.get("Code"): (row.get("Name") or "").strip()
            for row in self.client.get_all("BusinessPartnerGroups", params={
                "$select": "Code,Name,Type", "$filter": f"Type eq '{self.kind.group_type}'"})}, {})

    @cached_property
    def groups(self):
        """{SAP's code: the group here}. Made where it is missing."""
        from stock_addon.stock_addon.sap_integration.masters import _ensure_tree_leaf
        kind = self.kind
        found = {code: _ensure_tree_leaf(kind.group_doctype, f"{kind.low}_group_name",
                                         f"parent_{kind.low}_group", name)
                 for code, name in self.sap_groups.items()}
        return {code: name for code, name in found.items() if name}

    @cached_property
    def terms(self):
        return self._list("payment terms", lambda: payment_terms(self.client), {})

    @cached_property
    def countries(self):
        return {(row.code or "").upper(): row.name
                for row in frappe.get_all("Country", fields=["name", "code"]) if row.code}

    @cached_property
    def company(self):
        from stock_addon.stock_addon.sap_integration.lookups import company
        return company()

    @property
    def select(self):
        fields = ("CardCode,CardName,CardType,Currency,SalesPersonCode,Frozen,Valid,FrozenFrom,FrozenTo,"
                  "ValidFrom,ValidTo,GroupCode,PriceListNum")
        if self.details:
            fields += ",FederalTaxID,Phone1,Cellular,EmailAddress,BilltoDefault,ShipToDefault,BPAddresses"
        if self.with_terms:
            fields += ",PayTermsGrpCode"
        if self.with_limits:
            fields += ",CreditLimit"
        return fields

    # ------------------------------------------------- SAP's, in our words
    def theirs(self, row):
        """What cannot be said in our words is left out: a group that could
        not be made here must not move anybody."""
        values = {"name": _clean(row.get("CardName")) or row.get("CardCode")}
        group = self.groups.get(row.get("GroupCode"))
        if group:
            values["group"] = group
        if self.kind.selling:
            price_list = self.price_lists.get(row.get("PriceListNum"))
            if price_list:
                values["price_list"] = price_list
            person = row.get("SalesPersonCode")
            if person in (None, -1):                    # -1 = "No Sales Employee"
                values["sales_person"] = ""
            elif person in self.sales_persons:
                values["sales_person"] = self.sales_persons[person]
        if self.details:
            phone = _phone(row.get("Phone1"))
            values.update(tax_id=_clean(row.get("FederalTaxID")), phone=phone,
                          # Many cards have the one number they have in Phone1.
                          mobile_no=_phone(row.get("Cellular")) or phone,
                          email_id=_email(row.get("EmailAddress")))
            for address in row.get("BPAddresses") or []:
                fields = self._address_here(address)
                if any(fields.values()) and _clean(address.get("AddressName")):
                    values[self._address_key(address)] = fields
        if self.with_terms and row.get("PayTermsGrpCode") in self.terms:
            values["payment_terms"] = self.terms[row.get("PayTermsGrpCode")]
        if self.with_limits:
            values["credit_limit"] = flt(row.get("CreditLimit"), 2)
        if self.with_blocked:
            values["disabled"] = int(is_blocked(row))
        return values

    def _address_here(self, row):
        street = _clean(f"{row.get('StreetNo') or ''} {row.get('Street') or ''}")
        second = _clean(row.get("Block")) or _clean(row.get("BuildingFloorRoom"))
        return {
            "address_line1": street or second, "address_line2": second if street else "",
            "city": _clean(row.get("City")), "county": _clean(row.get("County")),
            "pincode": _clean(row.get("ZipCode")),
            "country": self.countries.get((row.get("Country") or "").upper(), ""),
        }

    @staticmethod
    def _address_key(row):
        shipping = row.get("AddressType") == "bo_ShipTo"
        return f"{ADDRESS}{'Shipping' if shipping else 'Billing'}|{_clean(row.get('AddressName'))}"

    # --------------------------------------------------- what is here
    def load(self, filters):
        """The partners here, with everything SAP can have an opinion on."""
        kind, low = self.kind, self.kind.low
        fields = ["name", f"{low}_name", f"{low}_group", "default_currency", "tax_id", "payment_terms",
                  "disabled", "mobile_no", "email_id", f"{low}_primary_contact", f"{low}_primary_address",
                  "custom_sap_cardcode", "custom_sap_sync_status", "custom_sap_agreed"]
        if kind.selling:
            fields += ["default_price_list", "custom_sap_salesperson"]
        parties = frappe.get_all(kind.doctype, filters=filters, fields=fields)
        by_name = {party.name: party for party in parties}
        for party in parties:
            party.doctype = kind.doctype
            party.agreed = frappe.parse_json(party.custom_sap_agreed or "{}") or {}
            party.addresses, party.team = {}, []
        if not parties:
            return parties
        if kind.selling:
            for row in frappe.get_all(
                    "Sales Team", filters={"parenttype": kind.doctype, "parent": ("in", list(by_name))},
                    fields=["parent", "sales_person", "allocated_percentage"], order_by="idx asc"):
                by_name[row.parent].team.append(row)
        if self.with_limits:
            for row in frappe.get_all(
                    "Customer Credit Limit", fields=["parent", "credit_limit"],
                    filters={"parenttype": kind.doctype, "parent": ("in", list(by_name)),
                             "company": self.company}):
                by_name[row.parent].credit_limit = row.credit_limit
        if self.details:
            self._load_details(parties, by_name)
        return parties

    def _load_details(self, parties, by_name):
        held = f"{self.kind.low}_primary_contact"
        wanted = {party[held] for party in parties if party[held]}
        contacts = {row.name: row for row in frappe.get_all(
            "Contact", filters={"name": ("in", list(wanted))}, fields=["name", *CONTACT])} if wanted else {}
        for party in parties:
            if party[held] in contacts:
                party.update({field: contacts[party[held]][field] for field in CONTACT})
        for row in frappe.db.sql(
                """
                SELECT link.link_name AS party, address.name, address.address_title, address.address_type,
                       address.address_line1, address.address_line2, address.city, address.county,
                       address.pincode, address.country, address.custom_sap_address_name
                FROM `tabDynamic Link` link
                JOIN `tabAddress` address ON address.name = link.parent
                WHERE link.parenttype = 'Address' AND link.link_doctype = %(doctype)s
                  AND link.link_name IN %(names)s AND IFNULL(address.disabled, 0) = 0
                ORDER BY address.creation
                """, {"doctype": self.kind.doctype, "names": tuple(by_name)}, as_dict=True):
            addresses = by_name[row.party].addresses
            shipping = row.address_type == "Shipping"
            title = row.custom_sap_address_name or (_clean(row.address_title) or row.name)[:50]
            stem, number = f"{ADDRESS}{'Shipping' if shipping else 'Billing'}|", 1
            key = stem + title
            while key in addresses:
                number += 1
                key = f"{stem}{title[:46]} {number}"
            addresses[key] = row

    def ours(self, party):
        low = self.kind.low
        values = {"name": party[f"{low}_name"], "group": party[f"{low}_group"], "tax_id": party.tax_id,
                  "payment_terms": party.payment_terms, "disabled": cint(party.disabled),
                  "credit_limit": flt(party.get("credit_limit"), 2)}
        values.update({field: party.get(field) for field in CONTACT})
        if self.kind.selling:
            values["price_list"] = party.default_price_list
            values["sales_person"] = self._rep(party)
        values.update({key: {field: row[field] for field in
                             ("address_line1", "address_line2", "city", "county", "pincode", "country")}
                       for key, row in party.addresses.items()})
        return {field: str(value or "")[:LENGTHS[field]] if field in LENGTHS else value
                for field, value in values.items()}

    def _rep(self, party):
        """The Sales Team is what the app and the orders read. Where SAP alone
        decides, it is one rep with all of it, or it is put right."""
        if not party.team:
            return ""
        first = party.team[0]
        whole = len(party.team) == 1 and flt(first.allocated_percentage) == 100
        if not self.sending and not (whole and party.custom_sap_salesperson == first.sales_person):
            return ""
        return first.sales_person

    # -------------------------------------------------- comparing the two
    def merge(self, theirs, ours, agreed):
        """(what to change here, what to change in SAP), by field."""
        here, there = {}, {}
        for field, sap in theirs.items():
            mine = ours.get(field)
            if _mark(sap) == _mark(mine):
                continue
            known, before = field in agreed, agreed.get(field)
            if known and _mark(sap) == before and self.sending:
                there[field] = mine                     # only we changed it
            elif _mark(sap):
                here[field] = sap
            elif known and before and field != "sales_person":
                here[field] = sap                       # SAP took it away
            elif self.sending and not known and field != "disabled":
                there[field] = mine                     # SAP never had one
        if self.details and self.sending:
            there.update({key: value for key, value in ours.items()
                          if key.startswith(ADDRESS) and key not in theirs and key not in agreed})
        return here, there

    def reconcile(self, row, party):
        """Make one partner the same on both sides. True if anything changed."""
        theirs = self.theirs(row)
        self._pair_addresses(theirs, party)
        ours = self.ours(party)
        here, there = self.merge(theirs, ours, party.agreed)
        # An address SAP no longer has. Ours may be on old documents.
        gone = [key for key in party.addresses if row.get("BPAddresses") is not None
                and key in party.agreed and key not in theirs]

        changes = self.to_sap(there, row)
        if changes:
            self.client.patch(ENTITY, row["CardCode"], changes)
            self.sent += 1
        agreed = {field: _mark(value) for field, value in theirs.items()}
        agreed.update({field: _mark(value) for field, value in there.items()})
        self.write(party, here, row, agreed, there)
        for key in gone:
            frappe.db.set_value("Address", party.addresses[key].name, "disabled", 1)
        return bool(here or there or gone)

    def _pair_addresses(self, theirs, party):
        """An address typed in on both sides before they were connected."""
        for key, fields in theirs.items():
            if not key.startswith(ADDRESS) or key in party.addresses:
                continue
            stem = key.rsplit("|", 1)[0]
            twin = next((other for other, row in party.addresses.items()
                         if other.startswith(stem) and other not in theirs and not row.custom_sap_address_name
                         and _mark({"1": row.address_line1, "2": row.city})
                         == _mark({"1": fields["address_line1"], "2": fields["city"]})), None)
            if twin:
                party.addresses[key] = party.addresses.pop(twin)

    # --------------------------------------------------- writing it here
    def write(self, party, here, row, agreed, there=None):
        low, there = self.kind.low, there or {}
        columns = {"name": f"{low}_name", "group": f"{low}_group", "price_list": "default_price_list",
                   "tax_id": "tax_id", "payment_terms": "payment_terms", "disabled": "disabled"}
        values = {columns[field]: value for field, value in here.items() if field in columns}
        # never clobber a currency that is already set — changing the
        # billing currency under existing ledger entries breaks postings
        currency = (row.get("Currency") or "").strip()
        if len(currency) == 3 and not party.default_currency:       # '##' = any currency
            values["default_currency"] = currency
        person = here.get("sales_person") or there.get("sales_person")
        if person and party.custom_sap_salesperson != person:
            values["custom_sap_salesperson"] = person
        if party.custom_sap_cardcode != row["CardCode"]:
            values["custom_sap_cardcode"] = row["CardCode"]
        if party.custom_sap_sync_status != SYNCED:
            values["custom_sap_sync_status"] = SYNCED
        if agreed != party.agreed:
            values["custom_sap_agreed"] = json.dumps(agreed, sort_keys=True)
        if values:
            frappe.db.set_value(self.kind.doctype, party.name, values, update_modified=False)

        if here.get("sales_person"):
            from stock_addon.stock_addon.sap_integration.masters import _set_customer_sales_team
            self.reassigned += _set_customer_sales_team(party.name, here["sales_person"])
        if "credit_limit" in here:
            self._write_limit(party.name, here["credit_limit"])
        if any(field in here for field in CONTACT):
            self._write_contact(party, here)
        for key in (key for key in here if key.startswith(ADDRESS)):
            self._write_address(party, key, here[key], row)
        for key in (key for key in there if key.startswith(ADDRESS)):
            if not party.addresses[key].custom_sap_address_name:
                frappe.db.set_value("Address", party.addresses[key].name, "custom_sap_address_name",
                                    key.rsplit("|", 1)[1], update_modified=False)

    def _write_limit(self, name, limit):
        """Written as a row: saving the customer would refuse a limit below
        what is owed already, and in SAP that is an ordinary thing."""
        which = {"parenttype": self.kind.doctype, "parent": name, "company": self.company}
        held = frappe.db.get_value("Customer Credit Limit", which, "name")
        if held:
            frappe.db.set_value("Customer Credit Limit", held, "credit_limit", limit, update_modified=False)
        elif limit:
            frappe.get_doc(dict(which, doctype="Customer Credit Limit", parentfield="credit_limits",
                                credit_limit=limit, idx=1)).insert(ignore_permissions=True)

    def _write_contact(self, party, here):
        low = self.kind.low
        now = {field: (here[field] if field in here else party.get(field)) or "" for field in CONTACT}
        held = party[f"{low}_primary_contact"]
        if held:
            contact = frappe.get_doc("Contact", held)
        else:
            contact = frappe.new_doc("Contact")
            contact.first_name = party[f"{low}_name"]
            contact.is_primary_contact = 1
            contact.append("links", {"link_doctype": self.kind.doctype, "link_name": party.name})
        numbers = {}
        if now["mobile_no"]:
            numbers.setdefault(now["mobile_no"], {})["is_primary_mobile_no"] = 1
        if now["phone"]:
            numbers.setdefault(now["phone"], {})["is_primary_phone"] = 1
        # what somebody added to the contact here stays on it
        for row in contact.get("phone_nos") or []:
            if not (row.is_primary_phone or row.is_primary_mobile_no):
                numbers.setdefault(row.phone, {})
        emails = {now["email_id"]: {"is_primary": 1}} if now["email_id"] else {}
        for row in contact.get("email_ids") or []:
            if not row.is_primary:
                emails.setdefault(row.email_id, {})
        contact.set("phone_nos", [dict(flags, phone=number) for number, flags in numbers.items()])
        contact.set("email_ids", [dict(flags, email_id=email) for email, flags in emails.items()])
        contact.flags.from_sap = contact.flags.ignore_mandatory = True
        contact.save(ignore_permissions=True)
        frappe.db.set_value(self.kind.doctype, party.name, {
            f"{low}_primary_contact": contact.name, "mobile_no": now["mobile_no"],
            "email_id": now["email_id"]}, update_modified=False)

    def _write_address(self, party, key, fields, row):
        low, (_kind, address_type, title) = self.kind.low, key.split("|", 2)
        held = party.addresses.get(key)
        if held:
            address = frappe.get_doc("Address", held.name)
        else:
            address = frappe.new_doc("Address")
            address.address_title, address.address_type = party[f"{low}_name"], address_type
            address.append("links", {"link_doctype": self.kind.doctype, "link_name": party.name})
            default = "ShipToDefault" if address_type == "Shipping" else "BilltoDefault"
            if _clean(row.get(default)) == title:
                address.set("is_shipping_address" if address_type == "Shipping" else "is_primary_address", 1)
        address.update(fields)
        address.custom_sap_address_name = title
        # SAP's address can be without a town, or a country.
        address.flags.from_sap = address.flags.ignore_mandatory = True
        address.save(ignore_permissions=True)
        if address.is_primary_address and not party[f"{low}_primary_address"]:
            from frappe.contacts.doctype.address.address import get_address_display
            party[f"{low}_primary_address"] = address.name
            frappe.db.set_value(self.kind.doctype, party.name, {
                f"{low}_primary_address": address.name,
                "primary_address": get_address_display(address.as_dict())}, update_modified=False)

    # ---------------------------------------------------- writing it there
    def to_sap(self, values, row=None):
        """Our words as SAP says them. What it has no word for is left out."""
        payload = {}
        plain = {"name": "CardName", "tax_id": "FederalTaxID", "mobile_no": "Cellular", "phone": "Phone1",
                 "email_id": "EmailAddress", "credit_limit": "CreditLimit"}
        for field, value in values.items():
            if field in plain:
                payload[plain[field]] = value if field == "credit_limit" else (value or "")
        for field, name, known in (("group", "GroupCode", self.sap_groups),
                                   ("price_list", "PriceListNum", self.price_lists if self.kind.selling else {}),
                                   ("payment_terms", "PayTermsGrpCode", self.terms if self.with_terms else {})):
            if values.get(field):
                code = next((code for code, each in known.items()
                             if each and _clean(each).casefold() == _clean(values[field]).casefold()), None)
                if code is not None:
                    payload[name] = code
        if values.get("sales_person"):
            code = frappe.db.get_value("Sales Person", values["sales_person"], "custom_sap_sales_employee_code")
            if cint(code):
                payload["SalesPersonCode"] = cint(code)
        if "disabled" in values:
            blocked = bool(values["disabled"])
            payload.update(Frozen="tYES" if blocked else "tNO", Valid="tNO" if blocked else "tYES")
        addresses = [self._address_there(key, fields, row) for key, fields in values.items()
                     if key.startswith(ADDRESS)]
        if addresses:
            payload["BPAddresses"] = addresses
        return payload

    def _address_there(self, key, fields, row):
        _kind, address_type, title = key.split("|", 2)
        cut = {field: _clean(fields.get(field))[:length] for field, length in ADDRESS_LENGTHS.items()}
        line = {"AddressName": title, "AddressType": "bo_ShipTo" if address_type == "Shipping" else "bo_BillTo",
                "Street": cut["address_line1"], "StreetNo": "", "Block": cut["address_line2"],
                "City": cut["city"], "County": cut["county"], "ZipCode": cut["pincode"]}
        country = next((code for code, name in self.countries.items() if name == fields.get("country")), None)
        if country:
            line["Country"] = country
        # One SAP has already is told by its row; without that it adds another.
        for held in (row or {}).get("BPAddresses") or []:
            if self._address_key(held) == key:
                line.update(RowNum=held.get("RowNum"), BPCode=row["CardCode"])
        return line

    # --------------------------------------------------------- one of SAP's
    def take(self, row, party):
        """Bring one of SAP's partners in, or up to date."""
        code = row["CardCode"]
        if (party and party.custom_sap_sync_status in (PENDING, FAILED) and not party.agreed
                and not self._same_name(row, party)):
            # Entered in SAP with a number we had given to a new one here.
            _rename(self.kind.doctype, party.name, next_code(self.kind.doctype), recode=True)
            party = None
        if party and party.name != code and not frappe.db.exists(self.kind.doctype, code):
            # SAP CardCode is the identity — make it the ERPNext docname too.
            try:
                _rename(self.kind.doctype, party.name, code)
                party.name = code
                self.renamed += 1
            except Exception:
                frappe.log_error(title=f"SAP: {party.name} could not be renamed to {code}",
                                 message=frappe.get_traceback())
        if party:
            self.updated += self.reconcile(row, party)
        else:
            self._create(row)
            self.created += 1

    def _same_name(self, row, party):
        return (_clean(party[f"{self.kind.low}_name"])[:LENGTHS["name"]].casefold()
                == _clean(row.get("CardName")).casefold())

    def _create(self, row):
        from stock_addon.stock_addon.sap_integration.masters import _first_leaf

        kind, low, theirs = self.kind, self.kind.low, self.theirs(row)
        currency = (row.get("Currency") or "").strip()
        group = theirs.get("group") or self.settings.get(kind.default_group) or _first_leaf(kind.group_doctype)
        values = {
            "doctype": kind.doctype, f"{low}_name": theirs["name"], f"{low}_type": "Company",
            f"{low}_group": group, "custom_sap_cardcode": row["CardCode"],
            "default_currency": currency if len(currency) == 3 else None,
            "tax_id": theirs.get("tax_id"), "payment_terms": theirs.get("payment_terms"),
            "custom_sap_sync_status": SYNCED,
        }
        if kind.selling:
            person = theirs.get("sales_person")
            values.update({
                "territory": self.settings.default_territory or _first_leaf("Territory"),
                "custom_sap_salesperson": person, "default_price_list": theirs.get("price_list"),
                # the table the app, the Customers tab and Sales Orders read
                "sales_team": [{"sales_person": person, "allocated_percentage": 100}] if person else [],
            })
        doc = frappe.get_doc(values)
        doc.flags.from_sap = doc.flags.ignore_mandatory = True
        # set_name pins the docname to the SAP CardCode, bypassing the
        # site's "Customer Naming By" setting entirely
        doc.insert(ignore_permissions=True, set_name=row["CardCode"])
        party = self.load({"name": doc.name})[0]
        here, _there = self.merge(theirs, self.ours(party), {})
        self.write(party, here, row, {field: _mark(value) for field, value in theirs.items()})


def _rename(doctype, old, new, recode=False):
    from frappe.model.rename_doc import rename_doc
    if recode:
        frappe.db.set_value(doctype, old, "custom_sap_cardcode", new, update_modified=False)
    rename_doc(doctype=doctype, old=old, new=new, ignore_permissions=True, show_alert=False,
               rebuild_search=False)


# --------------------------------------------------------- payment terms
def payment_terms(client):
    """{SAP's number for the terms: Payment Terms Template}. Made here where
    missing; one of the same name is taken as it is."""
    held = {row.custom_sap_group_number: row.name for row in frappe.get_all(
        "Payment Terms Template", filters={"custom_sap_group_number": ("is", "set")},
        fields=["name", "custom_sap_group_number"])}
    found = {}
    for row in client.get_all("PaymentTermsTypes", params={
            "$select": "GroupNumber,PaymentTermsGroupName,NumberOfAdditionalDays,NumberOfAdditionalMonths,"
                       "StartFrom"}):
        number, name = row.get("GroupNumber"), _clean(row.get("PaymentTermsGroupName"))
        if number is None or not name:
            continue
        template = held.get(str(number))
        if not template:
            template = frappe.db.get_value("Payment Terms Template", name, "name") or _make_terms(name, row)
            frappe.db.set_value("Payment Terms Template", template, "custom_sap_group_number", str(number),
                                update_modified=False)
        found[number] = template
    return found


def _make_terms(name, row):
    days, months = cint(row.get("NumberOfAdditionalDays")), cint(row.get("NumberOfAdditionalMonths"))
    term = {"invoice_portion": 100, "due_date_based_on": "Day(s) after invoice date",
            "credit_days": days + 30 * months}
    if row.get("StartFrom") == "pdt_MonthEnd":
        term["due_date_based_on"] = "Day(s) after the end of the invoice month"
        if months and not days:
            term.update(due_date_based_on="Month(s) after the end of the invoice month", credit_days=0,
                        credit_months=months)
    return frappe.get_doc({"doctype": "Payment Terms Template", "template_name": name,
                           "terms": [term]}).insert(ignore_permissions=True).name


# --------------------------------------------------------------- reading
def sync(doctype, everything=True, tell=None):
    """Bring in what SAP has, or only what it changed since yesterday."""
    kind = KINDS[doctype]
    with single_flight(kind.lock, fresh=True) as lock:
        if not lock.acquired:
            return _("A {0} sync is already running — try again in a moment.").format(kind.low)
        message = _sync(_Run(kind), everything, lock)
    if everything:
        cache = frappe.cache()
        cache.set(cache.make_key(f"sap_partners_read:{doctype}"), 1, ex=FULL_EVERY)
    if tell:
        frappe.publish_realtime("msgprint", message, user=tell)
    return message


def _sync(run, everything, lock):
    kind = run.kind
    which = f"CardType eq '{kind.card_type}'"
    if not everything:
        since = f"'{add_days(today(), -1)}'"
        which += f" and (UpdateDate ge {since} or CreateDate ge {since})"
    rows = run.client.get_all(ENTITY, params={
        "$select": run.select, "$filter": which, "$orderby": "CardCode asc"})
    # The lists it needs can make records here; those stay, whatever follows.
    for name, wanted in (("groups", True), ("sales_persons", kind.selling), ("price_lists", kind.selling),
                         ("terms", run.with_terms)):
        if wanted and rows:
            getattr(run, name)
    frappe.db.commit()

    for start in range(0, len(rows), CHUNK):
        lock.extend()
        chunk = [row for row in rows[start:start + CHUNK] if (row.get("CardCode") or "").strip()]
        by_code, unlinked = _known(run, chunk)
        for row in chunk:
            code = row["CardCode"]
            party = by_code.get(code)
            if run.with_blocked and party:
                pass
            elif is_blocked(row) if run.with_blocked else (
                    row.get("Frozen") == "tYES" or row.get("Valid") == "tNO"):
                continue
            party = party or _claim(unlinked, code, _clean(row.get("CardName")))
            try:
                run.take(row, party)
                frappe.db.commit()
            except Exception as e:
                frappe.db.rollback()
                if isinstance(e, SAPError) and not e.refused:
                    raise                       # SAP is not there: for none of them
                run.problems.append(f"{code}: {str(e)[:300]}")
    return _report(run, len(rows), everything)


def _known(run, chunk):
    """Who of these is here: {CardCode: partner}, and {name: partner} for the
    ones made before SAP was connected.

    One of those is taken for SAP's only while it belongs to no other card:
    SAP allows two partners of the same name.
    """
    codes = [row["CardCode"] for row in chunk]
    by_code = {party.custom_sap_cardcode: party
               for party in run.load({"custom_sap_cardcode": ("in", codes)})}
    new = [row for row in chunk if row["CardCode"] not in by_code]
    names = [name for row in new for name in (row["CardCode"], _clean(row.get("CardName"))) if name]
    called, unlinked = f"{run.kind.low}_name", {}
    # Named by a number of their own here, they are known by what they are called.
    for field in ("name", called) if names else ():
        for party in run.load({field: ("in", names)}):
            if not (party.custom_sap_cardcode or "").strip():
                unlinked.setdefault(_clean(party[field]).casefold(), party)
    return by_code, unlinked


def _claim(unlinked, *names):
    """The first of these that nobody has taken yet."""
    for name in names:
        party = unlinked.get(name.casefold())
        if party and not frappe.db.get_value(party.doctype, party.name, "custom_sap_cardcode"):
            return party
    return None


def _report(run, scanned, everything):
    kind = run.kind
    message = _("{0} synced from SAP: {1} created, {2} updated, {3} renamed to their SAP CardCode, "
                "{4} scanned").format(_(kind.noun), run.created, run.updated, run.renamed, scanned)
    if kind.selling:
        message += ", " + _("{0} put on a sales person's round").format(run.reassigned)
    if run.sent:
        message += ", " + _("{0} changed in SAP").format(run.sent)
    if run.problems:
        message += ". " + _("{0} could not be brought in — see the SAP Integration Log.").format(
            len(run.problems))
        from stock_addon.stock_addon.sap_integration.document_pull import once_every
        seen = zlib.crc32("".join(sorted(run.problems)).encode())
        if everything or once_every(f"partners:{seen}", FULL_EVERY):
            log_sap("Masters", "Failed", ENTITY, message=_("{0} that could not be brought in:").format(
                _(kind.noun)) + "\n" + "\n".join(run.problems[:50]))
    # Every few minutes there is mostly nothing to say.
    if everything or run.created or run.updated or run.renamed:
        log_sap("Masters", "Success", ENTITY, message=message)
    frappe.db.commit()
    return message


def tick(doctype):
    """The scheduled reading. Everything takes too long for that worker when
    there are thousands of them, so it is left to a long one."""
    cache = frappe.cache()
    if cache.get(cache.make_key(f"sap_partners_read:{doctype}")):
        return sync(doctype, everything=False)
    if cache.set(cache.make_key(f"sap_partners_asked:{doctype}"), 1, nx=True, ex=3600):
        frappe.enqueue(SYNC_METHOD, queue="long", timeout=LONG, doctype=doctype)


def sync_now(doctype):
    """The button. Nobody's browser waits while thousands are read."""
    frappe.enqueue(SYNC_METHOD, queue="long", timeout=LONG, doctype=doctype, tell=frappe.session.user)
    return _("{0} are being read from SAP. A message says so when it is done, and the SAP Integration Log "
             "has the result.").format(_(KINDS[doctype].noun))


# --------------------------------------------------------------- sending
def put_partner(doc, afresh=False):
    """Create a partner in SAP, or bring the one it has there up to date."""
    kind = KINDS[doc.doctype]
    run = _Run(kind)
    run.sending = True
    party = run.load({"name": doc.name})[0]
    code = (party.custom_sap_cardcode or "").strip()
    there = run.client.get_one(ENTITY, code, run.select) if code else None
    if there and (there.get("CardType") not in (kind.card_type, "cLid")
                  or not (party.agreed or run._same_name(there, party))):
        there, code = None, ""                  # the number is somebody else's there
    if not there:
        while not code or run.client.get_one(ENTITY, code, "CardCode"):
            code = next_code(kind.doctype)
        if party.name != code:
            _rename(kind.doctype, party.name, code, recode=True)
            doc.name = party.name = party.custom_sap_cardcode = doc.custom_sap_cardcode = code
            frappe.db.commit()                  # before SAP has it by that name
        _create_there(run, party)
        return code, code

    if there.get("CardType") == "cLid":
        run.client.patch(ENTITY, code, {"CardType": kind.card_type})
    run.reconcile(there, party)
    return code, code


def _create_there(run, party):
    kind, ours = run.kind, run.ours(party)
    wanted = ["name", "group"] + (["price_list", "sales_person"] if kind.selling else [])
    wanted += ["tax_id", *CONTACT] if run.details else []
    wanted += ["payment_terms"] if run.with_terms else []
    wanted += ["credit_limit"] if run.with_limits else []
    values = {field: ours[field] for field in wanted if ours.get(field)}
    if run.details:
        values.update({key: value for key, value in ours.items() if key.startswith(ADDRESS)})
    code = party.custom_sap_cardcode
    payload = {"CardCode": code, "CardType": kind.card_type, **run.to_sap(values)}
    if party.default_currency:
        payload["Currency"] = sap_currency(party.default_currency)
    run.client.post(ENTITY, payload)
    run.write(party, {}, {"CardCode": code}, {field: _mark(value) for field, value in values.items()}, values)


def send_changes(doctype, docname):
    """What was changed here, to SAP."""
    kind = KINDS[doctype]
    with single_flight(f"send:{doctype}:{docname}", seconds=180) as lock:
        if not lock.acquired:
            return
        run = _Run(kind)
        party = next(iter(run.load({"name": docname})), None)
        if not run.sending or not party or not party.agreed:
            return                              # not there yet, and then it goes as a whole
        ours = run.ours(party)
        if not any(_mark(ours.get(field)) != before for field, before in party.agreed.items()) and not any(
                key not in party.agreed for key in party.addresses):
            return
        doc = frappe.get_doc(doctype, docname)
        try:
            row = run.client.get_one(ENTITY, party.custom_sap_cardcode, run.select)
            if not row:
                raise SAPError(f"SAP has no business partner {party.custom_sap_cardcode}.")
            run.reconcile(row, party)
        except Exception as e:
            frappe.db.rollback()
            # It is sent again with whatever else failed.
            stamp(doc, FAILED)
            log_sap("Push", "Failed", ENTITY, doctype, docname, party.custom_sap_cardcode,
                    f"The change to {docname} did not reach SAP. {explained(e)}")
        else:
            if run.sent:
                log_sap("Push", "Success", ENTITY, doctype, docname, party.custom_sap_cardcode,
                        f"{docname} was changed here, and SAP has it now")
        frappe.db.commit()


def card_code(doctype, name):
    """The partner's CardCode, for a document that names it. One that is not
    in SAP yet goes there first, where that is switched on."""
    kind = KINDS[doctype]
    code, agreed = frappe.db.get_value(doctype, name, ["custom_sap_cardcode", "custom_sap_agreed"]) or (None, None)
    sending = integration_enabled(kind.push)
    if code and (agreed or not sending):
        return code
    if sending:
        if send(doctype, name):
            return frappe.db.get_value(doctype, name, "custom_sap_cardcode")
        raise SAPError(f"{doctype} '{name}' is not in SAP yet, and could not be sent there. "
                       + (why_not(doctype, name) or "The SAP Integration Log says why."))
    raise SAPError(
        f"{doctype} '{name}' has no SAP CardCode. Run 'Sync {kind.noun}' in SAP Integration Settings, or "
        f"switch on sending {kind.noun.lower()} to SAP there.")


# ----------------------------------------------------------------- hooks
def on_partner_insert(doc, method=None):
    queue_send(doc)


def on_partner_update(doc, method=None):
    if not doc.flags.in_insert and not doc.flags.from_sap:
        _changed(doc.doctype, doc.name)


def on_detail_update(doc, method=None):
    """An address or a contact, which can belong to several of them."""
    if doc.flags.from_sap or not integration_enabled("sync_partner_details"):
        return
    for link in doc.get("links") or []:
        if link.link_doctype in KINDS:
            _changed(link.link_doctype, link.link_name)


def _changed(doctype, name):
    if not integration_enabled(KINDS[doctype].push):
        return
    if frappe.db.get_value(doctype, name, "custom_sap_sync_status") != SYNCED:
        return                                  # it is on its way there anyway
    frappe.enqueue(CHANGES_METHOD, queue="short", enqueue_after_commit=True, doctype=doctype, docname=name)


def _not_sent(kind, doc):
    return switched_off(kind.push, doc.doctype) or (
        _("{0} is disabled.").format(doc.name) if cint(doc.disabled) else None)


def _register(kind):
    register(Flow(
        doctype=kind.doctype,
        label=kind.doctype,
        endpoint=lambda doc: ENTITY,
        build=None,
        automatic=lambda doc: integration_enabled(kind.push) and not doc.flags.from_sap,
        filters={},
        put=put_partner,
        blocked=lambda doc: _not_sent(kind, doc),
        cancels=False,
    ))


for _kind in KINDS.values():
    _register(_kind)
