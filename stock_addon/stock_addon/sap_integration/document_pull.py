# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP B1 → ERPNext document pull: running every kind of document that is
copied from there, in the right order, and carrying over what was cancelled.

Order selling runs the opposite way round from van selling. The order is
pushed to SAP, SAP raises the delivery note against it, and SAP raises
the invoice and takes the money. ERPNext still has to show what each
customer owes and what they have paid, so those come back:

    SAP /Invoices          -> Sales Invoice  (sales_pull.py)
    SAP /IncomingPayments  -> Payment Entry  (banking.py)

Nothing that started here is pulled back. An invoice sent from ERPNext
carries its ERPNext name in NumAtCard, a payment carries it in Remarks,
and both carry their SAP DocEntry on the ERPNext document; any of these is
enough to recognise a round trip. Every pulled document is stamped with
its DocEntry, so the next run skips it, and sending.in_sap() stops that
stamp from being sent back, which would otherwise close the loop into an
endless pair of duplicates.

A document cancelled in SAP is cancelled here too (cancel_what_sap_did).
SAP cancels an invoice by raising a second, opposite document; that one is
not an invoice of its own and is never imported.

Finding what is new, trying again and never importing half a document is
the same for every stream and lives in pulling.py. What becomes of each kind
is with the kind: sales_pull.py, purchasing.py, stock_moves.py, banking.py,
accounts.py and production.py. Documents older than the Pull Documents From
date are dropped.
"""

import time

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate

from stock_addon.stock_addon.sap_integration.connection import (
    DATABASE_BUSY,
    SAPClient,
    SAPError,
    integration_enabled,
    log_sap,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.pulling import (
    SETTINGS,
    Followed,
    Source,
    as_decided_in_sap,
    followed,
    poll,
    register_followed,
    scan,
    streams,
    whoever_it_is_with,
)
from stock_addon.stock_addon.sap_integration.sending import (
    CANCELLED,
    CANCELLED_THERE,
    entered_in_sap,
    flow_for,
    leave_to_the_other,
    link_to_sap,
)


PULL_METHOD = "stock_addon.stock_addon.sap_integration.document_pull.pull_documents"


# ------------------------------------------------------- live and by hand
def _alone(entity):
    """One pull of a kind at a time: the tick, the button and a second click."""
    return single_flight(f"pull:{entity}", fresh=True)


def poll_documents():
    """What is new in SAP since the last time. Returns how many came in."""
    created = 0
    for stream in streams():
        if not stream.on():
            continue
        with _alone(stream.source.entity) as lock:
            if lock.acquired:
                entity = stream.source.entity
                created += _ask(entity, poll, stream.source, stream.position, stream.handle) or 0
                if stream.later and once_every(f"later:{entity}", 300):
                    created += _ask(entity, stream.later) or 0
    return created


def _ask(entity, fn, *args):
    """Ask SAP about one kind of document. A no is about that kind only — it
    may not be licensed, or the user not allowed to see it — and must not
    keep the others waiting. No answer at all is about all of them."""
    try:
        return fn(*args)
    except SAPError as e:
        if not e.refused:
            raise
        if once_every(f"refused:{entity}", 3600):
            log_sap("Pull", "Failed", entity, message=(
                f"SAP will not show its {entity}: {str(e)[:600]}. The other documents are not affected."))
        frappe.db.commit()
        return None


def once_every(key, seconds):
    """True once per period, across every worker."""
    cache = frappe.cache()
    return bool(cache.set(cache.make_key(f"sap_every:{key}"), 1, nx=True, ex=seconds))


# --------------------------------------------- cancelled or closed in SAP
#
# Neither shows up in the poll above: cancelling or closing a document in
# SAP changes the one that is there, and its DocEntry is long past the mark.
# These ask the opposite question, "which of the recent ones are cancelled",
# and act on those still standing here. One small read each, every few
# minutes.

RECENT = 200                         # how far back a cancellation is noticed

register_followed(Followed(source=Source("Orders"), doctype="Sales Order", order=50))


def cancel_what_sap_did(everything=False):
    """Cancel here what was cancelled in SAP. Returns how many.

    The very first run only marks what it finds ("Cancelled in SAP"). Those
    were cancelled over there before anything carried it over, and somebody
    may have put them right here in another way since. `everything` — the
    pull button — cancels them too.
    """
    client = SAPClient()
    started = frappe.db.get_single_value(SETTINGS, "cancellations_from", cache=False)
    done = marked = 0
    for one in followed():
        source, entity, doctype = one.source, one.source.entity, one.doctype
        standing = dict(one.which or {}, docstatus=1)
        if not frappe.db.exists(doctype, dict(standing, custom_sap_docentry=("is", "set"))):
            continue                            # nothing here that SAP could have cancelled
        if callable(one.cancelled):
            gone = _ask(entity, one.cancelled, client, RECENT) or {}
        else:
            gone = {cint(row.get(source.key)): row.get(source.number) for row in _ask(
                entity, client.get_all, entity, {
                    "$select": f"{source.key},{source.number}",
                    "$filter": one.cancelled,
                    "$orderby": f"{source.key} desc",
                    "$top": RECENT,
                }) or []}
        numbers = {f"{one.prefix}{docentry}": number for docentry, number in gone.items()}
        if not numbers:
            continue
        for doc, number in _cancelled_there(one, standing, numbers):
            if doc.custom_sap_sync_status == CANCELLED:
                continue                        # an order, closed for that reason
            if everything or (started and doc.custom_sap_sync_status != CANCELLED_THERE):
                done += cancel_here(doctype, doc.name, entity, number, marked_there=not callable(one.cancelled))
            elif not started:
                _mark_cancelled_there(doctype, doc.name)
                marked += 1
    if not started:
        frappe.db.set_single_value(SETTINGS, "cancellations_from", now_datetime(), update_modified=False)
        frappe.clear_document_cache(SETTINGS, SETTINGS)
        if marked:
            log_sap("Pull", "Warning", "Cancellations", message=(
                f"{marked} document(s) were cancelled in SAP earlier and still stand here. They are "
                "marked 'Cancelled in SAP' and left alone; see them in the SAP Sync Monitor. 'Pull "
                "SAP Documents' cancels them all. From now on this happens by itself."))
        frappe.db.commit()
    return done


def _cancelled_there(one, standing, numbers):
    """[(document here, SAP's number)] of what SAP cancelled, or part of it."""
    wanted = [("in", list(numbers))]
    wanted += [("like", f"{one.prefix}%/%")] if one.several else []
    wanted += [("like", one.together)] if one.together else []
    found = {}
    for condition in wanted:
        for doc in frappe.get_all(one.doctype, filters=dict(standing, custom_sap_docentry=condition),
                                  fields=["name", "custom_sap_docentry", "custom_sap_sync_status"]):
            number = next((numbers[part] for part in (
                part.partition("/")[0] for part in doc.custom_sap_docentry.split()) if part in numbers), None)
            if number is not None:
                found[doc.name] = doc, number
    return found.values()


def _mark_cancelled_there(doctype, name):
    frappe.db.set_value(doctype, name, "custom_sap_sync_status", CANCELLED_THERE, update_modified=False)


def cancel_here(doctype, name, entity, docnum, marked_there=True):
    """Cancel a document because SAP did. Returns how many that were.

    `marked_there`: SAP says so on the document itself, so that one of ours
    that is in SAP twice can be told from one that is gone."""
    doc = frappe.get_doc(doctype, name)
    # Sent twice in the past, and somebody cancelled one of the two: the
    # other still stands for this document.
    if marked_there and not entered_in_sap(doc):
        flow = flow_for(doc)
        if flow and link_to_sap(doc, flow, entity):
            frappe.db.commit()
            return 0

    # Do not send the cancellation back. Unless this is several documents over
    # there, and only one of them was cancelled: then the others are to go too.
    rest = not entered_in_sap(doc) and len((doc.custom_sap_docentry or "").split()) > 1
    doc.flags.cancelled_in_sap = not rest
    doc.flags.ignore_permissions = True
    # Not logged under the entity itself, where a failure means a document
    # that could not be brought in.
    endpoint = f"{entity}/Cancel"
    frappe.db.savepoint("sap_cancel")
    try:
        with whoever_it_is_with(), as_decided_in_sap(doc):
            doc._cancel()             # cancel() puts a long one off to a queue
    except DATABASE_BUSY:
        raise
    except Exception as e:
        frappe.db.rollback(save_point="sap_cancel")
        frappe.clear_messages()
        if doctype in GOODS_ON and _close_order(doctype, name, docnum, endpoint):
            return 1
        # Marked, so that it is not tried again every few minutes.
        _mark_cancelled_there(doctype, name)
        log_sap("Pull", "Failed", endpoint, doctype, name, doc.custom_sap_docentry, message=(
            f"Document {docnum} was cancelled in SAP, but {name} could not be cancelled here: "
            f"{str(e)[:500]}. Cancel it by hand, or whatever is holding it first."))
        frappe.db.commit()
        return 0
    said = f"{name} cancelled here, because SAP cancelled document {docnum}"
    if not rest:
        doc.db_set("custom_sap_sync_status", CANCELLED, update_modified=False)
    elif integration_enabled("push_cancellations"):
        said += f". That was a part of it: the rest of {doc.custom_sap_docentry} is cancelled in SAP as well"
    else:
        said += (f". That was a part of it. Cancel the rest of {doc.custom_sap_docentry} in SAP by hand: 'Cancel in "
                 "SAP What Is Cancelled Here' is off")
    log_sap("Pull", "Success", endpoint, doctype, name, doc.custom_sap_docentry, said)
    frappe.db.commit()
    return 1


def _close_order(doctype, name, docnum, endpoint):
    """An order carried out in part cannot be cancelled here. What SAP
    cancelled is the rest of it, and closing does the same."""
    order = frappe.get_doc(doctype, name)
    if not flt(order.per_billed) and not flt(order.get(GOODS_ON[doctype])):
        return False
    order.flags.ignore_permissions = True
    frappe.db.savepoint("sap_close")
    try:
        order.update_status("Closed")
    except DATABASE_BUSY:
        raise
    except Exception:
        frappe.db.rollback(save_point="sap_close")
        frappe.clear_messages()
        return False
    frappe.db.set_value(doctype, name, "custom_sap_sync_status", CANCELLED, update_modified=False)
    log_sap("Pull", "Success", endpoint, doctype, name, order.custom_sap_docentry,
            f"SAP cancelled what was left of document {docnum}. {name} has been carried out in part, "
            "so it was closed here")
    frappe.db.commit()
    return True


CLOSED_WITHIN = 14                   # days back a closed order is noticed
# How much of the goods of an order have moved.
GOODS_ON = {"Sales Order": "per_delivered", "Purchase Order": "per_received"}


def close_finished_orders():
    """Close the orders SAP has finished with. Returns how many.

    SAP delivers what it sells and receives what it buys. Where that is not
    copied here, or somebody closed the order over there before all of it had
    come, it would wait for the rest for good. An invoice cannot be drawn from
    a closed order, so one still short of its invoices is given a day for them
    to arrive, and one that has had all its goods is left to them.
    """
    from stock_addon.stock_addon.sap_integration.production import close_what_sap_closed
    return (_close_finished("Orders", "Sales Order") + _close_finished("PurchaseOrders", "Purchase Order")
            + close_what_sap_closed())


def _close_finished(entity, doctype):
    goods = GOODS_ON[doctype]
    waiting = {"docstatus": 1, "custom_sap_docentry": ("is", "set"),
               "status": ("not in", ["Closed", "Completed", "On Hold"])}
    if not frappe.db.exists(doctype, waiting):
        return 0
    rows = SAPClient().get_all(entity, params={
        "$select": "DocEntry,Cancelled,UpdateDate",
        "$filter": ("DocumentStatus eq 'bost_Close' and "
                    f"UpdateDate ge '{add_days(nowdate(), -CLOSED_WITHIN)}'"),
    })
    closed_on = {str(cint(row.get("DocEntry"))): getdate(str(row.get("UpdateDate"))[:10])
                 for row in rows if row.get("Cancelled") != "tYES"}
    if not closed_on:
        return 0

    done = 0
    for doc in frappe.get_all(
            doctype, filters=waiting, fields=["name", "custom_sap_docentry", "per_billed", goods]):
        when = closed_on.get(doc.custom_sap_docentry)
        if not when or (flt(doc.per_billed) < 99.9 and (flt(doc.get(goods)) >= 99.9 or when >= getdate(nowdate()))):
            continue
        order = frappe.get_doc(doctype, doc.name)
        order.flags.ignore_permissions = True
        order.update_status("Closed")
        done += 1
    if done:
        frappe.db.commit()
    return done


# --------------------------------------------------------------- entry
PATIENCE = 60                        # seconds somebody waits for the button


@frappe.whitelist()
def pull_documents():
    """Everything that is switched on, in order: invoices first so the
    payments that settle them have something to allocate against."""
    frappe.only_for(("System Manager", "Administrator"))
    parts, began = [], time.monotonic()
    for stream in streams():
        if not stream.on():
            continue
        if getattr(frappe.local, "request", None) and time.monotonic() - began > PATIENCE:
            # The browser gives up after two minutes, and would call it an error.
            frappe.enqueue(PULL_METHOD, queue="long", timeout=3600)
            parts.append(_("There is more than fits in a minute. The rest is coming in by itself now; the SAP "
                           "Integration Log says what it is."))
            return "\n".join(parts)
        entity = stream.source.entity
        with _alone(entity) as lock:
            parts.append(
                (_ask(entity, scan, stream.source, stream.handle)
                 or _("SAP will not show its {0} — see the SAP Integration Log.").format(entity))
                if lock.acquired else
                _("{0} are being pulled right now — try again in a moment.").format(entity))
    if integration_enabled("pull_cancellations"):
        parts.append(_("Cancelled here because SAP cancelled them: {0}. Orders closed: {1}.").format(
            cancel_what_sap_did(everything=True), close_finished_orders()))
    if not parts:
        return _("Nothing that comes from SAP is switched on in SAP Integration Settings.")
    return "\n".join(parts)


def mark_entered_in_sap():
    """after_migrate: tick "Entered in SAP" on what was pulled before that
    field existed, or cancelling one of them here would cancel it in SAP.

    A pulled invoice says so in its remarks. ERPNext wrote its own remarks
    over the payments', but only the pull puts SAP's number in both fields.

    And where one of two copies was cancelled before this looked after it,
    settle that the same way.
    """
    pulled = {
        "Sales Invoice": "remarks LIKE 'From SAP invoice #%'",
        "Payment Entry": "payment_type = 'Receive' AND reference_no = custom_sap_docnum",
    }
    for doctype, condition in pulled.items():
        if frappe.db.has_column(doctype, "custom_from_sap"):
            frappe.db.sql(f"""
                UPDATE `tab{doctype}` SET custom_from_sap = 1
                WHERE IFNULL(custom_from_sap, 0) = 0 AND {condition}
                  AND IFNULL(custom_sap_docentry, '') != '' AND IFNULL(custom_sap_docnum, '') != ''
                """)
            for (name,) in frappe.db.sql(f"""
                    SELECT DISTINCT gone.name FROM `tab{doctype}` gone
                    JOIN `tab{doctype}` other ON other.custom_sap_docentry = gone.custom_sap_docentry
                    WHERE gone.docstatus = 2 AND other.docstatus = 1
                      AND IFNULL(gone.custom_sap_docentry, '') != ''
                    """):
                leave_to_the_other(frappe.get_doc(doctype, name))
    if frappe.db.has_column("Stock Entry", "custom_from_sap"):
        # Before stock could be sent, whatever had a number of SAP's came from
        # there. What was sent says "Synced" as well.
        frappe.db.sql("""
            UPDATE `tabStock Entry` SET custom_from_sap = 1
            WHERE IFNULL(custom_from_sap, 0) = 0 AND IFNULL(custom_sap_docentry, '') != ''
              AND IFNULL(custom_sap_sync_status, '') = ''
            """)


def scheduled_document_pull():
    """Kept as an entry point. Invoices and payments are now polled by
    realtime_sync.tick along with transfers, so a stale scheduler entry
    pointing here lands in the same place rather than running a second,
    heavier scan beside it."""
    from stock_addon.stock_addon.sap_integration.realtime_sync import tick
    tick()
