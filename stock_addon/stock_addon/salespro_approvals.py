"""Answering a team's requests from the Sales Pro app.

Stock requests, van returns, credit notes and expenses reach the office as
drafts, and leave as an open application. The head of a sales team can approve
or refuse those of the reps below them (salespro_supervisor), when their login
may do the same at a desk: no permission is skipped here.

Refusing a draft discards it: it stays on record as cancelled, and nothing is
posted to stock, to the accounts or to URA.

Methods: /api/method/stock_addon.stock_addon.salespro_approvals.<name>
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, getdate, now_datetime

from stock_addon.stock_addon import salespro_reports as reports
from stock_addon.stock_addon import salespro_supervisor as supervisor
from stock_addon.stock_addon.doctype.field_expense.field_expense import make_journal_entry

# Older drafts were forgotten or settled in another way.
WAITING_DAYS = 60
ANSWER_DAYS = 14


def _may_submit(doctype, doc=None):
	return frappe.has_permission(doctype, "submit", doc=doc)


def _may_post_expense(doctype, doc=None):
	# Posting submits a Journal Entry: make_journal_entry asks for the same.
	return frappe.has_permission(doctype, "write", doc=doc) and frappe.has_permission(
		"Journal Entry", "submit"
	)


def _post_expense(doc):
	make_journal_entry(doc.name)


def _cancel_expense(doc):
	doc.status = "Cancelled"
	doc.save()


def _discard(doc):
	if hasattr(doc, "discard"):
		doc.discard()
		return
	# Frappe 15 has no discard: the same, done here.
	doc.check_if_locked()
	doc.check_permission("write")
	doc.db_set({"docstatus": 2, "status": "Cancelled"})


def _answer_leave(status):
	def answer(doc):
		doc.status = status
		doc.submit()

	return answer


_KINDS = {
	"Material Request": {
		"open": lambda d: d.docstatus == 0,
		"may": _may_submit,
		"approve": lambda d: d.submit(),
		"refuse": _discard,
	},
	"Sales Invoice": {
		"open": lambda d: d.docstatus == 0 and cint(d.is_return),
		"may": _may_submit,
		"approve": lambda d: d.submit(),
		"refuse": _discard,
	},
	"Field Expense": {
		"open": lambda d: d.status == "Draft" and not d.journal_entry,
		"may": _may_post_expense,
		"approve": _post_expense,
		"refuse": _cancel_expense,
	},
	"Leave Application": {
		"open": lambda d: d.docstatus == 0 and d.status == "Open",
		"may": _may_submit,
		"approve": _answer_leave("Approved"),
		"refuse": _answer_leave("Rejected"),
	},
}


@frappe.whitelist()
def waiting():
	"""What waits for an answer, longest first. `can` says whether this login
	may give it; the rest is only shown."""
	_head, team = supervisor._team()
	today = getdate()
	work = supervisor._Work(team, add_days(today, -WAITING_DAYS), add_days(today, 1))
	drafts = work.invoices(drafts=True)
	requests = [r for r in work.requests() if cint(r.docstatus) == 0]
	expenses = [r for r in work.expenses() if r.status == "Draft"]
	leaves = work.leaves()
	rows = [
		*supervisor._requests(requests),
		*supervisor._events_of(drafts, [], [], expenses, []),
		*(
			supervisor._event(
				"Leave Application", "leave", r, leave=r.leave_type, days=r.total_leave_days, to=str(r.to_date)
			)
			for r in leaves
		),
	]
	asked = {(r.name): str(r.creation)[:19] for r in [*requests, *drafts, *expenses, *leaves]}
	can = {d: 1 if _KINDS[d]["may"](d) else 0 for d in {r["doctype"] for r in rows}}
	for r in rows:
		r["asked"] = asked[r["name"]]
		r["can"] = can[r["doctype"]]
	return sorted(rows, key=lambda r: r["asked"])


@frappe.whitelist(methods=["POST"])
def answer(doctype, name, approve, reason="", modified=""):
	"""Approve (1) or refuse (0) one of them. `modified` is what
	supervisor.document gave: a request changed since then is not answered."""
	head, team = supervisor._team()
	kind = _KINDS.get(doctype)
	if not kind:
		frappe.throw(_("This cannot be approved from the phone."), frappe.PermissionError)
	doc, reps = supervisor._theirs(head, team, doctype, name)
	if not reps:
		frappe.throw(_("This document is not one of your team's."), frappe.PermissionError)
	if not kind["open"](doc):
		frappe.throw(_("This was already answered."))
	if modified and str(doc.modified) != str(modified):
		frappe.throw(_("This was changed after you opened it. Please look at it again."))
	if not kind["may"](doctype, doc):
		frappe.throw(_("Your login may not approve this. Please ask the office."), frappe.PermissionError)
	yes, reason = cint(approve), str(reason or "").strip()[:500]
	if not yes and not reason:
		frappe.throw(_("Please say why it is refused."))
	kind["approve" if yes else "refuse"](doc)
	said = _("Approved in Sales Pro") if yes else _("Refused in Sales Pro")
	doc.add_comment("Comment", f"{said}: {escape_html(reason)}" if reason else said)
	_tell(doc, reps, yes, reason)
	return {"approved": yes}


def _tell(doc, reps, yes, reason):
	"""Keep the answer for the reps' phones."""
	if not supervisor._has("SalesPro Approval"):
		return
	amount = supervisor._DOCUMENTS[doc.doctype].get("amount")
	for rep in reps:
		frappe.get_doc(
			{
				"doctype": "SalesPro Approval",
				"sales_person": rep,
				"document_type": doc.doctype,
				"document_name": doc.name,
				"answer": "Approved" if yes else "Refused",
				"reason": reason,
				"answered_by": frappe.session.user,
				"answered_on": now_datetime(),
				"customer_name": doc.get("customer_name") or "",
				"amount": doc.get(amount) if amount else 0,
				"is_return": 1 if doc.get("custom_van_return") == "Yes" else 0,
			}
		).insert(ignore_permissions=True)


@frappe.whitelist()
def answers():
	"""What was answered lately on the signed-in rep's own requests."""
	rep = reports._rep()
	if not supervisor._has("SalesPro Approval"):
		return []
	return frappe.get_all(
		"SalesPro Approval",
		filters={"sales_person": rep.name, "answered_on": [">=", add_days(getdate(), -ANSWER_DAYS)]},
		fields=[
			"name",
			"document_type",
			"document_name",
			"answer",
			"reason",
			"answered_on",
			"customer_name",
			"amount",
			"is_return",
		],
		order_by="answered_on desc",
		limit_page_length=50,
	)
