# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""SAP Business One Service Layer client.

Session handling: Login once, cache the B1SESSION cookie in Redis for
20 minutes, transparently re-login on 401. All requests use
``verify=False`` because B1 Service Layer installs almost always run on
self-signed certificates.

Every module in this package goes through :class:`SAPClient`; every
success/failure is recorded in the "SAP Integration Log" doctype via
:func:`log_sap`.
"""

import json
import zlib
from urllib.parse import quote, urljoin

import requests
import urllib3

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, now_datetime

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SESSION_CACHE_KEY = "sap_b1_session_cookies"

# The database was busy for a moment. Nothing is wrong with the document, so
# it must not be put aside for a person: the next run finds it free.
DATABASE_BUSY = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)


class SAPError(frappe.ValidationError):
    """Subclassing ValidationError means whitelisted buttons surface the
    actual message as a clean red dialog instead of 'Server Error'."""

    # True when SAP answered and the answer was no; asking again later will
    # not change it. Otherwise SAP was not there to answer.
    refused = False
    # The HTTP status it answered with, where it answered.
    status = None
    # SAP's own number for what is wrong and its own words, where it gave
    # them, and what it had been sent.
    code = None
    said = ""
    payload = None


class SAPUnsure(SAPError):
    """SAP may have saved the document: it was sent, and no answer came back.

    Kept apart from an ordinary refusal because the two need opposite
    handling. A refused document is certainly not in SAP and can simply be
    sent again; this one has to be looked for there first, or sending it
    again books it twice.
    """
    pass


# -------------------------------------------------- naming where it came from
#
# What the ERPNext document number is called on the SAP side. It appears in
# Remarks, Comments and Memo — the fields a person reads in SAP — and names
# the system the number belongs to, which to anyone in SAP is Sales Pro
# rather than the framework underneath it.
#
# Written by the push and read back by the pull, so both take it from here.
# The pull used to carry its own copy of the wording: renaming the label on
# one side left it unable to recognise a single payment sent from here.
ORIGIN_LABEL = "SalesPro integration number"
# Documents already in SAP carry whatever the label was when they were sent.
ORIGIN_LABELS = (ORIGIN_LABEL, "ERPNext")


def origin_text(name):
    """The remark that says which ERPNext document this is."""
    return f"{ORIGIN_LABEL} {name}"


def origin_reference(text):
    """The ERPNext document name in a SAP remark, or None.

    Anything not starting with one of our labels is a remark somebody typed
    in SAP, and names nothing here.
    """
    text = (text or "").strip()
    for label in ORIGIN_LABELS:
        if text.startswith(label + " "):
            words = text[len(label):].split()
            return words[0] if words else None
    return None


def odata_text(value):
    """A value quoted for $filter: OData doubles an apostrophe."""
    return "'{0}'".format(str(value).replace("'", "''"))


def odata_key(value):
    """A key as it stands between the brackets of a resource path."""
    if isinstance(value, int):
        return str(value)
    # A code can hold a slash or a #, which would end the path there.
    return quote(odata_text(value), safe="'")


def _what_it_said(resp):
    """(SAP's number for an error, its words). How the two are written differs
    from one version of the Service Layer to the next."""
    try:
        error = resp.json()["error"]
        words = error.get("message")
        if isinstance(words, dict):
            words = words.get("value")
        return cint(error.get("code")), " ".join((words or "").split())
    except Exception:
        return None, ""


def is_cancelled(row):
    """A cancelled SAP document, or the opposite one SAP raised to cancel it.

    The second is not marked Cancelled — its CancelStatus is what says so. It
    carries the same reference as the document it cancels, so it is easily
    taken for the real one.
    """
    return row.get("Cancelled") == "tYES" or row.get("CancelStatus") in ("csYes", "csCancellation")


def get_settings():
    return frappe.get_cached_doc("SAP Integration Settings")


def integration_enabled(flag=None):
    """True when the integration master switch (and the given feature
    toggle, if any) is on. Never throws — a broken settings doc simply
    means 'disabled'."""
    try:
        settings = get_settings()
    except Exception:
        return False
    if not cint(settings.get("enabled")):
        return False
    if flag and not cint(settings.get(flag)):
        return False
    return True


class single_flight:
    """Stop two runs of the same sync overlapping.

    The hourly scheduler and the manual button live in different worker
    processes: without this they both pass the "does it exist?" check and
    both try to create the same master. Used as a context manager —
    ``acquired`` is False when another run already holds the lock.

    `fresh`: for a run that saves what it does as it goes. A transaction sees
    the database as it was when it began to read, and the minute's job reads
    long before it gets here. Without a new one it would not see what the run
    before it has brought in, and bring it in a second time.
    """

    def __init__(self, key, seconds=600, fresh=False):
        self.key = f"sap_sync_lock:{key}"
        self.seconds = seconds
        self.fresh = fresh
        self.acquired = False

    def __enter__(self):
        # Redis decides, in one step. Reading the key and then writing it
        # lets two workers both find it free.
        cache = frappe.cache()
        self.acquired = bool(cache.set(cache.make_key(self.key), 1, nx=True, ex=self.seconds))
        if self.acquired and self.fresh:
            frappe.db.commit()
        return self

    def extend(self):
        """Still at it. For work that can take longer than the lock lasts."""
        cache = frappe.cache()
        cache.expire(cache.make_key(self.key), self.seconds)

    def until_saved(self):
        """Hold on to it until what is done under it is saved, or thrown away.
        Before that nobody else can see it, and would do it again."""
        self.acquired = False           # leaving the block does not let go of it
        for ending in (frappe.db.after_commit, frappe.db.after_rollback):
            ending.add(self._let_go)

    def __exit__(self, *exc):
        if self.acquired:
            self._let_go()
        return False

    def _let_go(self):
        frappe.cache().delete_value(self.key)


# ------------------------------------------------- round-trip guarding
#
# A document pushed to SAP is invisible to the pull until its request
# commits — and the push itself holds that request open for the whole SAP
# round trip, up to 25 seconds. The mobile app posts invoices with
# docstatus 1, so the insert and the push share one request: for that
# whole window SAP has the document and the database does not, and a pull
# running in another worker sees a SAP invoice it can find no trace of
# here. It then imports it, and the invoice exists twice.
#
# Redis is not transactional, so a note written here is visible to the
# polling worker at once. That is the only thing that closes the window;
# every database check, however well written, cannot see uncommitted rows.
PUSHED_TTL = 7 * 24 * 3600      # long enough to outlive any scan window


def _pushed_key(endpoint, docentry):
    return f"sap_pushed:{endpoint}:{docentry}"


def _sending_key(reference):
    return f"sap_sending:{reference}"


def note_sending(reference):
    """Claim a document BEFORE the POST.

    SAP creates its copy while we are still waiting on the response, so
    there is a moment when the pull can see it and we do not yet know its
    DocEntry. The claim is keyed by the ERPNext name, which is what the
    push puts in NumAtCard, so the pull can match on that instead.

    It stands until the outcome is known (note_settled). One still standing
    when the document comes up again means the worker went down in between,
    or that the database made Frappe run the job a second time.
    """
    if reference:
        frappe.cache().set_value(_sending_key(reference), 1, expires_in_sec=PUSHED_TTL)


def note_settled(reference):
    """The send that was claimed has an outcome: refused, or in SAP and saved here."""
    frappe.cache().delete_value(_sending_key(reference))


def note_pushed(endpoint, docentry, reference=None):
    """Record the DocEntry SAP gave us, the moment it gives it."""
    if docentry is not None:
        frappe.cache().set_value(_pushed_key(endpoint, docentry),
                                 reference or "1", expires_in_sec=PUSHED_TTL)


def pushed_from_here(endpoint, docentry=None, reference=None):
    """Did this SAP document originate in ERPNext moments ago?

    Checked by the pull in addition to the database, not instead of it:
    the database is the durable answer and this is the one that works
    before the commit.
    """
    # expires=True: without it a "no" is remembered for the rest of this job,
    # which is exactly when the other worker writes its "yes".
    if docentry is not None and frappe.cache().get_value(_pushed_key(endpoint, docentry), expires=True):
        return True
    return sending_started(reference)


def sending_started(reference):
    """Whether a send of this document was begun and its outcome never recorded."""
    return bool(reference and frappe.cache().get_value(_sending_key(reference), expires=True))


def log_sap(direction, status, endpoint, reference_doctype=None,
            reference_name=None, sap_docentry=None, message=""):
    """Write one SAP Integration Log row. Never raises."""
    try:
        frappe.get_doc({
            "doctype": "SAP Integration Log",
            "direction": direction,
            "status": status,
            "endpoint": endpoint,
            "reference_doctype": reference_doctype,
            "reference_name": reference_name,
            "sap_docentry": str(sap_docentry) if sap_docentry is not None else None,
            "message": (message or "")[:10000],
        }).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "SAP Integration Log write failed")


def log_left_out(entity, problems):
    """What a reading of SAP's masters left out: one line in the log for all of
    it, and what to add to the message. The same list once a day only, for
    these are read every hour and would bury everything else there."""
    if not problems:
        return ""
    text = "\n".join(problems[:200])[:10000]
    last = frappe.get_all("SAP Integration Log", filters={
        "direction": "Masters", "status": "Warning", "endpoint": entity, "reference_name": ("is", "not set"),
        "creation": (">", add_to_date(now_datetime(), days=-1))},
        fields=["message"], order_by="creation desc", limit=1)
    if not last or last[0].message != text:
        log_sap("Masters", "Warning", entity, message=text)
    return ". " + _("{0} left out — see the SAP Integration Log.").format(len(problems))


def _never_sent(error):
    """Whether a failed request certainly never reached SAP.

    A connection that could not be opened sent nothing. One that dropped, or
    timed out waiting for the reply, may have delivered the document first.
    An SSL error can be either: the greeting failed, or the reply was damaged.
    """
    if isinstance(error, (requests.exceptions.ConnectTimeout, requests.exceptions.ProxyError)):
        return True
    cause = error.args[0] if error.args else None
    return isinstance(getattr(cause, "reason", None), urllib3.exceptions.NewConnectionError)


class SAPClient:
    def __init__(self, settings=None):
        self.settings = settings or get_settings()
        if not self.settings.service_layer_url:
            frappe.throw(_("SAP Integration Settings: Service Layer URL is not set."))
        self.base_url = (self.settings.service_layer_url or "").rstrip("/")

    # ------------------------------------------------------------ session
    def login(self):
        password = self.settings.get_password("password", raise_exception=False) or ""
        try:
            resp = requests.post(
                f"{self.base_url}/Login",
                json={
                    "CompanyDB": self.settings.company_db,
                    "UserName": self.settings.username,
                    "Password": password,
                },
                verify=False,
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            raise SAPError(f"SAP Login failed: no answer from SAP ({str(e)[:300]})") from e
        if resp.status_code != 200:
            raise SAPError(f"SAP Login failed ({resp.status_code}): {_what_it_said(resp)[1] or resp.text[:500]}")
        cookies = resp.cookies.get_dict()
        frappe.cache().set_value(SESSION_CACHE_KEY, json.dumps(cookies), expires_in_sec=20 * 60)
        return cookies

    def _cookies(self):
        raw = frappe.cache().get_value(SESSION_CACHE_KEY)
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                pass
        return self.login()

    # ------------------------------------------------------------ requests
    def request(self, method, endpoint, payload=None, params=None, _retry=True, timeout=25,
                headers=None):
        # SAP's link to the next page is a whole path on some versions
        # ("/b1s/v1/Items?$skip=20") and a bare one on others.
        url = urljoin(f"{self.base_url}/", endpoint)
        # Outside the try: failing to sign in means the document never left.
        cookies = self._cookies()
        try:
            resp = requests.request(
                method, url,
                json=payload,
                params=params,
                cookies=cookies,
                headers={"Prefer": "odata.maxpagesize=500", **(headers or {})},
                verify=False,
                # An unreachable SAP should fail quickly. Failures are sent
                # again later, so a short timeout costs nothing.
                timeout=timeout,
            )
        except requests.exceptions.RequestException as e:
            message = f"{method} {endpoint} failed: no answer from SAP ({str(e)[:300]})"
            if method != "GET" and not _never_sent(e):
                raise SAPUnsure(message) from e
            raise SAPError(message) from e
        if resp.status_code == 401 and _retry:
            self.login()
            return self.request(method, endpoint, payload=payload, params=params,
                                _retry=False, timeout=timeout, headers=headers)
        if resp.status_code >= 400:
            message = f"{method} {endpoint} failed ({resp.status_code}): {resp.text[:1000]}"
            # 4xx is SAP saying no. 5xx is a server or proxy falling over,
            # possibly after the document was saved.
            refused = resp.status_code < 500
            error = (SAPError if refused or method == "GET" else SAPUnsure)(message)
            error.refused = refused
            error.status = resp.status_code
            error.code, error.said = _what_it_said(resp)
            error.payload = payload
            raise error
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as e:
            # Accepted, but something on the way put its own page in place of
            # SAP's answer.
            message = f"{method} {endpoint}: SAP's answer could not be read ({resp.text[:300]})"
            raise (SAPError if method == "GET" else SAPUnsure)(message) from e

    def get(self, endpoint, params=None):
        return self.request("GET", endpoint, params=params)

    def post(self, endpoint, payload):
        return self.request("POST", endpoint, payload=payload)

    def cancel(self, endpoint, docentry, action="Cancel"):
        """Cancel one document in SAP, the way its Cancel menu does."""
        return self.request("POST", f"{endpoint}({cint(docentry)})/{action}")

    def get_one(self, endpoint, key, select=None):
        """One record by its key, or None where SAP has no such record."""
        try:
            return self.get(f"{endpoint}({odata_key(key)})",
                            params={"$select": select} if select else None)
        except SAPError as e:
            if e.status == 404:
                return None
            raise

    def patch(self, endpoint, key, payload, replace_lists=False):
        """Change one record. SAP changes only what is named here; a list is
        added to, unless `replace_lists` says it is the whole of it."""
        return self.request(
            "PATCH", f"{endpoint}({odata_key(key)})", payload=payload,
            headers={"B1S-ReplaceCollectionsOnPatch": "true"} if replace_lists else None)

    def query(self, name, text):
        """The rows of an SQL query, for what no entity shows: how much of a
        batch is in which warehouse, for one.

        SAP runs only queries that were saved there first, and only on tables
        it allows. Raises where this install has none of it: it came with
        version 10.0 FP 2011 and needs an authorization of its own.
        """
        # The text is part of the name, so a query that changes here is a new
        # one there and never the old one by mistake.
        code = f"SalesPro_{name}_{zlib.crc32(text.encode()):08x}"
        try:
            return self.get_all(f"SQLQueries({odata_key(code)})/List")
        except SAPError as e:
            if e.status not in (400, 404):
                raise
        self.post("SQLQueries", {"SqlCode": code, "SqlName": f"SalesPro {name}", "SqlText": text})
        return self.get_all(f"SQLQueries({odata_key(code)})/List")

    def get_all(self, endpoint, params=None, max_pages=2000):
        """GET with odata paging — follows odata.nextLink and returns the
        combined ``value`` list, never more than a ``$top`` that was asked for.

        All of it or an error: what is missing from a list cut short would be
        taken for something SAP no longer has."""
        wanted = cint((params or {}).get("$top"))
        result = self.get(endpoint, params=params)
        rows = list(result.get("value", []))
        pages = 0

        def _next(res):
            # b1s/v1 (OData v3) uses "odata.nextLink"; b1s/v2 (OData v4)
            # uses "@odata.nextLink"
            return res.get("odata.nextLink") or res.get("@odata.nextLink")

        while _next(result) and pages < max_pages and not (wanted and len(rows) >= wanted):
            result = self.get(_next(result))
            rows.extend(result.get("value", []))
            pages += 1
        if _next(result) and not (wanted and len(rows) >= wanted):
            raise SAPError(f"{endpoint}: more than {len(rows)} rows, and still not the end of the list")
        return rows[:wanted] if wanted else rows

    def ping(self):
        """Raise unless SAP is answering. One small read."""
        self.request("GET", "Currencies", params={"$select": "Code", "$top": 1}, timeout=10)

    def entity_sets(self):
        """EntitySet names this Service Layer install actually exposes.

        Entity naming varies between B1 versions, so rather than guessing
        (and getting a 400 "invalid resource"), read $metadata and match
        against what is really there. Cached for the session — the
        document is large and never changes at runtime.
        """
        cached = frappe.cache().get_value("sap_b1_entity_sets")
        if cached:
            return json.loads(cached)
        resp = requests.get(
            f"{self.base_url}/$metadata",
            cookies=self._cookies(), verify=False, timeout=60,
        )
        if resp.status_code != 200:
            raise SAPError(f"Could not read SAP $metadata ({resp.status_code})")
        import re as _re
        names = sorted(set(_re.findall(r'EntitySet\s+Name="([^"]+)"', resp.text)))
        # never cache an empty result — a parse that matched nothing would
        # otherwise look like "this install exposes no entities" for an hour
        if names:
            frappe.cache().set_value("sap_b1_entity_sets", json.dumps(names), expires_in_sec=3600)
        return names

    def probe_entity(self, candidates):
        """First candidate whose resource path actually responds.

        More reliable than reading $metadata: it tests the exact thing
        that matters — whether SAP serves that path — and does not depend
        on the metadata document being parseable. The winner is cached so
        this costs one request per sync, not per call.
        """
        cache_key = "sap_b1_entity:" + "|".join(candidates)
        cached = frappe.cache().get_value(cache_key)
        if cached:
            return cached
        for name in candidates:
            try:
                self.get(name, params={"$top": 1})
            except Exception:
                continue
            frappe.cache().set_value(cache_key, name, expires_in_sec=3600)
            return name
        return None

    def has_property(self, entity, prop, use_cache=True):
        """Whether ``entity`` really exposes ``prop`` — typically a U_ user
        field.

        Asks SAP to ``$select`` it: 200 means the property is there, 400
        means it is not. That is decisive in a way reading a sample row is
        not, because Service Layer omits null properties from its JSON —
        a user field that exists but has never been filled is invisible in
        a row, and we would wrongly conclude it is missing.

        Both answers are cached for ten minutes, so a fifteen-second pull
        does not re-ask a settled question, and a field added in SAP is
        picked up without a restart.
        """
        if not entity or not prop:
            return False
        cache_key = f"sap_b1_prop:{entity}:{prop}"
        if use_cache:
            cached = frappe.cache().get_value(cache_key)
            if cached is not None:
                return cached == "1"
        try:
            self.get(entity, params={"$select": prop, "$top": 1})
            answer = True
        except Exception:
            answer = False
        frappe.cache().set_value(cache_key, "1" if answer else "0", expires_in_sec=600)
        return answer

    def user_fields(self, entity):
        """The U_ user fields visible on a sample row of ``entity``.

        A hint for diagnostics, not proof: null user fields are omitted
        from the JSON, so this under-reports. Use has_property() to settle
        whether a specific field exists.
        """
        try:
            rows = self.get(entity, params={"$top": 1}).get("value") or []
        except Exception:
            return []
        if not rows:
            return []
        return sorted(k for k in rows[0] if k.startswith("U_"))

    def find_entity(self, *keywords):
        """First EntitySet whose name contains every keyword (case
        insensitive), or None. Lets a tier bind to whatever this install
        calls the thing instead of a hard-coded guess."""
        wanted = [k.lower() for k in keywords]
        for name in self.entity_sets():
            lowered = name.lower()
            if all(k in lowered for k in wanted):
                return name
        return None

    def test(self):
        """Login and return a human-readable success line."""
        self.login()
        return _("Connected to SAP B1 company {0} at {1}").format(
            self.settings.company_db, self.base_url
        )
