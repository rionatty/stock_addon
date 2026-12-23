# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Bringing documents in from SAP: each one once, and none left behind.

What becomes of an invoice, a payment or a transfer is decided where that
document belongs (document_pull.py, stock_pull.py). This is the part that is
the same for all of them:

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


class Skip(Exception):
    """Not a document for importing, now or later. The message says why."""


def scan_limit(settings=None):
    return max(10, min(500, cint((settings or get_settings()).get("pull_scan_limit")) or DEFAULT_SCAN))


# -------------------------------------------------------------- the mark
# Started, but SAP held none of these documents yet. Not 0, which is a site
# where the sync has never run.
NOTHING_YET = -1


def get_mark(field):
    # Straight from the table: the cached settings can be a minute old.
    return cint(frappe.db.get_single_value(SETTINGS, field, cache=False))


def set_mark(field, value):
    if cint(value) == get_mark(field):
        return
    # update_modified would tell whoever has the settings open that somebody
    # else changed them, every time a document comes in.
    frappe.db.set_single_value(SETTINGS, field, cint(value), update_modified=False)
    frappe.clear_document_cache(SETTINGS, SETTINGS)


def newest_docentry(client, entity):
    """The highest DocEntry SAP holds — one row, the cheapest question that
    can be asked of a document table."""
    rows = client.get(entity, params={
        "$select": "DocEntry", "$orderby": "DocEntry desc", "$top": 1,
    }).get("value") or []
    return cint(rows[0].get("DocEntry")) if rows else 0


# --------------------------------------------------------------- polling
def poll(entity, mark_field, handle, client=None):
    """Import what SAP has that this site has not seen. Returns how many.

    `handle(row)` imports one document and returns its (doctype, name). It
    raises Skip for one that should never come in, and anything else for one
    that could not come in yet.
    """
    client = client or SAPClient()
    mark = get_mark(mark_field)
    newest = newest_docentry(client, entity)

    if not mark:
        # First run: start from where SAP is now rather than importing its
        # whole history. The manual pull is there for anything older.
        set_mark(mark_field, newest or NOTHING_YET)
        log_sap("Pull", "Success", entity, message=(
            f"Live sync started at DocEntry {newest}. Documents raised in SAP from now on "
            "arrive automatically; use the pull buttons for anything before this."))
        frappe.db.commit()
        return 0

    created = 0
    if newest > max(mark, 0):
        rows = client.get_all(entity, params={
            "$filter": f"DocEntry gt {mark}",
            "$orderby": "DocEntry asc",
            "$top": scan_limit(),
        })
        for row in rows:
            created += import_one(entity, row, handle)[0] == "created"
            set_mark(mark_field, cint(row.get("DocEntry")))
            # One at a time: a worker that dies keeps what it had done.
            frappe.db.commit()

    return created + try_again(entity, handle, client)


def import_one(entity, row, handle):
    """(outcome, detail): "created", "skipped" or "failed"."""
    docentry = cint(row.get("DocEntry"))
    frappe.db.savepoint("sap_import")
    try:
        doctype, name = handle(row)
    except Skip as reason:
        return "skipped", str(reason)
    except Exception as e:
        frappe.db.rollback(save_point="sap_import")
        frappe.clear_messages()         # it goes in the log, not in a dialog
        log_sap("Pull", "Failed", entity, sap_docentry=docentry, message=(
            f"SAP document {row.get('DocNum')} (DocEntry {docentry}) could not be brought in. "
            f"{str(e)[:800] or type(e).__name__}"))
        return "failed", _("failed — see the log")
    log_sap("Pull", "Success", entity, doctype, name, docentry,
            f"SAP document {row.get('DocNum')} brought in as {name}")
    return "created", name


# ------------------------------------------------------------ trying again
def try_again(entity, handle, client, everything=False):
    """Import what failed earlier, once its time has come. Returns how many."""
    created = 0
    for docentry in _failed_before(entity, everything)[:20]:
        row = next(iter(client.get_all(entity, params={
            "$filter": f"DocEntry eq {docentry}", "$top": 1})), None)
        if not row:
            outcome, detail = "skipped", _("no longer in SAP")
        else:
            outcome, detail = import_one(entity, row, handle)
        created += outcome == "created"
        if outcome == "skipped":
            # Settled: say so, or it would be fetched again for a week.
            log_sap("Pull", "Warning", entity, sap_docentry=docentry,
                    message=f"SAP document with DocEntry {docentry} is not needed after all: {detail}")
        frappe.db.commit()
    return created


def _failed_before(entity, everything):
    """DocEntry of what could not be imported and is due for another try."""
    since = add_to_date(now_datetime(), days=-8)
    about = {"direction": "Pull", "endpoint": entity, "creation": (">", since)}
    failures = {}
    for log in frappe.get_all(
            "SAP Integration Log", filters=dict(about, status="Failed", sap_docentry=("is", "set")),
            fields=["sap_docentry", "creation"], order_by="creation asc"):
        count, _last = failures.get(log.sap_docentry, (0, None))
        failures[log.sap_docentry] = (count + 1, log.creation)
    if not failures:
        return []

    settled = {}
    for log in frappe.get_all(
            "SAP Integration Log",
            filters=dict(about, status=("!=", "Failed"), sap_docentry=("in", list(failures))),
            fields=["sap_docentry", "creation"], order_by="creation asc"):
        settled[log.sap_docentry] = log.creation

    now, due = now_datetime(), []
    for docentry, (count, last) in failures.items():
        if docentry in settled and get_datetime(settled[docentry]) >= get_datetime(last):
            continue
        wait = RESEND_AFTER[min(count, len(RESEND_AFTER)) - 1]
        if everything or get_datetime(last) <= add_to_date(now, minutes=-wait):
            due.append(cint(docentry))
    return sorted(due)


# --------------------------------------------------------------- by hand
def scan(entity, handle, client=None, above=0):
    """Look through SAP's most recent documents and import any that are not
    here yet. For the pull buttons: says what it found, and tries again
    whatever failed, due or not. Returns a sentence.

    `above`: a DocEntry this must not reach back to or past."""
    client = client or SAPClient()
    params = {"$orderby": "DocEntry desc", "$top": scan_limit()}
    if above > 0:
        params["$filter"] = f"DocEntry gt {above}"
    rows = client.get_all(entity, params=params)
    counts, reasons = {"created": 0, "skipped": 0, "failed": 0}, {}
    for row in reversed(rows):           # in the order SAP made them
        outcome, detail = import_one(entity, row, handle)
        counts[outcome] += 1
        if outcome != "created":
            reasons[detail] = reasons.get(detail, 0) + 1
        frappe.db.commit()
    counts["created"] += try_again(entity, handle, client, everything=True)
    message = _("SAP {0}: {1} created, {2} skipped, {3} failed, out of {4} examined").format(
        entity, counts["created"], counts["skipped"], counts["failed"], len(rows))
    if reasons:
        message += " ({0})".format(", ".join(
            f"{count} {reason}" for reason, count in sorted(reasons.items())))
    log_sap("Pull", "Failed" if counts["failed"] else "Success", entity, message=message)
    frappe.db.commit()
    return message
