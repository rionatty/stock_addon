# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Getting a document into SAP once: never twice, and never not at all.

What each document looks like in SAP is described where the document
belongs (transactions.py for selling, purchasing.py, banking.py and so on).
This is the part that is the same for all of them:

  * A document is sent after ERPNext has saved it for good. It used to be
    posted from inside the submit, with the save still open: SAP could then
    hold an invoice that ERPNext went on to roll back, and the user waited
    for SAP on every submit.

  * One sender at a time per document, so the first attempt, the automatic
    resend and somebody pressing the button cannot overlap.

  * Before anything is sent a second time, SAP is asked whether it already
    has it. An answer lost on the way back is indistinguishable from a
    document that never arrived, and sending blind is how one payment
    becomes two.

  * What failed is sent again by itself, at growing intervals.

  * A document cancelled here is cancelled in SAP — if it was entered here.
    One entered in SAP belongs to SAP: cancelling our copy of it leaves
    theirs alone.

Each kind of document registers a Flow; nothing else needs to know the list.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import chain, islice

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from stock_addon.stock_addon.sap_integration.connection import (
    SAPClient,
    SAPError,
    SAPUnsure,
    get_settings,
    integration_enabled,
    is_cancelled,
    log_sap,
    note_pushed,
    note_sending,
    note_settled,
    sending_started,
    single_flight,
)
from stock_addon.stock_addon.sap_integration.refusals import explained

# custom_sap_sync_status
PENDING = "Pending"                  # saved or cancelled here, on its way
SYNCED = "Synced"
FAILED = "Failed"                    # not in SAP; will be sent again
CHECK = "Check in SAP"               # may be in SAP, and SAP cannot be asked
CANCELLED = "Cancelled"              # cancelled here, and nothing of it left there
CANCEL_FAILED = "Cancel Failed"      # cancelled here, still standing there
CANCELLED_THERE = "Cancelled in SAP"  # cancelled there, still standing here

# Minutes to wait after the 1st, 2nd, 3rd... failure. The last one repeats.
RESEND_AFTER = (5, 15, 60, 240, 1440)
GIVE_UP_AFTER = 10                   # failures, which is about a week
RESEND_BATCH = 40                    # documents per run

SEND_METHOD = "stock_addon.stock_addon.sap_integration.sending.send"
CANCEL_METHOD = "stock_addon.stock_addon.sap_integration.sending.cancel_in_sap"


def _always(doc):
    return True


def _never(doc):
    return None


@dataclass(frozen=True)
class Flow:
    """How one kind of document goes to SAP."""

    doctype: str
    label: str
    endpoint: Callable                    # doc -> the SAP entity it is posted to
    build: Callable                       # doc -> the payload
    automatic: Callable                   # doc -> does it go by itself
    # Which documents of the doctype may be sent at all, as query filters.
    filters: dict = field(default_factory=lambda: {"docstatus": 1})
    # A Payment Entry can be a receipt, a supplier payment or a transfer.
    applies: Callable = _always
    # doc -> why it may not be sent even by hand, or None
    blocked: Callable = _never
    # doc -> the $filter that finds it in SAP, or None where SAP cannot be asked
    find: Callable = _never
    find_fields: str = ""                 # to read of it; its key and number, if not said
    cancels: bool = True
    # SAP closes it once everything on it is delivered. It is on nobody's
    # books, so there is nothing of it left to cancel then.
    closes: bool = False
    # (doc, SAP's answer) -> compare what SAP made of it
    verify: Callable | None = None
    # What SAP calls its key and the number people know it by. Most documents
    # have a DocEntry and a DocNum; a journal entry has a JdtNum.
    key: str = "DocEntry"
    number: str = "DocNum"
    # What the cancelling is called: a deposit has a CancelDeposit.
    cancel_action: str = "Cancel"
    # A Stock Entry is one of several things in SAP, each with numbers of its
    # own. These letters go before SAP's, so that they are told apart here.
    prefix: str = ""
    # (doc, afresh) -> (key, number). For what is more than one POST: it looks
    # in SAP for itself before it makes anything, so it can simply be repeated.
    put: Callable | None = None
    undo: Callable | None = None          # doc -> takes back what `put` did
    # What a person has to do over there once it is cancelled here, where SAP
    # lets nobody do it from outside.
    take_back: str = ""

    @property
    def fields(self):
        return self.find_fields or f"{self.key},{self.number},Cancelled"

    def key_of(self, doc):
        """SAP's own key of a document here, or ""."""
        held = (doc.get("custom_sap_docentry") or "").strip()
        return held[len(self.prefix):] if self.prefix and held.startswith(self.prefix) else held

    def held_as(self, key):
        """How that key is kept here."""
        return f"{self.prefix}{key}" if key is not None else None


_FLOWS: dict[str, list[Flow]] = {}

# What a document refers to has to be in SAP before it: the customer before
# the invoice, the invoice before the payment. Cancelling goes the other way.
SEND_ORDER = (
    "Customer", "Supplier", "BOM", "Purchase Order", "Purchase Receipt", "Work Order", "Stock Entry",
    "Stock Reconciliation", "Sales Order", "Delivery Note", "Sales Invoice", "Material Request",
    "Purchase Invoice", "Landed Cost Voucher", "Payment Entry", "Journal Entry", "Field Expense",
)


def register(flow):
    _FLOWS.setdefault(flow.doctype, []).append(flow)
    return flow


def flows():
    """Every registered flow. Importing the modules is what registers them."""
    from stock_addon.stock_addon.sap_integration import (  # noqa: F401
        accounts,
        banking,
        landed_costs,
        partners,
        production,
        purchasing,
        stock_moves,
        transactions,
    )
    return [flow for doctype in SEND_ORDER for flow in _FLOWS.get(doctype, ())]


def flow_for(doc):
    """How this document goes to SAP, or None."""
    flows()
    candidates, went_as = _FLOWS.get(doc.doctype, []), None
    held = (doc.get("custom_sap_docentry") or "").strip()
    if held and any(flow.prefix for flow in candidates):
        # What it went as decides, whatever the settings say today: SAP's
        # deposit 12 and SAP's journal 12 have nothing to do with each other.
        # One that went as several things has a number for each, "GI-7 GR-8",
        # and is known by what it is here.
        candidates = [flow for flow in candidates if (
            _is_kind(doc, flow) and not held.isdigit() if flow.put
            else flow.prefix == held.rstrip("0123456789"))]
        went_as = next(iter(candidates), None)
    return next((flow for flow in candidates if flow.applies(doc)), went_as)


def _is_kind(doc, flow):
    """Whether it is one of those this flow is for, cancelled or not."""
    return all(doc.get(fieldname) == value for fieldname, value in flow.filters.items()
               if fieldname != "docstatus")


# ----------------------------------------------------------------- state
def in_sap(doc):
    """Does this document already exist in SAP?

    True for one pulled FROM SAP, which carries the DocEntry it has there,
    and for one already sent. Submitting either must not make a second.

    A journal voucher is a draft, and SAP does not always number those: that
    one has only its status to say so.
    """
    return bool((doc.get("custom_sap_docentry") or "").strip()
                or doc.get("custom_sap_sync_status") == SYNCED)


def entered_in_sap(doc):
    """Was it entered in SAP and copied here? Then SAP owns it."""
    return bool(cint(doc.get("custom_from_sap")))


def stamp(doc, status, docentry=None, docnum=None):
    values = {"custom_sap_sync_status": status}
    # A customer has neither: its CardCode is all there is.
    if docentry is not None and doc.meta.has_field("custom_sap_docentry"):
        values["custom_sap_docentry"] = str(docentry)
    if docnum is not None and doc.meta.has_field("custom_sap_docnum"):
        values["custom_sap_docnum"] = str(docnum)
    doc.db_set(values, update_modified=False, notify=True)


def start_afresh(doc, method=None):
    """before_insert: a document that takes the place of a cancelled one.

    Amending copies everything, SAP's number and "Synced" too. The new one
    would be taken for a document that is there already, and never be sent.
    """
    replaces = doc.get("amended_from")
    if not replaces:
        return
    if entered_in_sap(doc) and doc.doctype != "BOM":
        # SAP's own document stands, and this is now the copy of it.
        frappe.db.set_value(doc.doctype, replaces, {"custom_sap_docentry": None, "custom_sap_docnum": None},
                            update_modified=False)
        return
    if doc.doctype == "BOM":
        # What a thing is made of can be changed in either system. This is
        # such a change, made here.
        doc.custom_from_sap = 0
    for field in ("custom_sap_docentry", "custom_sap_docnum", "custom_sap_sync_status"):
        if doc.meta.has_field(field):
            doc.set(field, None)


# --------------------------------------------------------------- sending
def goes_first(doctype, name, retry=False):
    """SAP's key of a document another one refers to, or "" where it has none.

    One that is still on its way is sent now, so that the other can name it.
    `retry`: also one that was refused, for what cannot go without it.
    """
    held, status = frappe.db.get_value(doctype, name, ["custom_sap_docentry", "custom_sap_sync_status"]) or ("", "")
    if (held or "").strip() or status not in ((PENDING, FAILED) if retry else (PENDING,)):
        return (held or "").strip()
    send(doctype, name)
    held, status = frappe.db.get_value(doctype, name, ["custom_sap_docentry", "custom_sap_sync_status"])
    if status == PENDING:
        raise SAPError(f"{name} is being sent to SAP at this moment. This one follows it by itself.")
    return (held or "").strip()


def is_in_sap(doctype, name):
    """SAP's key of a document that another one is drawn from, or None where it
    was never meant to go there. One that was, and is not there yet, holds the
    other up: without it SAP would take that for something new."""
    entry = goes_first(doctype, name, retry=True)
    if entry:
        return cint(entry)
    if frappe.db.get_value(doctype, name, "custom_sap_sync_status") in (PENDING, FAILED, CHECK):
        raise SAPError(f"{name} has to be in SAP first, and is not. This one follows it by itself. "
                       + (why_not(doctype, name) or "The SAP Integration Log says why."))
    return None


def queue_send(doc):
    """Send a document once ERPNext has finished saving it."""
    if not integration_enabled():
        return
    flow = flow_for(doc)
    if not flow or not _still_wanted(doc, flow) or in_sap(doc) or not flow.automatic(doc):
        return
    stamp(doc, PENDING)
    frappe.enqueue(
        SEND_METHOD,
        queue="short",
        # Never tell SAP about a document the request went on to roll back.
        enqueue_after_commit=True,
        doctype=doc.doctype,
        docname=doc.name,
        first=True,
    )


def send(doctype, docname, first=False):
    """Send one document. Returns True when it is in SAP afterwards.

    `first` is the only case where SAP is not asked beforehand: nothing has
    been sent yet, so there is nothing to find.
    """
    with single_flight(f"send:{doctype}:{docname}", seconds=180) as lock:
        if not lock.acquired:
            return False
        doc = frappe.get_doc(doctype, docname)
        flow = flow_for(doc)
        if not flow or not _still_wanted(doc, flow):
            return False
        if in_sap(doc):
            return True
        status = doc.get("custom_sap_sync_status")
        if status == CHECK or _half_sent(doc, flow):
            return False                        # a person has to look first
        # Tried since it was queued? Frappe also runs a job again, with the
        # same arguments, when the database was busy the first time.
        if status != PENDING or sending_started(doc.name):
            first = False
        sent = _send(doc, flow, look_first=not first)
        frappe.db.commit()
        if sent:
            note_settled(doc.name)
        # Cancelled here while SAP was still answering: that cancellation
        # found this send in its way and left it to us.
        if sent and (cint(frappe.db.get_value(doctype, docname, "docstatus")) == 2
                     or flow.take_back and not _still_wanted(frappe.get_doc(doctype, docname), flow)):
            queue_cancel(frappe.get_doc(doctype, docname))
            frappe.db.commit()
        return sent


def _half_sent(doc, flow):
    """Whether sending this was begun, never finished, and SAP cannot be asked
    how far it got: the worker went down in the middle. Marks it for a person."""
    if (doc.get("custom_sap_sync_status") == CHECK or flow.put or flow.find(doc)
            or not sending_started(doc.name)):
        return False
    _failed(doc, CHECK, flow.label, None, _might_be_there(doc))
    frappe.db.commit()
    return True


def _still_wanted(doc, flow):
    """The document as it is now, not as it was when the job was queued."""
    return all(doc.get(fieldname) == value for fieldname, value in flow.filters.items())


def _send(doc, flow, look_first, afresh=False):
    """One attempt. Whatever happens is stamped and logged, never raised.

    `afresh`: somebody asked for a new one in place of a copy that was
    cancelled in SAP. Nothing else may bring back what they cancelled there.
    """
    endpoint, payload = flow.doctype, None
    try:
        endpoint = flow.endpoint(doc)
        if flow.put:
            note_sending(doc.name)
            result, (docentry, docnum) = None, flow.put(doc, afresh)
        else:
            if look_first and link_to_sap(doc, flow, endpoint, cancelled_too=not afresh):
                return True
            payload = flow.build(doc)
            # The pull can meet SAP's copy before our stamp is committed.
            note_sending(doc.name)
            result = SAPClient().post(endpoint, payload)
            docentry, docnum = document_keys(result, flow.key, flow.number)
            if docentry is None and flow.find(doc):
                raise SAPUnsure(f"{endpoint}: SAP's answer names no document ({str(result)[:300]})")
    except SAPUnsure as e:
        return _settle_unsure(doc, flow, endpoint, payload, e, afresh)
    except Exception as e:
        # Refused, or it never got as far as SAP: certainly not there.
        note_settled(doc.name)
        _failed(doc, FAILED, endpoint, payload, e)
        return False

    note_pushed(endpoint, docentry, doc.name)
    stamp(doc, SYNCED, flow.held_as(docentry), docnum)
    log_sap("Push", "Success", endpoint, doc.doctype, doc.name, docentry,
            f"{flow.label} sent to SAP" + (f" (DocNum {docnum})" if docnum else ""))
    if flow.verify and result:
        try:
            flow.verify(doc, result)
        except Exception:
            frappe.log_error(frappe.get_traceback(), "SAP: could not compare totals")
    return True


def _settle_unsure(doc, flow, endpoint, payload, error, afresh):
    """The document was sent and no answer came. Find out before anything else."""
    try:
        if not flow.put and link_to_sap(doc, flow, endpoint, cancelled_too=not afresh):
            return True
    except Exception:
        pass                                    # SAP is still not answering
    if flow.put or flow.find(doc):
        # SAP can be asked, and will be, before this is sent again.
        _failed(doc, FAILED, endpoint, payload, error)
    else:
        _failed(doc, CHECK, endpoint, payload, f"{error}\n\n{_might_be_there(doc)}")
    return False


def _might_be_there(doc):
    return ("SAP may have saved this before the connection was lost, and it offers no way to ask. "
            f"Look for {doc.name} in SAP. If it is there, press Found in SAP; if not, Send to SAP.")


def _failed(doc, status, endpoint, payload, error):
    # One that has a number already was sent afresh by hand. It is where it
    # was before, and so is the button to try that again.
    if not doc.get("custom_sap_docentry"):
        try:
            stamp(doc, status)
        except Exception:
            pass
    # What was sent goes with it: that shows what SAP objected to.
    sent = ""
    if payload is not None:
        try:
            sent = json.dumps(payload, indent=1, default=str)[:4000]
        except Exception:
            sent = str(payload)[:4000]
        sent = f"\n\n--- payload sent ---\n{sent}"
    log_sap("Push", "Failed", endpoint, doc.doctype, doc.name, message=f"{explained(error)}{sent}")


def why_not(doctype, name):
    """Why the last try failed, in words: how its log entry begins."""
    last = frappe.get_all("SAP Integration Log", filters={
        "direction": "Push", "status": "Failed", "reference_doctype": doctype, "reference_name": name},
        fields=["message"], order_by="creation desc", limit=1)
    words = (last[0].message or "").split("\n\n")[0].strip() if last else ""
    return "" if "{" in words else words[:800]       # an older entry begins with SAP's JSON


def document_keys(result, key="DocEntry", number="DocNum"):
    """(DocEntry, DocNum) from whatever SAP sent back.

    An entity POST answers with the document itself, so the keys are at the
    top. A SERVICE action answers with the object it created wrapped in its
    own name — JournalVouchersService_Add returns the voucher around its
    journal entry — so the keys are a level or two down.
    """
    if not isinstance(result, dict):
        return None, None
    if result.get(key) is not None or result.get(number) is not None:
        return result.get(key), result.get(number)
    for value in result.values():
        if isinstance(value, dict):
            entry, num = document_keys(value, key, number)
            if entry is not None or num is not None:
                return entry, num
    return None, None


# ------------------------------------------------- is it already there?
def find_in_sap(doc, flow, endpoint, cancelled_too=False):
    """SAP's own copy of this document, or None. `cancelled_too`: where none
    stands, the one that was cancelled there.

    Raises when SAP cannot answer: "I could not look" must never be taken
    for "it is not there".
    """
    condition = flow.find(doc)
    if not condition:
        return None
    held = cint(flow.key_of(doc))
    if held:
        # The number it has is surer than its name: one of two copies keeps
        # the name of the other over there (see leave_to_the_other).
        condition = f"{flow.key} eq {held} or {condition}"
    rows = SAPClient().get(endpoint, params={
        "$select": flow.fields,
        "$filter": condition,
        "$orderby": f"{flow.key} desc",
        "$top": 5,
    }).get("value") or []
    standing = {cint(row.get(flow.key)): row for row in rows if not is_cancelled(row)}
    found = standing.get(held) or next(iter(standing.values()), None)
    if not found and cancelled_too:
        # not the opposite document SAP raised to cancel it
        found = next((row for row in rows if row.get("CancelStatus") != "csCancellation"), None)
    return found


def link_to_sap(doc, flow, endpoint, cancelled_too=False):
    """If SAP already holds this document, take that one as ours.

    With `cancelled_too`, even one that was cancelled there before we knew
    it had arrived. That is SAP's answer as well: the next pull cancels ours
    (cancel_what_sap_did).
    """
    row = find_in_sap(doc, flow, endpoint, cancelled_too)
    if not row:
        return False
    entry, number = row.get(flow.key), row.get(flow.number)
    stamp(doc, SYNCED, flow.held_as(entry), number)
    note_pushed(endpoint, entry, doc.name)
    doc.flags.cancelled_there = is_cancelled(row)
    log_sap("Push", "Success", endpoint, doc.doctype, doc.name, entry,
            f"{flow.label} was already in SAP (DocNum {number}); linked to it "
            "instead of sending a second one"
            + (". It has been cancelled there" if doc.flags.cancelled_there else ""))
    return True


# ---------------------------------------------------- sending again
def resend_due():
    """Every few minutes: send again whatever failed long enough ago."""
    if not integration_enabled("auto_resend"):
        return
    with single_flight("auto_resend", seconds=600) as lock:
        if not lock.acquired:
            return
        # Cancelling first, and payments before what they paid: SAP does not
        # let go of a paid invoice, nor take a second payment for one.
        doctypes = list(dict.fromkeys(flow.doctype for flow in flows()))
        due = list(islice(chain(
            (entry for doctype in reversed(doctypes) for entry in _due(doctype, "cancel")),
            (entry for doctype in doctypes for entry in _due(doctype, "send")),
        ), RESEND_BATCH))
        if not due:
            return
        try:
            SAPClient().ping()
        except Exception as e:
            # Down for everybody. Trying each document would hold the worker
            # for the length of forty timeouts and use up their attempts.
            log_sap("Push", "Warning", "resend", message=(
                f"{len(due)} document(s) are waiting to be sent again, but SAP is not answering: "
                f"{str(e)[:300]}"))
            frappe.db.commit()
            return
        for entry in due:
            _attempt(*entry)


def _attempt(doctype, docname, action):
    """Send or cancel one of many. Trouble with it must not hold up the rest,
    and this one would be the first in line again next time."""
    try:
        return (cancel_in_sap if action == "cancel" else send)(doctype, docname)
    except Exception:
        trace = frappe.get_traceback()
        frappe.db.rollback()
        frappe.log_error(title=f"SAP: could not {action} {docname}", message=trace)
        frappe.db.commit()
        return False


def _due(doctype, action):
    """(doctype, name, action) for the documents whose turn has come. One small
    question per kind of document: this is asked every few minutes."""
    which, *others = [flow.filters for flow in _FLOWS[doctype]]
    which = {"docstatus": 2} if action == "cancel" else {
        fieldname: value for fieldname, value in which.items()
        if all(filters.get(fieldname) == value for filters in others)}
    now = now_datetime()
    waiting = [row.name for row in frappe.get_all(
        doctype, fields=["name", "custom_sap_sync_status", "modified"], limit=500, filters=dict(
            which, custom_sap_sync_status=("in", [CANCEL_FAILED if action == "cancel" else FAILED, PENDING])))
        # Pending for a quarter of an hour means the job that had it is gone.
        if row.custom_sap_sync_status != PENDING or get_datetime(row.modified) < add_to_date(now, minutes=-15)]
    if not waiting:
        return

    failures = _failures(doctype, waiting)
    for name in waiting:
        count, last = failures.get(name, (0, None))
        if count >= GIVE_UP_AFTER:
            continue
        if count and last and get_datetime(last) > add_to_date(
                now, minutes=-RESEND_AFTER[min(count, len(RESEND_AFTER)) - 1]):
            continue
        doc = frappe.get_doc(doctype, name)
        flow = flow_for(doc)
        if not flow:
            continue
        if action == "cancel":
            if not flow.cancels:
                continue
        elif not _still_wanted(doc, flow) or not flow.automatic(doc):
            continue                    # sent by hand: a person decides again
        yield doctype, name, action


def _failures(doctype, names):
    """{name: (failures since it last worked, when the latest was)}.

    The log is the count, so there is nothing else to keep in step with it.
    """
    rows = frappe.db.sql(
        """
        SELECT failed.reference_name, COUNT(*), MAX(failed.creation)
        FROM `tabSAP Integration Log` failed
        LEFT JOIN (
            SELECT reference_name, MAX(creation) AS at
            FROM `tabSAP Integration Log`
            WHERE direction = 'Push' AND status = 'Success'
              AND reference_doctype = %(doctype)s AND reference_name IN %(names)s
            GROUP BY reference_name
        ) worked ON worked.reference_name = failed.reference_name
        WHERE failed.direction = 'Push' AND failed.status = 'Failed'
          AND failed.reference_doctype = %(doctype)s AND failed.reference_name IN %(names)s
          AND (worked.at IS NULL OR failed.creation > worked.at)
        GROUP BY failed.reference_name
        """,
        {"doctype": doctype, "names": tuple(names)},
    )
    return {name: (cint(count), last) for name, count, last in rows}


# ------------------------------------------------------------ cancelling
def queue_cancel(doc):
    """Cancel SAP's copy once the cancellation here is saved for good."""
    if not integration_enabled() or doc.flags.get("cancelled_in_sap"):
        return
    flow = flow_for(doc)
    if flow and flow.take_back:
        return _leave_to_a_person(doc, flow)
    if not flow or not flow.cancels or leave_to_the_other(doc):
        return
    if entered_in_sap(doc) or not integration_enabled("push_cancellations"):
        return
    if not in_sap(doc) and not doc.get("custom_sap_sync_status"):
        return                                  # was never sent
    # Whoever looks for what was left undone finds it by this, should the job
    # be lost.
    stamp(doc, PENDING)
    frappe.enqueue(CANCEL_METHOD, queue="short", enqueue_after_commit=True,
                   doctype=doc.doctype, docname=doc.name)


def _leave_to_a_person(doc, flow):
    """Cancelled here, and only somebody in SAP can take it back there."""
    status = doc.get("custom_sap_sync_status")
    if in_sap(doc) or status == CHECK or (status == PENDING and sending_started(doc.name)):
        if integration_enabled("push_cancellations"):
            stamp(doc, CANCEL_FAILED)
            log_sap("Push", "Failed", flow.label, doc.doctype, doc.name,
                    message=f"{doc.name} was cancelled here. {flow.take_back.format(name=doc.name)}")
    elif status:
        stamp(doc, CANCELLED)                   # it never got there, and now it never will


def _is_left_there(doc, flow):
    """Whether it waits for a person to have taken it back in SAP."""
    return bool(flow and flow.take_back) and not _still_wanted(doc, flow) and (
        doc.get("custom_sap_sync_status") in (SYNCED, CHECK, CANCEL_FAILED))


def cancel_in_sap(doctype, docname):
    """Cancel SAP's copy of a document cancelled here. Returns what became of
    it, in a sentence, or False when it is still standing."""
    with single_flight(f"send:{doctype}:{docname}", seconds=180) as lock:
        if not lock.acquired:
            return False
        doc = frappe.get_doc(doctype, docname)
        flow = flow_for(doc)
        if not flow or not flow.cancels or cint(doc.docstatus) != 2 or entered_in_sap(doc):
            return False
        done = _cancel(doc, flow)
        frappe.db.commit()
        return done


def _cancel(doc, flow):
    endpoint = flow.doctype
    done = _("{0} is cancelled in SAP.").format(doc.name)
    if doc.get("custom_sap_sync_status") == CANCELLED:
        return done
    try:
        endpoint = flow.endpoint(doc)
        docentry = flow.key_of(doc)
        if flow.undo:
            flow.undo(doc)
            stamp(doc, CANCELLED)
            log_sap("Push", "Success", endpoint, doc.doctype, doc.name, docentry,
                    f"{flow.label} cancelled in SAP ({docentry})")
            return done
        if not docentry:
            # A send whose answer was lost may still have arrived.
            row = find_in_sap(doc, flow, endpoint)
            if not row:
                stamp(doc, CANCELLED)
                return done
            docentry = row.get(flow.key)
            # SAP may refuse, and then somebody has to know which one it is.
            stamp(doc, PENDING, flow.held_as(docentry), row.get(flow.number))
        else:
            left = leave_to_the_other(doc)
            if left:
                return left
            there = _in_sap_now(endpoint, docentry, flow)
            if is_cancelled(there):
                stamp(doc, CANCELLED)
                return done
            if flow.closes and there.get("DocumentStatus") == "bost_Close":
                done = _("{0} is cancelled. SAP had already closed its document {1}: what was delivered "
                         "from it there stands.").format(doc.name, doc.get("custom_sap_docnum") or docentry)
                stamp(doc, CANCELLED)
                log_sap("Push", "Warning", endpoint, doc.doctype, doc.name, docentry, done)
                return done
        SAPClient().cancel(endpoint, docentry, flow.cancel_action)
    except Exception as e:
        stamp(doc, CANCEL_FAILED)
        log_sap("Push", "Failed", endpoint, doc.doctype, doc.name, doc.get("custom_sap_docentry"),
                message=f"{doc.name} could not be cancelled in SAP. {explained(e)}")
        return False
    stamp(doc, CANCELLED)
    log_sap("Push", "Success", endpoint, doc.doctype, doc.name, docentry,
            f"{flow.label} cancelled in SAP (DocEntry {docentry})")
    return done


def leave_to_the_other(doc):
    """When one of two copies is cancelled, SAP's document stays for the other.

    Older versions could bring one of ours back in as a second document. Both
    carry SAP's number, and SAP has one for the two. Cancelling that, by us or
    by somebody who reads the number on the cancelled copy, would take the one
    still standing here down as well: the money would be gone altogether. So
    the cancelled copy gives the number up.

    Returns a sentence saying so, or None where there is no other copy.
    """
    docentry = (doc.get("custom_sap_docentry") or "").strip()
    if not docentry:
        return None
    twins = (frappe.get_doc(doc.doctype, name) for name in frappe.get_all(
        doc.doctype, pluck="name", order_by="creation asc",
        filters={"custom_sap_docentry": docentry, "docstatus": 1, "name": ("!=", doc.name)}))
    # An invoice and a credit note can have the same number.
    other = next((twin for twin in twins if flow_for(twin) is flow_for(doc)
                  and cint(twin.get("is_return")) == cint(doc.get("is_return"))), None)
    if not other:
        return None

    if entered_in_sap(other) and not entered_in_sap(doc):
        # The one that stays was entered here after all.
        other.db_set("custom_from_sap", 0, update_modified=False)
    message = _("{0} is cancelled. SAP keeps its document {1}, because {2} is the same one there "
                "and still stands.").format(doc.name, doc.get("custom_sap_docnum") or docentry, other.name)
    stamp(doc, CANCELLED, docentry="", docnum="")
    log_sap("Push", "Warning", "Cancel", doc.doctype, doc.name, docentry, message)
    return message


def _in_sap_now(endpoint, docentry, flow):
    """SAP's document as it stands, or {} when it is not found."""
    rows = SAPClient().get(endpoint, params={
        "$select": flow.fields, "$filter": f"{flow.key} eq {cint(docentry)}", "$top": 1,
    }).get("value") or []
    return rows[0] if rows else {}


# --------------------------------------------------------------- by hand
def show_on_form(doc, method=None):
    """onload: which buttons its form may show (public/js/sap_send_button.js).
    None at all for what does not go to SAP, or while that is switched off."""
    try:
        if doc.is_new() or (doc.meta.is_submittable and cint(doc.docstatus) == 0) or not integration_enabled():
            return
        flow = flow_for(doc)
        left = _is_left_there(doc, flow)
        if not flow or not (left or _is_kind(doc, flow)):
            return
        doc.set_onload("sap", {
            "send": not flow.blocked(doc),
            "cancel": flow.cancels,
            "remove": left,
            # Is SAP asked before anything goes there a second time?
            "asks": bool(flow.put or flow.find(doc)),
            "why": (why_not(doc.doctype, doc.name)
                    if doc.get("custom_sap_sync_status") in (FAILED, CANCEL_FAILED) else ""),
        })
    except Exception:
        # The document has to open all the same.
        frappe.log_error(title=f"SAP: buttons of {doc.name}", message=frappe.get_traceback(), defer_insert=True)


@frappe.whitelist()
def push_document(doctype, name, force=0):
    """Send one document on demand — the "Send to SAP" button, and "Resend"
    on a failed log entry."""
    doc = _for_sending(doctype, name)
    flow = flow_for(doc)
    if not flow or not _still_wanted(doc, flow):
        frappe.throw(_("{0} cannot go to SAP as it stands — submit it first.").format(name))
    blocked = flow.blocked(doc)
    if blocked:
        frappe.throw(blocked)
    if in_sap(doc) and not cint(force):
        frappe.throw(
            _("{0} is already in SAP as document {1}. Use Resend only if that document was removed there.")
            .format(name, doc.get("custom_sap_docnum") or doc.get("custom_sap_docentry") or "?")
        )

    with single_flight(f"send:{doctype}:{name}", seconds=180) as lock:
        if not lock.acquired:
            frappe.throw(_("{0} is being sent right now — try again in a moment.").format(name))
        if _half_sent(doc, flow):
            return _might_be_there(doc)
        # SAP is asked first even when forced: if the document is still
        # there, it is linked again and no second one is made.
        ok = _send(doc, flow, look_first=bool(doc.get("custom_sap_sync_status")), afresh=cint(force))
    frappe.db.commit()
    if ok:
        note_settled(name)
        number = doc.get("custom_sap_docnum") or doc.get("custom_sap_docentry") or ""
        if doc.flags.cancelled_there:
            return _("{0} had reached SAP as document {1}, and it was cancelled there. No second one was "
                     "sent; use Resend to SAP if there should be one.").format(name, number)
        return _("{0} is in SAP as document {1}.").format(name, number)
    if doc.get("custom_sap_sync_status") == CHECK:
        return _might_be_there(doc)
    return _("{0} could not be sent.").format(name) + " " + (
        why_not(doctype, name) or _("See the SAP Integration Log for the reason."))


@frappe.whitelist()
def mark_in_sap(doctype, name):
    """The "Found in SAP" button: somebody looked for a document SAP cannot be
    asked about, and it is there."""
    doc = _for_sending(doctype, name)
    if doc.get("custom_sap_sync_status") != CHECK:
        frappe.throw(_("{0} is not waiting for anybody to look for it.").format(name))
    stamp(doc, SYNCED)
    note_settled(name)
    log_sap("Push", "Success", flow_for(doc).label, doctype, name,
            message=f"Found in SAP by {frappe.session.user}")
    return _("{0} is marked as being in SAP.").format(name)


@frappe.whitelist()
def mark_removed(doctype, name):
    """The "Removed in SAP" button: somebody took back over there what SAP
    lets nobody cancel from outside."""
    doc = _for_sending(doctype, name)
    flow = flow_for(doc)
    if not _is_left_there(doc, flow):
        frappe.throw(_("{0} is not waiting for anybody to remove it from SAP.").format(name))
    stamp(doc, CANCELLED)
    log_sap("Push", "Success", flow.label, doctype, name, message=f"Removed in SAP by {frappe.session.user}")
    return _("{0} is marked as removed from SAP.").format(name)


@frappe.whitelist()
def cancel_document(doctype, name):
    """The "Cancel in SAP" button on a document cancelled here only."""
    doc = _for_sending(doctype, name)
    flow = flow_for(doc)
    if _is_left_there(doc, flow):
        frappe.throw(_(flow.take_back).format(name=name))
    if cint(doc.docstatus) != 2:
        frappe.throw(_("{0} is not cancelled here.").format(name))
    if entered_in_sap(doc):
        frappe.throw(_("{0} was entered in SAP, so it has to be cancelled there.").format(name))
    return (cancel_in_sap(doctype, name) or why_not(doctype, name)
            or _("SAP would not cancel {0}. See the SAP Integration Log for the reason.").format(name))


def _for_sending(doctype, name):
    if doctype not in {flow.doctype for flow in flows()}:
        frappe.throw(_("{0} does not go to SAP.").format(doctype))
    if not frappe.has_permission(doctype, "write", doc=name):
        raise frappe.PermissionError
    if not integration_enabled():
        frappe.throw(_("SAP integration is off — enable it in SAP Integration Settings first."))
    return frappe.get_doc(doctype, name)


@frappe.whitelist()
def resend_from_log(log_name):
    """Send again the document a failed log entry refers to."""
    log = frappe.get_doc("SAP Integration Log", log_name)
    if not log.reference_doctype or not log.reference_name:
        frappe.throw(_("This log entry is not tied to a document, so there is nothing to resend."))
    if not frappe.db.exists(log.reference_doctype, log.reference_name):
        frappe.throw(_("{0} {1} no longer exists.").format(log.reference_doctype, log.reference_name))
    doc = frappe.get_doc(log.reference_doctype, log.reference_name)
    if cint(doc.docstatus) == 2 or _is_left_there(doc, flow_for(doc)):
        return cancel_document(log.reference_doctype, log.reference_name)
    return push_document(log.reference_doctype, log.reference_name)


def push_pending(limit=100):
    """Everything not yet in SAP: what failed, plus what was never tried and
    was created on or after the go-live date — so switching the integration
    on never posts a site's whole history."""
    if not integration_enabled():
        return _("SAP integration is disabled — enable it in SAP Integration Settings first.")
    go_live = get_settings().get("go_live_date")

    def names(flow):
        found = _names(flow, "send", FAILED, limit) + _names(flow, "send", PENDING, limit)
        if go_live:
            found += frappe.get_all(
                flow.doctype,
                filters=dict(flow.filters, creation=(">=", str(go_live))),
                or_filters=[["custom_sap_sync_status", "is", "not set"],
                            ["custom_sap_sync_status", "=", ""]],
                pluck="name", limit=limit)
        return found

    return _send_all(names, limit) or _("Nothing pending — everything already in SAP.")


def retry_failed():
    """Try again whatever went wrong last time, due or not."""
    # Once each: a doctype can have several flows.
    stuck = list(dict.fromkeys(
        (flow.doctype, name) for flow in reversed(flows()) for status in (CANCEL_FAILED, PENDING)
        for name in _names(flow, "cancel", status, 50)))
    done = sum(bool(_attempt(doctype, name, "cancel")) for doctype, name in stuck)
    results = [_("Cancelled in SAP: {0} of {1}").format(done, len(stuck))] if stuck else []
    results.append(_send_all(lambda flow: _names(flow, "send", FAILED, 50), 50))
    return ", ".join(filter(None, results)) or _("Nothing to retry — no failed documents found.")


def _names(flow, action, status, limit):
    """Documents with that status which are to be sent, or to be cancelled."""
    if action == "cancel" and not flow.cancels:
        return []
    which = {"docstatus": 2} if action == "cancel" else flow.filters
    return frappe.get_all(flow.doctype, filters=dict(which, custom_sap_sync_status=status),
                          pluck="name", limit=limit)


def _send_all(names_for, limit):
    results = []
    for flow in flows():
        sent = tried = 0
        for name in list(dict.fromkeys(names_for(flow)))[:limit]:
            doc = frappe.get_doc(flow.doctype, name)
            if flow_for(doc) is not flow or flow.blocked(doc):
                continue
            tried += 1
            sent += bool(_attempt(flow.doctype, name, "send"))
        if tried:
            results.append(_("{0}: {1} of {2} sent").format(_(flow.label), sent, tried))
    frappe.db.commit()
    return ", ".join(results)
