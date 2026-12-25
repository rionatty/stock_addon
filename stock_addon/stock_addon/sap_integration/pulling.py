# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Bringing documents in from SAP: each one once, and none left behind.

What becomes of an invoice, a payment or a transfer is decided where that
document belongs (document_pull.py, stock_pull.py, purchasing.py and so on).
Each of them registers a Stream. This is the part that is the same for all:

  * Asking is cheap. A poll asks SAP for its newest DocEntry — one row — and
    fetches only what is above the mark it last reached. In the steady state,
    where nothing has happened, that one row is the whole cost however many
    documents SAP holds.

  * The mark always moves on, so a document that cannot be imported never
    holds up the ones after it.

  * And it is not lost. The failure is in the log under its DocEntry, and it
    is tried again from there: after a few minutes, then at growing intervals,
    in the end once a day until it comes in. Most failures are something
    missing here — an item, a customer, a mapping — and come right by
    themselves once somebody adds it.

  * A document is imported entirely or not at all. One that inserts and then
    fails to submit would otherwise stay behind as a draft carrying SAP's
    DocEntry, which every later run takes for "already here".
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    get_settings,
    log_sap,
)
from stock_addon.stock_addon.sap_integration.sending import RESEND_AFTER

DEFAULT_SCAN = 100
SETTINGS = "SAP Integration Settings"
POSITIONS = "SAP Sync Position"


class Skip(Exception):
    """Not a document for importing, now or later. The message says why."""


# ------------------------------------------- what ERPNext need not agree to
@contextmanager
def whoever_it_is_with():
    """ERPNext takes nothing for a customer or supplier who is disabled, not
    even a cancellation. SAP's document stands all the same: somebody was
    blocked over there after they had bought."""
    before = frappe.flags.ignore_party_validation
    frappe.flags.ignore_party_validation = True
    try:
        yield
    finally:
        frappe.flags.ignore_party_validation = before


# The checks of ERPNext's that ask whether something should be done at all.
# They only refuse; none of them works anything out that is needed later.
_SHOULD_IT = (
    "check_credit_limit",                       # may they still buy on credit
    "ensure_supplier_is_not_blocked",           # may anything be bought there, or paid
    "validate_items",                           # is this an item that is sold, or bought
    "validate_for_duplicate_items",             # may it be there twice
    "so_required", "so_dn_required",            # should there have been an order or a delivery first
    "po_required", "pr_required",               # the same for an order or a goods receipt
    "validate_selling_price",                   # is it sold below cost
    "validate_rate_with_reference_doc",         # is it the price that was ordered
    "validate_exchange_rate_with_purchase_receipt",     # and the rate of that day
    "validate_minimum_order_qty",
    "validate_budget",                          # is there money for it
    "validate_inspection",                      # were the goods inspected first
    "validate_putaway_capacity",                # and is there room for them
    "validate_supplier_invoice",                # has the supplier used that number before
    "validate_raw_materials_exists",            # do the goods made come with their materials
    "check_if_operations_completed",            # was every step of the work reported
    "validate_component_and_quantities",        # is it what the bill of materials says
    "validate_work_order_status",               # may it be taken back from finished work
)
# And what it would work out from its own settings, where SAP has said what it
# is: the materials of an order, the batch of what was made, what was lost.
_SAID_THERE = (
    "set_required_items",
    "enable_auto_reserve_stock",
    "create_serial_no_batch_no",
    "validate_finished_good_serial_batch_for_work_order",
    "set_process_loss_qty",
)


@contextmanager
def as_decided_in_sap(doc):
    """Have ERPNext take a copy of something SAP has done already. All of that
    was decided over there; refused here, the document would only be missing."""
    here = [name for name in _SHOULD_IT + _SAID_THERE if callable(getattr(doc, name, None))]
    doc.__dict__.update(dict.fromkeys(here, _decided_in_sap))
    try:
        yield doc
    finally:
        for name in here:
            doc.__dict__.pop(name, None)


def enter(doc, submit="submit"):
    """Save and submit such a copy."""
    doc.flags.ignore_permissions = True
    with as_decided_in_sap(doc):
        doc.insert(ignore_permissions=True)
        getattr(doc, submit)()


def _decided_in_sap(*args, **kwargs):
    """Stands in for the document's own checks. Not a lambda: a webhook puts
    the whole document in a job, and those are pickled."""


# ----------------------------------------------------- what there is to read
@dataclass(frozen=True)
class Source:
    """One kind of document in SAP, as far as reading it goes."""

    entity: str
    # Most are numbered DocEntry and DocNum. Not all of them.
    key: str = "DocEntry"
    number: str = "DocNum"
    # A $filter for what can be told apart over there. The rest is not fetched.
    only: str = ""


def _source(entity):
    return entity if isinstance(entity, Source) else Source(entity)


@dataclass(frozen=True)
class Stream:
    """Documents that are entered in SAP and copied here."""

    source: Source
    on: Callable                          # () -> is it switched on
    # row -> (doctype, name) of what it became here. Raises Skip for one that
    # should never come in, anything else for one that cannot come in yet.
    handle: Callable
    # What others refer to comes in before them: an order before its invoice.
    order: int
    # Where it has got to. The first three keep that on the settings; the
    # others in a SAP Sync Position of their own.
    mark: str = ""
    # () -> how many came in. Now and then, for what becomes ready to be copied
    # long after it was entered: that is not above the mark any more.
    later: Callable | None = None

    @property
    def position(self):
        return self.mark or self.source.entity


@dataclass(frozen=True)
class Followed:
    """Documents that are cancelled here once SAP cancels them."""

    source: Source
    doctype: str
    # Cancelled in this order: a payment before the invoice it pays.
    order: int
    which: dict | None = None             # which of that doctype
    # The $filter for those that were. Or, where SAP does not mark them, how
    # to tell: (client, how many to look at) -> {DocEntry: number}.
    cancelled: str | Callable = "Cancelled eq 'tYES'"
    prefix: str = ""                      # see sending.Flow
    # One of SAP's can be several here: GI-17001, GI-17001/2, GI-17001/3.
    several: bool = False
    # And one of ours several there, "GI-17001 GR-16004". How such a number
    # looks, for LIKE.
    together: str = ""


_STREAMS: list[Stream] = []
_FOLLOWED: list[Followed] = []


def register_stream(stream):
    _STREAMS.append(stream)


def register_followed(followed):
    _FOLLOWED.append(followed)


def _load():
    # Importing the modules is what registers them.
    from stock_addon.stock_addon.sap_integration import (  # noqa: F401
        accounts,
        banking,
        document_pull,
        landed_costs,
        production,
        purchasing,
        sales_pull,
        stock_moves,
    )


def streams():
    _load()
    return sorted(_STREAMS, key=lambda stream: stream.order)


def followed():
    _load()
    return sorted(_FOLLOWED, key=lambda one: one.order)


def scan_limit(settings=None):
    return max(10, min(500, cint((settings or get_settings()).get("pull_scan_limit")) or DEFAULT_SCAN))


# -------------------------------------------------------------- the mark
# Started, but SAP held none of these documents yet. Not 0, which is a site
# where the sync has never run.
NOTHING_YET = -1


def get_mark(where):
    if not _on_settings(where):
        return cint(frappe.db.get_value(POSITIONS, where, "docentry"))
    # Straight from the table: the cached settings can be a minute old.
    return cint(frappe.db.get_single_value(SETTINGS, where, cache=False))


def set_mark(where, value):
    if cint(value) == get_mark(where):
        return
    if not _on_settings(where):
        if frappe.db.exists(POSITIONS, where):
            frappe.db.set_value(POSITIONS, where, "docentry", cint(value))
        else:
            frappe.get_doc({"doctype": POSITIONS, "entity": where, "docentry": cint(value)}).insert(
                ignore_permissions=True)
        return
    # update_modified would tell whoever has the settings open that somebody
    # else changed them, every time a document comes in.
    frappe.db.set_single_value(SETTINGS, where, cint(value), update_modified=False)
    frappe.clear_document_cache(SETTINGS, SETTINGS)


def _on_settings(where):
    return bool(frappe.get_meta(SETTINGS).get_field(where))


def newest_docentry(client, entity):
    """The highest DocEntry SAP holds — one row, the cheapest question that
    can be asked of a document table."""
    source = _source(entity)
    rows = client.get(source.entity, params={
        "$select": source.key, "$orderby": f"{source.key} desc", "$top": 1,
    }).get("value") or []
    return cint(rows[0].get(source.key)) if rows else 0


# --------------------------------------------------------------- polling
def poll(entity, mark_field, handle, client=None):
    """Import what SAP has that this site has not seen. Returns how many.

    `handle(row)` imports one document and returns its (doctype, name). It
    raises Skip for one that should never come in, and anything else for one
    that could not come in yet.
    """
    client, source = client or SAPClient(), _source(entity)
    mark = get_mark(mark_field)
    newest = newest_docentry(client, source)

    if not mark:
        # First run: start from where SAP is now rather than importing its
        # whole history. The manual pull is there for anything older.
        set_mark(mark_field, newest or NOTHING_YET)
        log_sap("Pull", "Success", source.entity, message=(
            f"Live sync started at DocEntry {newest}. Documents raised in SAP from now on "
            "arrive automatically; use the pull buttons for anything before this."))
        frappe.db.commit()
        return 0

    created = 0
    if newest > max(mark, 0):
        above = f"{source.key} gt {mark}"
        rows = client.get_all(source.entity, params={
            "$filter": f"{above} and {source.only}" if source.only else above,
            "$orderby": f"{source.key} asc",
            "$top": scan_limit(),
        })
        for row in rows:
            created += import_one(source, row, handle)[0] == "created"
            set_mark(mark_field, cint(row.get(source.key)))
            # One at a time: a worker that dies keeps what it had done.
            frappe.db.commit()
        if source.only and len(rows) < scan_limit():
            # Nothing else up there is for us. Without this the same stretch
            # would be asked for until one is.
            set_mark(mark_field, max(newest, get_mark(mark_field)))
            frappe.db.commit()

    return created + try_again(source, handle, client)


def import_one(entity, row, handle):
    """(outcome, detail): "created", "skipped" or "failed"."""
    source = _source(entity)
    entity, docentry, number = source.entity, cint(row.get(source.key)), row.get(source.number)
    frappe.db.savepoint("sap_import")
    try:
        with whoever_it_is_with():
            doctype, name = handle(row)
    except Skip as reason:
        return "skipped", str(reason)
    except Exception as e:
        frappe.db.rollback(save_point="sap_import")
        frappe.clear_messages()         # it goes in the log, not in a dialog
        # ERPNext's, by its name: this module is read where ERPNext's are not.
        advice = (" There was less of it here than in SAP: 'Take Stock Balances From SAP' lists what differs."
                  if type(e).__name__ == "NegativeStockError" else "")
        log_sap("Pull", "Failed", entity, sap_docentry=docentry, message=(
            f"SAP document {number} (DocEntry {docentry}) could not be brought in. "
            f"{str(e)[:800] or type(e).__name__}{advice}"))
        return "failed", _("failed — see the log")
    log_sap("Pull", "Success", entity, doctype, name, docentry,
            f"SAP document {number} brought in as {name}")
    return "created", name


# ------------------------------------------------------------ trying again
def try_again(entity, handle, client, everything=False):
    """Import what failed earlier, once its time has come. Returns how many."""
    created, source = 0, _source(entity)
    entity = source.entity
    for docentry in failures(entity, everything)[:20]:
        row = next(iter(client.get_all(entity, params={
            "$filter": f"{source.key} eq {docentry}", "$top": 1})), None)
        if not row:
            outcome, detail = "skipped", _("no longer in SAP")
        else:
            outcome, detail = import_one(source, row, handle)
        created += outcome == "created"
        if outcome == "skipped":
            # Settled: say so, or it would be fetched again for a week.
            log_sap("Pull", "Warning", entity, sap_docentry=docentry,
                    message=f"SAP document with DocEntry {docentry} is not needed after all: {detail}")
        frappe.db.commit()
    return created


def failures(entity, everything=True):
    """DocEntry of what could not be imported: all of them, or those that are
    due for another try."""
    since = add_to_date(now_datetime(), days=-8)
    about = {"direction": "Pull", "endpoint": entity, "creation": (">", since)}
    failed = {}
    for log in frappe.get_all(
            "SAP Integration Log", filters=dict(about, status="Failed", sap_docentry=("is", "set")),
            fields=["sap_docentry", "creation"], order_by="creation asc"):
        count, _last = failed.get(log.sap_docentry, (0, None))
        failed[log.sap_docentry] = (count + 1, log.creation)
    if not failed:
        return []

    settled = {}
    for log in frappe.get_all(
            "SAP Integration Log",
            filters=dict(about, status=("!=", "Failed"), sap_docentry=("in", list(failed))),
            fields=["sap_docentry", "creation"], order_by="creation asc"):
        settled[log.sap_docentry] = log.creation

    now, due = now_datetime(), []
    for docentry, (count, last) in failed.items():
        if docentry in settled and get_datetime(settled[docentry]) >= get_datetime(last):
            continue
        wait = RESEND_AFTER[min(count, len(RESEND_AFTER)) - 1]
        if everything or get_datetime(last) <= add_to_date(now, minutes=-wait):
            due.append(cint(docentry))
    return sorted(due)


# --------------------------------------------------------------- by hand
def scan(entity, handle, client=None, above=0, created=0):
    """Look through SAP's most recent documents and import any that are not
    here yet. For the pull buttons: says what it found, and tries again
    whatever failed, due or not. Returns a sentence.

    `above`: a DocEntry this must not reach back to or past.
    `created`: how many came in just now, before this looked."""
    client, source = client or SAPClient(), _source(entity)
    entity = source.entity
    params = {"$orderby": f"{source.key} desc", "$top": scan_limit()}
    wanted = [f"{source.key} gt {above}"] if above > 0 else []
    wanted += [source.only] if source.only else []
    if wanted:
        params["$filter"] = " and ".join(wanted)
    rows = client.get_all(entity, params=params)
    counts, reasons = {"created": 0, "skipped": 0, "failed": 0}, {}
    for row in reversed(rows):           # in the order SAP made them
        outcome, detail = import_one(source, row, handle)
        counts[outcome] += 1
        if outcome != "created":
            reasons[detail] = reasons.get(detail, 0) + 1
        frappe.db.commit()
    counts["created"] += created + try_again(source, handle, client, everything=True)
    message = _("SAP {0}: {1} created, {2} skipped, {3} failed, out of {4} examined").format(
        entity, counts["created"], counts["skipped"], counts["failed"], len(rows))
    if reasons:
        message += " ({0})".format(", ".join(
            f"{count} {reason}" for reason, count in sorted(reasons.items())))
    log_sap("Pull", "Failed" if counts["failed"] else "Success", entity, message=message)
    frappe.db.commit()
    return message
