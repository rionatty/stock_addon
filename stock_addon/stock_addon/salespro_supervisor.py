"""What a supervisor sees in the Sales Pro app: the work of the reps under them.

One rule: you see every rep below your own place in the Sales Person tree, so
the person on the top group sees the whole company. The place comes from the
login (user -> Employee -> Sales Person, which must be a group). A phone can
name a rep, but only one below that place is answered.

A rep's figures are the ones the rep's own reports show (salespro_reports):
an invoice counts for the reps in its Sales Team and for the van it was sold
from, and a return also for the reps of the invoice it returns. An invoice of
two reps shows with both and counts once in a total.

Nothing here changes a document. The only thing written is what a rep's phone
says about itself (phone).

Methods: /api/method/stock_addon.stock_addon.salespro_supervisor.<name>
"""

import base64

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, now_datetime

from stock_addon.stock_addon import salespro_reports as reports

# One request may not pull a year of the whole company.
MAX_DAYS = 93
MAX_ROWS = 200


# ── Who may see whom ────────────────────────────────────────────────────────


def _head():
	"""The signed-in user's group in the Sales Person tree, or None."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Please sign in."), frappe.PermissionError)
	employee = frappe.db.get_value("Employee", {"user_id": user}, "name")
	me = employee and frappe.db.get_value(
		"Sales Person",
		{"employee": employee},
		["name", "is_group", "lft", "rgt", "employee", "custom_mapped_warehouse"],
		as_dict=True,
	)
	return me if me and cint(me.is_group) else None


def _team():
	"""The supervisor and the reps below them, in the order of the tree."""
	me = _head()
	if not me:
		frappe.throw(_("Only the head of a sales team can see this."), frappe.PermissionError)
	rows = frappe.get_all(
		"Sales Person",
		filters={"is_group": 0, "lft": [">", me.lft], "rgt": ["<", me.rgt]},
		fields=[
			"name",
			"enabled",
			"employee",
			"parent_sales_person",
			"custom_mapped_warehouse",
			"custom_cash_account",
			"custom_route_names",
		],
		order_by="lft",
	)
	employees = [r.employee for r in rows if r.employee]
	people = {}
	if employees:
		people = {
			e.name: e
			for e in frappe.get_all(
				"Employee",
				filters={"name": ["in", employees]},
				fields=["name", "user_id", "cell_number"],
			)
		}
	team = {}
	for r in rows:
		person = people.get(r.employee) or frappe._dict()
		team[r.name] = frappe._dict(
			name=r.name,
			team=r.parent_sales_person or "",
			enabled=cint(r.enabled),
			employee=r.employee or "",
			user=person.user_id or "",
			mobile=person.cell_number or "",
			van=r.custom_mapped_warehouse or "",
			cash_account=r.custom_cash_account or "",
			route=r.custom_route_names or "",
		)
	# Every rep of the company is below them: what was sold without a rep is
	# theirs to see too, or their total would not be the company's.
	me.whole_company = not frappe.db.exists(
		"Sales Person", {"is_group": 0, "enabled": 1, "name": ["not in", list(team) or [""]]}
	)
	return me, team


def _one(team, sales_person):
	"""The reps a request is about: one of the team, or all of it."""
	if not sales_person:
		return team
	if sales_person not in team:
		frappe.throw(_("{0} is not in your team.").format(sales_person), frappe.PermissionError)
	return {sales_person: team[sales_person]}


def _in(values):
	"""For `IN %(x)s`, which may not be empty."""
	return tuple(v for v in values if v) or ("",)


# ── What they did ───────────────────────────────────────────────────────────


class _Work:
	"""The team's documents in a period, each read once for all reps. Every
	row carries `reps`: the reps it belongs to."""

	def __init__(self, team, f, t):
		self.team = team
		self.p = {
			"f": f,
			"t": t,
			"after": add_days(t, 1),
			"reps": _in(team),
			"vans": _in(r.van for r in team.values()),
			"users": _in(r.user for r in team.values()),
			"cash": _in(r.cash_account for r in team.values()),
			"people": _in(r.employee for r in team.values()),
		}

	def _sql(self, query):
		return frappe.db.sql(query, self.p, as_dict=True)

	def _by(self, field):
		out = {}
		for r in self.team.values():
			if r[field]:
				out.setdefault(r[field], []).append(r.name)
		return out

	def _tag(self, rows, links, keep_others=False):
		out = []
		for row in rows:
			row.reps = [r for r in self.team if r in links.get(row.name, ())]
			if row.reps or keep_others:
				out.append(row)
		return out

	def invoices(self, others=False, drafts=False):
		"""Invoices and returns; draft returns too, they wait for the office.
		`others`: also those of no rep in the team. `drafts`: only the drafts."""
		links = {}
		only = "AND si.docstatus = 0" if drafts else ""

		def link(rows):
			for r in rows:
				links.setdefault(r.parent, set()).add(r.rep)

		link(
			self._sql(
				f"""
				SELECT st.parent, st.sales_person AS rep
				FROM `tabSales Team` st JOIN `tabSales Invoice` si ON si.name = st.parent
				WHERE st.parenttype = 'Sales Invoice' AND st.sales_person IN %(reps)s
				  AND si.posting_date BETWEEN %(f)s AND %(t)s {only}
				"""
			)
		)
		link(
			self._sql(
				f"""
				SELECT si.name AS parent, st.sales_person AS rep
				FROM `tabSales Invoice` si
				JOIN `tabSales Team` st ON st.parent = si.return_against AND st.parenttype = 'Sales Invoice'
				WHERE si.is_return = 1 AND st.sales_person IN %(reps)s
				  AND si.posting_date BETWEEN %(f)s AND %(t)s {only}
				"""
			)
		)
		vans = self._by("van")
		for r in self._sql(
			f"""
			SELECT DISTINCT sii.parent, sii.warehouse
			FROM `tabSales Invoice Item` sii JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE sii.warehouse IN %(vans)s AND si.posting_date BETWEEN %(f)s AND %(t)s {only}
			"""
		):
			links.setdefault(r.parent, set()).update(vans.get(r.warehouse, ()))
		rows = self._sql(
			f"""
			SELECT si.name, si.customer, si.customer_name, si.posting_date, si.posting_time,
			       si.creation, si.grand_total, si.outstanding_amount, si.is_return, si.docstatus,
			       si.status, {_place("Sales Invoice", "si")}, {reports._optional_si_columns()}
			FROM `tabSales Invoice` si
			WHERE si.posting_date BETWEEN %(f)s AND %(t)s
			  AND (si.docstatus = 1 OR (si.docstatus = 0 AND si.is_return = 1)) {only}
			"""
		)
		return self._tag(rows, links, others)

	def payments(self, others=False):
		"""Money taken from customers, by the rep's login or into their cash
		account."""
		whose = "" if others else "AND (pe.owner IN %(users)s OR pe.paid_to IN %(cash)s)"
		rows = self._sql(
			f"""
			SELECT pe.name, pe.posting_date, pe.creation, pe.party AS customer,
			       pe.party_name AS customer_name, IFNULL(pe.mode_of_payment, '') AS mode_of_payment,
			       pe.paid_amount, pe.owner, IFNULL(pe.paid_to, '') AS paid_to,
			       {_place("Payment Entry", "pe")}
			FROM `tabPayment Entry` pe
			WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive' AND pe.party_type = 'Customer'
			  AND pe.posting_date BETWEEN %(f)s AND %(t)s {whose}
			"""
		)
		users, accounts = self._by("user"), self._by("cash_account")
		return self._tag(
			rows,
			{r.name: {*users.get(r.owner, ()), *accounts.get(r.paid_to, ())} for r in rows},
			others,
		)

	def orders(self, others=False):
		links = {}
		for r in self._sql(
			"""
			SELECT st.parent, st.sales_person AS rep
			FROM `tabSales Team` st JOIN `tabSales Order` so ON so.name = st.parent
			WHERE st.parenttype = 'Sales Order' AND st.sales_person IN %(reps)s
			  AND so.transaction_date BETWEEN %(f)s AND %(t)s
			"""
		):
			links.setdefault(r.parent, set()).add(r.rep)
		return self._tag(
			self._sql(
				f"""
				SELECT so.name, so.customer, so.customer_name, so.transaction_date AS posting_date,
				       so.creation, so.grand_total, so.docstatus, so.status, so.delivery_date,
				       {_place("Sales Order", "so")}
				FROM `tabSales Order` so
				WHERE so.docstatus < 2 AND so.transaction_date BETWEEN %(f)s AND %(t)s
				"""
			),
			links,
			others,
		)

	def expenses(self):
		if not _has("Field Expense"):
			return []
		rows = self._sql(
			"""
			SELECT fe.name, fe.sales_person, fe.expense_date AS posting_date, fe.creation,
			       fe.total_amount, IFNULL(fe.status, '') AS status, IFNULL(fe.remarks, '') AS note
			FROM `tabField Expense` fe
			WHERE fe.sales_person IN %(reps)s AND fe.expense_date BETWEEN %(f)s AND %(t)s
			  AND IFNULL(fe.status, '') != 'Cancelled'
			"""
		)
		return self._tag(rows, {r.name: {r.sales_person} for r in rows})

	def requests(self):
		"""Stock asked for the van, and sent back from it."""
		rows = self._sql(
			"""
			SELECT mr.name, mr.transaction_date AS posting_date, mr.creation, mr.docstatus, mr.status,
			       CASE WHEN mr.custom_van_return = 'Yes' THEN 1 ELSE 0 END AS is_return,
			       CASE WHEN mr.custom_van_return = 'Yes' THEN mr.set_from_warehouse
			            ELSE mr.set_warehouse END AS van,
			       IFNULL(mr.custom_total_stock_value, 0) AS value
			FROM `tabMaterial Request` mr
			WHERE mr.docstatus < 2 AND mr.transaction_date BETWEEN %(f)s AND %(t)s
			  AND ((mr.custom_van_request = 'Yes' AND mr.set_warehouse IN %(vans)s)
			    OR (mr.custom_van_return = 'Yes' AND mr.set_from_warehouse IN %(vans)s))
			"""
		)
		vans = self._by("van")
		return self._tag(rows, {r.name: vans.get(r.van, ()) for r in rows})

	def leaves(self):
		"""Leave asked for in the period and not answered yet (HRMS)."""
		if not _has("Leave Application"):
			return []
		rows = self._sql(
			"""
			SELECT la.name, la.employee, la.from_date AS posting_date, la.to_date, la.creation, la.status,
			       la.leave_type, la.total_leave_days, IFNULL(la.description, '') AS note
			FROM `tabLeave Application` la
			WHERE la.docstatus = 0 AND la.status = 'Open' AND la.employee IN %(people)s
			  AND la.creation >= %(f)s
			"""
		)
		people = self._by("employee")
		return self._tag(rows, {r.name: people.get(r.employee, ()) for r in rows})

	def visits(self):
		if not _has("Customer Visit"):
			return []
		rows = self._sql(
			"""
			SELECT cv.name, cv.sales_person, cv.customer, cv.customer_name, cv.visit_date AS posting_date,
			       cv.creation, cv.check_in, cv.check_out, IFNULL(cv.outcome, '') AS status,
			       IFNULL(cv.feedback, '') AS note, IFNULL(cv.custom_location_coordinates, '') AS place
			FROM `tabCustomer Visit` cv
			WHERE cv.sales_person IN %(reps)s AND cv.visit_date BETWEEN %(f)s AND %(t)s
			"""
		)
		return self._tag(rows, {r.name: {r.sales_person} for r in rows})

	def checks(self):
		"""Check-ins and check-outs (HRMS)."""
		if not _has("Employee Checkin"):
			return []
		people = self._by("employee")
		rows = self._sql(
			"""
			SELECT ec.name, ec.employee, ec.log_type, ec.time, ec.latitude, ec.longitude, ec.creation
			FROM `tabEmployee Checkin` ec
			WHERE ec.employee IN %(people)s AND ec.time >= %(f)s AND ec.time < %(after)s
			"""
		)
		for r in rows:
			r.posting_date = getdate(r.time)
			r.place = f"{r.latitude}, {r.longitude}" if flt(r.latitude) or flt(r.longitude) else ""
		return self._tag(rows, {r.name: people.get(r.employee, ()) for r in rows})

	def plan(self):
		"""The customers each rep should visit, from the active journey plans."""
		if not _has("Journey Plan"):
			return {}
		out = {}
		for r in self._sql(
			"""
			SELECT jp.sales_person, jpc.customer, jpc.customer_name, jpc.visit_day, jpc.frequency,
			       IFNULL(jpc.week, '') AS week
			FROM `tabJourney Plan Customer` jpc
			JOIN `tabJourney Plan` jp ON jp.name = jpc.parent
			WHERE jp.sales_person IN %(reps)s AND jp.status = 'Active' AND jp.docstatus = 1
			"""
		):
			out.setdefault(r.sales_person, []).append(r)
		return out


def _has(doctype):
	return bool(frappe.db.exists("DocType", doctype))


def _place(doctype, alias):
	"""Where a document was made ("lat, lng"), when this site stores it."""
	if frappe.get_meta(doctype).has_field("custom_location_coordinates"):
		return f"IFNULL({alias}.custom_location_coordinates, '') AS place"
	return "'' AS place"


# ── The team's day ──────────────────────────────────────────────────────────


@frappe.whitelist()
def me():
	"""Whether the signed-in user leads a team. Asked at sign-in, so this one
	answers a rep instead of refusing."""
	head = _head()
	if not head:
		return {"supervisor": 0}
	return {
		"supervisor": 1,
		"name": head.name,
		"employee": head.employee,
		"has_van": 1 if head.custom_mapped_warehouse else 0,
	}


@frappe.whitelist()
def overview(from_date, to_date):
	"""The period's figures for each rep, for each team below the supervisor
	and for all of it, plus how things stand now."""
	head, team = _team()
	f, t = reports._period(from_date, to_date, MAX_DAYS)
	work = _Work(team, f, t)
	invoices = work.invoices(head.whole_company)
	payments = work.payments(head.whole_company)
	orders = work.orders(head.whole_company)
	expenses, visits, checks = work.expenses(), work.visits(), work.checks()

	def figures(names):
		"""Of these reps together, each document once; None is everything."""

		def of(rows):
			return rows if names is None else [r for r in rows if names.intersection(r.reps)]

		mine = of(invoices)
		sales = [i for i in mine if not cint(i.is_return)]
		returns = [i for i in mine if cint(i.is_return)]
		money, booked = of(payments), of(orders)
		return {
			"sales": sum(flt(i.grand_total) for i in sales),
			"sales_count": len(sales),
			"customers": len({i.customer for i in sales}),
			"returns": -sum(flt(i.grand_total) for i in returns if cint(i.docstatus) == 1),
			"returns_waiting": -sum(flt(i.grand_total) for i in returns if cint(i.docstatus) == 0),
			"collected": sum(flt(p.paid_amount) for p in money),
			"cash": sum(flt(p.paid_amount) for p in money if p.mode_of_payment.strip().lower() == "cash"),
			"orders": sum(flt(o.grand_total) for o in booked),
			"orders_count": len(booked),
			"expenses": sum(flt(e.total_amount) for e in of(expenses)),
			"visits": len({(v.reps[0], str(v.posting_date), v.customer) for v in of(visits)}),
		}

	routes = _routes(work.plan(), visits, invoices, f, t)
	unpaid = _unpaid(work, head.whole_company)
	in_hand, phones = _cash_in_hand(work), _phones(team)
	latest = _latest([*_events_of(invoices, payments, orders, expenses, visits), *_checks(checks)])
	busy = {r for rows in (invoices, payments, orders, expenses, visits, checks) for d in rows for r in d.reps}

	reps = []
	for name, rep in team.items():
		# A rep who left stays in the periods they worked.
		if not rep.enabled and name not in busy:
			continue
		reps.append(
			{
				"name": name,
				"team": rep.team,
				"route": rep.route,
				"mobile": rep.mobile,
				"has_van": 1 if rep.van else 0,
				**figures({name}),
				**routes.get(name, {"planned": 0, "covered": 0}),
				**unpaid.get(name, {"unpaid": 0.0, "overdue": 0.0}),
				"cash_in_hand": in_hand.get(rep.cash_account),
				"check_in": _time_of(checks, name, "IN", first=True),
				"check_out": _time_of(checks, name, "OUT", first=False),
				"latest": latest.get(name),
				"phone": phones.get(name),
			}
		)

	def group(rows, names):
		return {
			**figures(names),
			"planned": sum(r["planned"] for r in rows),
			"covered": sum(r["covered"] for r in rows),
		}

	groups = []
	for g in dict.fromkeys(r["team"] for r in reps):
		rows = [r for r in reps if r["team"] == g]
		groups.append({"name": g, "reps": len(rows), **group(rows, {r["name"] for r in rows})})
	office = [r for r in [*invoices, *payments] if not r.reps]
	return {
		"name": head.name,
		"from_date": str(f),
		"to_date": str(t),
		"as_at": str(now_datetime())[:19],
		"whole_company": 1 if head.whole_company else 0,
		"total": {**group(reps, None), **unpaid[""]},
		"teams": groups,
		"reps": reps,
		# Sold or received at the office, by no rep.
		"office": {
			"sales": sum(flt(r.grand_total) for r in office if "is_return" in r and cint(r.docstatus) == 1),
			"collected": sum(flt(r.paid_amount) for r in office if "paid_amount" in r),
			"count": len(office),
		},
		"checks_kept": 1 if _has("Employee Checkin") else 0,
	}


def _routes(plan, visits, invoices, f, t):
	"""Planned customers and how many of them were visited or sold to, by rep:
	the rule of the reps' own route report."""
	seen = {}
	for r in [*visits, *(i for i in invoices if cint(i.docstatus) == 1 and not cint(i.is_return))]:
		for rep in r.reps:
			seen.setdefault((rep, str(r.posting_date)), set()).add(r.customer)
	out = {}
	for rep, rows in plan.items():
		planned = covered = 0
		d = f
		while d <= t:
			due = {p.customer for p in rows if _falls_on(p, d)}
			planned += len(due)
			covered += len(due & seen.get((rep, str(d)), set()))
			d = add_days(d, 1)
		out[rep] = {"planned": planned, "covered": covered}
	return out


def _falls_on(p, day):
	"""Whether a customer of a journey plan is due on `day`, as in
	salespro_reports.route_compliance."""
	if p.visit_day != day.strftime("%A"):
		return False
	cycle = "Week 1" if day.isocalendar()[1] % 2 == 1 else "Week 2"
	return p.frequency == "Weekly" or (p.frequency == "Bi-Weekly" and p.week == cycle)


def _unpaid(work, others=False):
	"""What customers still owe on the reps' invoices, now. "" is all of it;
	with `others`, also on the invoices of no rep in the team."""
	theirs = "" if others else "AND st.sales_person IS NOT NULL"
	rows = frappe.db.sql(
		f"""
		SELECT si.name, st.sales_person AS rep, si.outstanding_amount, si.due_date
		FROM `tabSales Invoice` si
		LEFT JOIN `tabSales Team` st ON st.parent = si.name AND st.parenttype = 'Sales Invoice'
			AND st.sales_person IN %(reps)s
		WHERE si.docstatus = 1 AND si.outstanding_amount > 0 {theirs}
		""",
		work.p,
		as_dict=True,
	)
	today, out, counted = getdate(), {"": {"unpaid": 0.0, "overdue": 0.0}}, set()
	for r in rows:
		keys = [r.rep] if r.rep else []
		if r.name not in counted:
			keys.append("")
		counted.add(r.name)
		for key in keys:
			sums = out.setdefault(key, {"unpaid": 0.0, "overdue": 0.0})
			sums["unpaid"] += flt(r.outstanding_amount)
			if r.due_date and getdate(r.due_date) < today:
				sums["overdue"] += flt(r.outstanding_amount)
	return out


def _cash_in_hand(work):
	"""The balance of each rep's cash account, now."""
	return {
		r.account: flt(r.balance)
		for r in frappe.db.sql(
			"""
			SELECT account, SUM(debit_in_account_currency - credit_in_account_currency) AS balance
			FROM `tabGL Entry`
			WHERE is_cancelled = 0 AND account IN %(cash)s
			GROUP BY account
			""",
			work.p,
			as_dict=True,
		)
	}


def _phones(team):
	if not _has("SalesPro Phone"):
		return {}
	return {
		p.pop("name"): p
		for p in frappe.get_all(
			"SalesPro Phone",
			filters={"name": ["in", _in(team)]},
			fields=[
				"name",
				"last_seen",
				"last_sync",
				"unsent",
				"unsent_value",
				"rejected",
				"app_build",
				"app_version",
				"android_version",
				"phone_model",
			],
			limit_page_length=0,
		)
	}


def _time_of(checks, rep, kind, first):
	times = [c.time for c in checks if rep in c.reps and (c.log_type or "").upper() == kind]
	return str((min if first else max)(times))[:19] if times else None


def _latest(events):
	"""Each rep's last thing done, with its time and place."""
	out = {}
	for e in events:
		for rep in e["reps"]:
			if e["at"] and e["at"] > (out.get(rep) or {"at": ""})["at"]:
				out[rep] = e
	return {
		rep: {k: e[k] for k in ("at", "kind", "customer_name", "place")} for rep, e in out.items()
	}


# ── Every transaction ───────────────────────────────────────────────────────


@frappe.whitelist()
def activity(from_date, to_date, sales_person=None, kind=None, search=None, start=0, limit=50):
	"""What was done in the period, newest first: by all of the team or one
	rep, of all kinds or some (comma separated), for customers matching
	`search`."""
	head, team = _team()
	f, t = reports._period(from_date, to_date, MAX_DAYS)
	work = _Work(_one(team, sales_person), f, t)
	others = head.whole_company and not sales_person
	wanted = {k for k in (kind or "").split(",") if k}

	def read(*kinds):
		return not wanted or wanted.intersection(kinds)

	events = [
		*_events_of(
			work.invoices(others) if read("sale", "return") else [],
			work.payments(others) if read("payment") else [],
			work.orders(others) if read("order") else [],
			work.expenses() if read("expense") else [],
			work.visits() if read("visit") else [],
		),
		*(_requests(work.requests()) if read("request", "van_return") else []),
		*(_checks(work.checks()) if read("check") else []),
	]
	if wanted:
		events = [e for e in events if e["kind"] in wanted]
	needle = (search or "").strip().lower()
	if needle:
		events = [
			e
			for e in events
			if needle in f"{e['customer_name']} {e['customer']} {e['name']} {' '.join(e['reps'])}".lower()
		]
	events.sort(key=lambda e: (e["at"] or e["date"], e["name"]), reverse=True)
	start, limit = max(cint(start), 0), min(max(cint(limit), 1), MAX_ROWS)
	return {
		"rows": events[start : start + limit],
		"count": len(events),
		"amount": sum(e["amount"] for e in events),
	}


def _event(doctype, kind, r, amount=0.0, **more):
	"""One line of the list. The time is when it reached the office, unless
	the document knows better; a document sent on a later day has no time."""
	date = str(r.posting_date)
	at = str(more.pop("at", None) or r.creation or "")[:19]
	return {
		"doctype": doctype,
		"name": r.name,
		"kind": kind,
		"date": date,
		"at": at if at[:10] == date else None,
		"reps": r.reps,
		"customer": r.customer or "",
		"customer_name": r.customer_name or r.customer or "",
		"amount": flt(amount),
		"status": r.status or "",
		"waiting": 1 if "docstatus" in r and cint(r.docstatus) == 0 else 0,
		"note": r.note or "",
		"place": r.place or "",
		**more,
	}


def _events_of(invoices, payments, orders, expenses, visits):
	for r in invoices:
		returned = cint(r.is_return)
		yield _event(
			"Sales Invoice",
			"return" if returned else "sale",
			r,
			r.grand_total,
			at=f"{r.posting_date} {_clock(r.posting_time)}",
			unpaid=flt(r.outstanding_amount),
			fiscal=1 if r.efris_fdn else 0,
		)
	for r in payments:
		yield _event("Payment Entry", "payment", r, r.paid_amount, mode=r.mode_of_payment)
	for r in orders:
		yield _event("Sales Order", "order", r, r.grand_total, deliver_on=str(r.delivery_date or ""))
	for r in expenses:
		yield _event("Field Expense", "expense", r, r.total_amount)
	for r in visits:
		yield _event("Customer Visit", "visit", r, at=r.check_in)


def _requests(rows):
	for r in rows:
		yield _event("Material Request", "van_return" if cint(r.is_return) else "request", r, r.value)


def _checks(rows):
	for r in rows:
		r.status = "Out" if (r.log_type or "").upper() == "OUT" else "In"
		yield _event("Employee Checkin", "check", r, at=r.time)


def _clock(value):
	"""08:05:09 from the timedelta (or text) a time column gives."""
	if hasattr(value, "total_seconds"):
		s = int(value.total_seconds())
		return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"
	h, m, s = (str(value or "0:0:0").split(".")[0].split(":") + ["0", "0"])[:3]
	return f"{cint(h):02d}:{cint(m):02d}:{cint(s):02d}"


# ── One document ────────────────────────────────────────────────────────────


@frappe.whitelist()
def document(doctype, name):
	"""One of the team's documents, to read."""
	head, team = _team()
	doc, reps = _theirs(head, team, doctype, name)
	d = _DOCUMENTS[doctype]
	return {
		"doctype": doctype,
		"name": name,
		"reps": reps,
		"date": str(doc.get(d["date"]) or "")[:10],
		"customer_name": doc.get("customer_name") or doc.get("party_name") or doc.get("customer") or "",
		"status": doc.get("status") or "",
		"waiting": 1 if d.get("submits") and doc.docstatus == 0 else 0,
		"amount": flt(doc.get(d["amount"])) if d.get("amount") else 0.0,
		"tax": flt(doc.get("total_taxes_and_charges")),
		"unpaid": flt(doc.get("outstanding_amount")),
		"lines": d["lines"](doc) if "lines" in d else [],
		"facts": [[_(label), str(v)] for label, v in d["facts"](doc) if v not in (None, "", 0)],
		"place": doc.get("custom_location_coordinates") or "",
		"signature": _image(doc.get("custom_receiver_signature")),
		"modified": str(doc.modified or ""),
	}


def _theirs(head, team, doctype, name):
	"""A document of the team, and its reps. Any other is refused with the
	same words, there or not: whether it exists is not theirs to know."""
	d = _DOCUMENTS.get(doctype)
	doc = frappe.get_doc(doctype, name) if d and frappe.db.exists(doctype, name) else None
	if doc and "is" in d and not d["is"](doc):
		doc = None
	reps = [r.name for r in team.values() if d["of"](doc, r)] if doc else []
	office = head.whole_company and doctype in ("Sales Invoice", "Payment Entry", "Sales Order")
	if not doc or not (reps or office):
		frappe.throw(_("This document is not one of your team's."), frappe.PermissionError)
	return doc, reps


def _item_lines(doc):
	return [
		{
			"name": i.item_name or i.item_code,
			"qty": flt(i.qty),
			"uom": i.uom or "",
			"amount": flt(i.get("amount")),
		}
		for i in doc.items
	]


def _paid_on(doc):
	return [
		{"name": r.reference_name, "qty": 0, "uom": "", "amount": flt(r.allocated_amount)}
		for r in doc.references
	]


def _on_team(doc, rep):
	return any(s.sales_person == rep.name for s in doc.get("sales_team") or [])


def _sold_by(doc, rep):
	return (
		_on_team(doc, rep)
		or (rep.van and any(i.warehouse == rep.van for i in doc.items))
		or (
			cint(doc.is_return)
			and doc.return_against
			and frappe.db.exists(
				"Sales Team",
				{"parenttype": "Sales Invoice", "parent": doc.return_against, "sales_person": rep.name},
			)
		)
	)


_DOCUMENTS = {
	"Sales Invoice": {
		"of": _sold_by,
		"date": "posting_date",
		"amount": "grand_total",
		"submits": 1,
		"lines": _item_lines,
		"facts": lambda d: [
			("Received by", d.get("custom_receiver_name")),
			("EFRIS number", d.get("custom_efris_fdn")),
			("Returns", d.return_against),
			("Reason", d.get("custom_return_reason")),
			("Due", d.due_date),
			("Remarks", d.remarks if d.remarks != "No Remarks" else ""),
		],
	},
	"Payment Entry": {
		# Never a supplier's or an employee's payment.
		"is": lambda d: d.payment_type == "Receive" and d.party_type == "Customer",
		"of": lambda d, rep: (rep.user and d.owner == rep.user)
		or (rep.cash_account and d.paid_to == rep.cash_account),
		"date": "posting_date",
		"amount": "paid_amount",
		"submits": 1,
		"lines": _paid_on,
		"facts": lambda d: [
			("Paid by", d.mode_of_payment),
			("Reference", d.reference_no),
			("Kept as credit", f"{flt(d.unallocated_amount):,.0f}" if flt(d.unallocated_amount) else ""),
		],
	},
	"Sales Order": {
		"of": _on_team,
		"date": "transaction_date",
		"amount": "grand_total",
		"submits": 1,
		"lines": _item_lines,
		"facts": lambda d: [
			("Deliver on", d.delivery_date),
			("Delivered", f"{flt(d.per_delivered):.0f}%" if flt(d.per_delivered) else ""),
			("Invoiced", f"{flt(d.per_billed):.0f}%" if flt(d.per_billed) else ""),
		],
	},
	"Material Request": {
		"of": lambda d, rep: rep.van
		and (
			(d.get("custom_van_request") == "Yes" and d.set_warehouse == rep.van)
			or (d.get("custom_van_return") == "Yes" and d.set_from_warehouse == rep.van)
		),
		"date": "transaction_date",
		"amount": "custom_total_stock_value",
		"submits": 1,
		"lines": lambda d: [
			{
				**row,
				"name": " · ".join(x for x in (row["name"], i.get("custom_return_reason")) if x),
				"amount": 0.0,
			}
			for row, i in zip(_item_lines(d), d.items)
		],
		"facts": lambda d: [
			("From", d.set_from_warehouse),
			("To", d.set_warehouse),
			("Note", d.get("custom_narration")),
		],
	},
	"Field Expense": {
		"of": lambda d, rep: d.sales_person == rep.name,
		"date": "expense_date",
		"amount": "total_amount",
		"lines": lambda d: [
			{
				"name": " · ".join(x for x in (r.get("expense_type"), r.get("description")) if x),
				"qty": 0,
				"uom": "",
				"amount": flt(r.amount),
			}
			for r in d.expense_items
		],
		"facts": lambda d: [("Remarks", d.remarks)],
	},
	"Leave Application": {
		"of": lambda d, rep: rep.employee and d.employee == rep.employee,
		"date": "from_date",
		"submits": 1,
		"facts": lambda d: [
			("Leave", d.leave_type),
			("From", d.from_date),
			("To", d.to_date),
			("Days", f"{flt(d.total_leave_days):g}"),
			("Reason", d.description),
		],
	},
	"Customer Visit": {
		"of": lambda d, rep: d.sales_person == rep.name,
		"date": "visit_date",
		"facts": lambda d: [
			("Came", str(d.check_in or "")[11:16]),
			("Left", str(d.check_out or "")[11:16]),
			("Outcome", d.outcome),
			("Notes", d.feedback),
			(
				"From the shop",
				f"{flt(d.get('custom_location_distance')):,.0f} m"
				if flt(d.get("custom_location_distance"))
				else "",
			),
		],
	},
}


def _image(value):
	"""A signature as a picture the app can draw. The person asking may have
	no right to open the file itself."""
	value = (value or "").strip()
	if not value or value.startswith("data:image"):
		return value
	try:
		file = frappe.get_doc("File", {"file_url": value})
		content = file.get_content()
		if isinstance(content, str):
			content = content.encode("latin-1", "ignore")
		if len(content) > 400_000:
			return ""
		return "data:image/png;base64," + base64.b64encode(content).decode()
	except Exception:
		return ""


# ── A rep's van and phone ───────────────────────────────────────────────────


@frappe.whitelist()
def van_stock(sales_person):
	"""What is in one rep's van now, and what it is worth."""
	_head, team = _team()
	rep = _one(team, sales_person)[sales_person]
	if not rep.van:
		return []
	return frappe.db.sql(
		"""
		SELECT i.item_name, b.actual_qty AS qty, i.stock_uom AS uom, b.stock_value AS value
		FROM `tabBin` b JOIN `tabItem` i ON i.name = b.item_code
		WHERE b.warehouse = %(van)s AND b.actual_qty != 0
		ORDER BY i.item_name
		""",
		{"van": rep.van},
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
def phone(
	last_sync=None,
	unsent=0,
	unsent_value=0,
	rejected=0,
	app_build=0,
	app_version="",
	android_version="",
	phone_model="",
):
	"""A rep's phone says how it is doing: what it has not sent yet, and which
	version of the app is on it. Kept once per rep."""
	rep = reports._rep()
	if not _has("SalesPro Phone"):
		return
	values = {
		"user": rep.user,
		"last_seen": now_datetime(),
		"last_sync": _when(last_sync),
		"unsent": cint(unsent),
		"unsent_value": flt(unsent_value),
		"rejected": cint(rejected),
		"app_build": cint(app_build),
		"app_version": str(app_version or "")[:40],
		"android_version": str(android_version or "")[:40],
		"phone_model": str(phone_model or "")[:100],
	}
	if frappe.db.exists("SalesPro Phone", rep.name):
		frappe.db.set_value("SalesPro Phone", rep.name, values)
	else:
		frappe.get_doc({"doctype": "SalesPro Phone", "sales_person": rep.name, **values}).insert(
			ignore_permissions=True, ignore_if_duplicate=True
		)


def _when(value):
	"""A time from a phone, or nothing when it is not one."""
	try:
		return frappe.utils.get_datetime(value) if value else None
	except Exception:
		return None
