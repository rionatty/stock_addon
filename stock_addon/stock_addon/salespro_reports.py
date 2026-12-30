"""Report data for the Sales Pro mobile app.

Every figure here is worked out on the server for ONE rep: the signed-in
user's Sales Person (user -> Employee -> Sales Person). The phone never says
whose figures it wants, so it can't ask for another rep's.

"The rep's sales" means the same thing in every report: submitted Sales
Invoices where the rep is in the invoice's Sales Team, or that were sold from
the rep's van, plus returns against those invoices. Returns count NEGATIVE
(they are subtracted) whichever warehouse the goods went back to: Expiry and
Damaged returns are moved to the expiry store, so the phone's old van filter
never subtracted them. The phone used to add these figures up itself, one
page of rows at a time, and each report did it differently.

Methods: /api/method/stock_addon.stock_addon.salespro_reports.<name>
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate

# One request may not pull years of data.
MAX_DAYS = 400

# The rep's invoices, for a query whose Sales Invoice alias is `si`.
# Parameters: sp (Sales Person), van (the rep's van warehouse, may be '').
_REP_SCOPE = """(
	EXISTS (
		SELECT 1 FROM `tabSales Team` st
		WHERE st.parenttype = 'Sales Invoice' AND st.parent = si.name
		  AND st.sales_person = %(sp)s)
	OR (%(van)s != '' AND EXISTS (
		SELECT 1 FROM `tabSales Invoice Item` vi
		WHERE vi.parent = si.name AND vi.warehouse = %(van)s))
	OR (si.is_return = 1 AND si.return_against IN (
		SELECT st2.parent FROM `tabSales Team` st2
		WHERE st2.parenttype = 'Sales Invoice' AND st2.sales_person = %(sp)s))
)"""


def _rep():
	"""The signed-in user's Sales Person, van and cash account."""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Please sign in."), frappe.PermissionError)
	employee = frappe.db.get_value("Employee", {"user_id": user}, "name")
	if not employee:
		frappe.throw(
			_("No Employee is linked to user {0}.").format(user), frappe.PermissionError
		)
	rep = frappe.db.get_value(
		"Sales Person",
		{"employee": employee},
		["name", "custom_mapped_warehouse", "custom_cash_account"],
		as_dict=True,
	)
	if not rep:
		frappe.throw(
			_("No Sales Person is linked to employee {0}.").format(employee),
			frappe.PermissionError,
		)
	rep.van = rep.custom_mapped_warehouse or ""
	rep.cash_account = rep.custom_cash_account or ""
	rep.user = user
	return rep


def _period(from_date, to_date, max_days=MAX_DAYS):
	f, t = getdate(from_date), getdate(to_date)
	if f > t:
		frappe.throw(_("The From date is after the To date."))
	if date_diff(t, f) > max_days:
		frappe.throw(_("Please choose a period of at most {0} days.").format(max_days))
	return f, t


def _optional_si_columns():
	"""EFRIS number and return reason, when those fields exist on this site."""
	meta = frappe.get_meta("Sales Invoice")
	cols = []
	for field, alias in (("custom_efris_fdn", "efris_fdn"), ("custom_return_reason", "return_reason")):
		cols.append(f"IFNULL(si.`{field}`, '') AS {alias}" if meta.has_field(field) else f"'' AS {alias}")
	return ", ".join(cols)


@frappe.whitelist()
def sales_invoices(from_date, to_date, include_draft_returns=1):
	"""The rep's invoices and returns in the period (returns NEGATIVE).

	Draft returns — credit notes waiting for the back office, which is how the
	app creates every credit note — are included when asked, with docstatus 0,
	so reports can show them as pending instead of leaving returns out."""
	rep = _rep()
	f, t = _period(from_date, to_date)
	status = (
		"(si.docstatus = 1 OR (si.docstatus = 0 AND si.is_return = 1))"
		if cint(include_draft_returns)
		else "si.docstatus = 1"
	)
	return frappe.db.sql(
		f"""
		SELECT si.name, si.customer, si.customer_name, si.posting_date, si.posting_time,
		       si.due_date, si.grand_total, si.rounded_total, si.base_net_total,
		       si.outstanding_amount, si.is_return, IFNULL(si.return_against, '') AS return_against,
		       si.docstatus, si.status, {_optional_si_columns()}
		FROM `tabSales Invoice` si
		WHERE si.posting_date BETWEEN %(f)s AND %(t)s
		  AND {status}
		  AND {_REP_SCOPE}
		ORDER BY si.posting_date DESC, si.posting_time DESC, si.name DESC
		""",
		{"f": f, "t": t, "sp": rep.name, "van": rep.van},
		as_dict=True,
	)


@frappe.whitelist()
def collections(from_date, to_date):
	"""Every payment the rep took in the period — made from the app by this
	user, or paid into the rep's cash account — with what each one paid on
	which invoice. Payments on old debts and on-account money are included."""
	rep = _rep()
	f, t = _period(from_date, to_date)
	payments = frappe.db.sql(
		"""
		SELECT pe.name, pe.posting_date, pe.party AS customer, pe.party_name AS customer_name,
		       IFNULL(pe.mode_of_payment, '') AS mode_of_payment, pe.paid_amount,
		       pe.unallocated_amount, IFNULL(pe.paid_to, '') AS paid_to,
		       IFNULL(pe.reference_no, '') AS reference_no
		FROM `tabPayment Entry` pe
		WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive' AND pe.party_type = 'Customer'
		  AND pe.posting_date BETWEEN %(f)s AND %(t)s
		  AND (pe.owner = %(user)s OR (%(cash)s != '' AND pe.paid_to = %(cash)s))
		ORDER BY pe.posting_date DESC, pe.name DESC
		""",
		{"f": f, "t": t, "user": rep.user, "cash": rep.cash_account},
		as_dict=True,
	)
	if not payments:
		return payments
	names = tuple(p.name for p in payments)
	refs = frappe.db.sql(
		"""
		SELECT parent, reference_doctype, reference_name, allocated_amount
		FROM `tabPayment Entry Reference`
		WHERE parent IN %(names)s
		ORDER BY parent, idx
		""",
		{"names": names},
		as_dict=True,
	)
	deductions = frappe.db.sql(
		"""
		SELECT parent, SUM(amount) AS amount
		FROM `tabPayment Entry Deduction`
		WHERE parent IN %(names)s
		GROUP BY parent
		""",
		{"names": names},
		as_dict=True,
	)
	by_payment = {}
	for r in refs:
		by_payment.setdefault(r.parent, []).append(
			{
				"reference_doctype": r.reference_doctype,
				"reference_name": r.reference_name,
				"allocated_amount": flt(r.allocated_amount),
			}
		)
	deducted = {d.parent: flt(d.amount) for d in deductions}
	for p in payments:
		p["references"] = by_payment.get(p.name, [])
		p["deductions"] = deducted.get(p.name, 0.0)
	return payments


@frappe.whitelist()
def item_sales(from_date=None, to_date=None):
	"""Units (stock units) and value (before tax) sold per item, NET of
	returns. No dates = all time (Best Selling's default)."""
	rep = _rep()
	params = {"sp": rep.name, "van": rep.van}
	period = ""
	if from_date and to_date:
		f, t = _period(from_date, to_date, max_days=3660)
		period = "AND si.posting_date BETWEEN %(f)s AND %(t)s"
		params.update(f=f, t=t)
	return frappe.db.sql(
		f"""
		SELECT sii.item_code, MAX(sii.item_name) AS item_name, MAX(sii.stock_uom) AS stock_uom,
		       SUM(sii.stock_qty) AS qty, SUM(sii.base_net_amount) AS amount,
		       COUNT(DISTINCT CASE WHEN si.is_return = 0 THEN si.name END) AS invoices
		FROM `tabSales Invoice Item` sii
		JOIN `tabSales Invoice` si ON si.name = sii.parent
		WHERE si.docstatus = 1 {period}
		  AND {_REP_SCOPE}
		GROUP BY sii.item_code
		ORDER BY qty DESC
		""",
		params,
		as_dict=True,
	)


@frappe.whitelist()
def targets(fiscal_year=None):
	"""The rep's targets for the fiscal year and what was achieved, measured
	the way ERPNext's own target report does: value before tax and the rep's
	share of each invoice (Sales Team allocation), per item group. Each
	target row is its own line — rows used to repeat, each counting all the
	rep's sales, with tax included."""
	from erpnext.accounts.utils import get_fiscal_year

	rep = _rep()
	try:
		current = get_fiscal_year(getdate())[0]
	except Exception:
		current = ""
	filters = {"parenttype": "Sales Person", "parent": rep.name}
	if fiscal_year:
		filters["fiscal_year"] = fiscal_year
	rows = frappe.get_all(
		"Target Detail",
		filters=filters,
		fields=["fiscal_year", "item_group", "target_qty", "target_amount"],
		order_by="idx",
	)
	years = {}
	out = []
	for row in rows:
		if not row.fiscal_year:
			continue
		if row.fiscal_year not in years:
			years[row.fiscal_year] = frappe.db.get_value(
				"Fiscal Year", row.fiscal_year, ["year_start_date", "year_end_date"]
			)
		start, end = years[row.fiscal_year] or (None, None)
		if not start:
			continue
		params = {"sp": rep.name, "s": start, "e": end}
		group = ""
		if row.item_group:
			lft, rgt = frappe.db.get_value("Item Group", row.item_group, ["lft", "rgt"])
			group = (
				"AND sii.item_group IN (SELECT name FROM `tabItem Group` "
				"WHERE lft >= %(lft)s AND rgt <= %(rgt)s)"
			)
			params.update(lft=lft, rgt=rgt)
		actual = frappe.db.sql(
			f"""
			SELECT IFNULL(SUM(sii.base_net_amount
			                  * IFNULL(NULLIF(st.allocated_percentage, 0), 100) / 100), 0) AS amount,
			       IFNULL(SUM(sii.stock_qty
			                  * IFNULL(NULLIF(st.allocated_percentage, 0), 100) / 100), 0) AS qty
			FROM `tabSales Invoice Item` sii
			JOIN `tabSales Invoice` si ON si.name = sii.parent
			JOIN `tabSales Team` st ON st.parent = si.name AND st.parenttype = 'Sales Invoice'
			                       AND st.sales_person = %(sp)s
			WHERE si.docstatus = 1 AND si.posting_date BETWEEN %(s)s AND %(e)s {group}
			""",
			params,
			as_dict=True,
		)[0]
		out.append(
			{
				"fiscal_year": row.fiscal_year,
				"year_start": start,
				"year_end": end,
				"is_current": row.fiscal_year == current,
				"item_group": row.item_group or "",
				"target_qty": flt(row.target_qty),
				"target_amount": flt(row.target_amount),
				"actual_qty": flt(actual.qty),
				"actual_amount": flt(actual.amount),
			}
		)
	return {"current_fiscal_year": current, "rows": out}


@frappe.whitelist()
def stock_count_differences(from_date, to_date):
	"""Van stock counts (Inventory Counting) in the period: what was counted
	against what the system held, per item. Reconciliation's Variance comes
	from here — on the phone it was hard-coded to 0.

	An item counted in cartons and in pieces has two rows, each with all of the
	system's stock on it: they are added up here and compared with it once."""
	rep = _rep()
	if not rep.van:
		return []
	f, t = _period(from_date, to_date)
	return frappe.db.sql(
		"""
		SELECT x.*, x.variance * x.selling_rate AS variance_value FROM (
			SELECT ic.name AS count_name, ic.count_date, IFNULL(ic.status, '') AS status,
			       IFNULL(ic.stock_reconciliation, '') AS stock_reconciliation,
			       ici.item_code, MAX(ici.item_name) AS item_name, IFNULL(ici.batch_no, '') AS batch_no,
			       MAX(ici.in_warehouse_qty) AS system_qty, SUM(ici.stock_qty) AS counted_qty,
			       CASE WHEN MAX(ici.counted) = 1
			            THEN SUM(CASE WHEN ici.counted = 1 THEN ici.stock_qty ELSE 0 END) - MAX(ici.in_warehouse_qty)
			            ELSE 0 END AS variance,
			       MAX(ici.selling_rate) AS selling_rate, MAX(IFNULL(ici.stock_uom, '')) AS stock_uom,
			       MIN(ici.idx) AS idx
			FROM `tabInventory Counting Item` ici
			JOIN `tabInventory Counting` ic ON ic.name = ici.parent
			WHERE ic.docstatus = 1 AND ic.count_date BETWEEN %(f)s AND %(t)s
			  AND (ic.warehouse = %(van)s OR ici.warehouse = %(van)s)
			GROUP BY ic.name, ic.count_date, ic.status, ic.stock_reconciliation,
			         ici.item_code, ici.warehouse, IFNULL(ici.batch_no, '')
		) x
		ORDER BY x.count_date DESC, x.count_name, x.idx
		""",
		{"f": f, "t": t, "van": rep.van},
		as_dict=True,
	)


@frappe.whitelist()
def stock_reconciliation(from_date, to_date):
	"""Opening, in, out and closing per item in the van for the period, from
	ERPNext's own running balance (qty_after_transaction): opening is the
	balance after the last movement before the period, closing the balance
	after the last movement in it. In/Out are the period's movements other
	than stock counts; whatever In/Out don't explain is the count adjustment
	(variance). The phone worked from its 60-day copy, where count
	adjustments appear as 0 — so variance was always 0 and hid in Opening."""
	rep = _rep()
	if not rep.van:
		return []
	f, t = _period(from_date, to_date)
	params = {"f": f, "t": t, "van": rep.van}

	def balances(cond):
		return {
			r.item_code: flt(r.qty_after_transaction)
			for r in frappe.db.sql(
				f"""
				SELECT item_code, qty_after_transaction FROM (
					SELECT item_code, qty_after_transaction,
					       ROW_NUMBER() OVER (PARTITION BY item_code
					           ORDER BY posting_date DESC, posting_time DESC, creation DESC) AS rn
					FROM `tabStock Ledger Entry`
					WHERE warehouse = %(van)s AND is_cancelled = 0 AND {cond}
				) x WHERE rn = 1
				""",
				params,
				as_dict=True,
			)
		}

	opening = balances("posting_date < %(f)s")
	closing = balances("posting_date <= %(t)s")
	flows = {
		r.item_code: r
		for r in frappe.db.sql(
			"""
			SELECT item_code,
			       SUM(CASE WHEN actual_qty > 0 THEN actual_qty ELSE 0 END) AS qty_in,
			       SUM(CASE WHEN actual_qty < 0 THEN -actual_qty ELSE 0 END) AS qty_out
			FROM `tabStock Ledger Entry`
			WHERE warehouse = %(van)s AND is_cancelled = 0
			  AND posting_date BETWEEN %(f)s AND %(t)s
			  AND voucher_type != 'Stock Reconciliation'
			GROUP BY item_code
			""",
			params,
			as_dict=True,
		)
	}
	codes = set(opening) | set(closing) | set(flows)
	names = {}
	if codes:
		names = {
			r.name: r.item_name
			for r in frappe.db.sql(
				"SELECT name, item_name FROM `tabItem` WHERE name IN %(codes)s",
				{"codes": tuple(codes)},
				as_dict=True,
			)
		}
	out = []
	for code in sorted(codes):
		o = opening.get(code, 0.0)
		c = closing.get(code, 0.0)
		qty_in = flt(flows[code].qty_in) if code in flows else 0.0
		qty_out = flt(flows[code].qty_out) if code in flows else 0.0
		if not (o or c or qty_in or qty_out):
			continue
		out.append(
			{
				"item_code": code,
				"item_name": names.get(code) or code,
				"opening_qty": o,
				"received_qty": qty_in,
				"issued_qty": qty_out,
				"closing_qty": c,
				"variance": c - (o + qty_in - qty_out),
			}
		)
	return out


@frappe.whitelist()
def route_compliance(from_date, to_date):
	"""Planned visits (Active Journey Plan, the same rule as
	get_todays_journey) against visits recorded and sales made, per day."""
	rep = _rep()
	f, t = _period(from_date, to_date, max_days=93)
	plan = frappe.db.sql(
		"""
		SELECT jpc.customer, jpc.customer_name, jpc.visit_day, jpc.frequency,
		       IFNULL(jpc.week, '') AS week
		FROM `tabJourney Plan Customer` jpc
		JOIN `tabJourney Plan` jp ON jp.name = jpc.parent
		WHERE jp.sales_person = %(sp)s AND jp.status = 'Active' AND jp.docstatus = 1
		""",
		{"sp": rep.name},
		as_dict=True,
	)
	# Customer Visit is created by the app; a site without it still gets the
	# plan and the sales.
	visits, visits_recorded = {}, False
	if frappe.db.exists("DocType", "Customer Visit"):
		try:
			for v in frappe.db.sql(
				"""
				SELECT visit_date, customer, MAX(IFNULL(made_sale, 0)) AS made_sale
				FROM `tabCustomer Visit`
				WHERE sales_person = %(sp)s AND visit_date BETWEEN %(f)s AND %(t)s
				GROUP BY visit_date, customer
				""",
				{"sp": rep.name, "f": f, "t": t},
				as_dict=True,
			):
				visits.setdefault(str(v.visit_date), set()).add(v.customer)
			visits_recorded = True
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Sales Pro route compliance: Customer Visit")
	sold = {}
	for s in frappe.db.sql(
		f"""
		SELECT si.posting_date, si.customer
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1 AND si.is_return = 0
		  AND si.posting_date BETWEEN %(f)s AND %(t)s
		  AND {_REP_SCOPE}
		GROUP BY si.posting_date, si.customer
		""",
		{"f": f, "t": t, "sp": rep.name, "van": rep.van},
		as_dict=True,
	):
		sold.setdefault(str(s.posting_date), set()).add(s.customer)
	days = []
	d = f
	while d <= t:
		weekday = d.strftime("%A")
		cycle = "Week 1" if d.isocalendar()[1] % 2 == 1 else "Week 2"
		planned = [
			p
			for p in plan
			if p.visit_day == weekday
			and (p.frequency == "Weekly" or (p.frequency == "Bi-Weekly" and p.week == cycle))
		]
		planned_set = {p.customer for p in planned}
		visited = visits.get(str(d), set())
		sold_to = sold.get(str(d), set())
		# A planned customer counts as covered when visited OR sold to: before
		# the app kept visits through a sale, the visits that ended in a sale
		# were never recorded.
		covered = {c for c in planned_set if c in visited or c in sold_to}
		days.append(
			{
				"date": str(d),
				"weekday": weekday,
				"planned": len(planned_set),
				"covered": len(covered),
				"visits": len(visited),
				"unplanned_visits": len(visited - planned_set),
				"customers_with_sales": len(sold_to),
				"missed": sorted(
					(p.customer_name or p.customer) for p in planned if p.customer not in covered
				),
			}
		)
		d = add_days(d, 1)
	return {"visits_recorded": visits_recorded, "days": days}


@frappe.whitelist()
def van_movements(from_date, to_date):
	"""The van's loading and returns: stock requested for it, stock sent back
	from it, and the transfers that actually moved stock in or out."""
	rep = _rep()
	f, t = _period(from_date, to_date)
	if not rep.van:
		return {"requests": [], "transfers": []}
	params = {"f": f, "t": t, "van": rep.van}
	requests = frappe.db.sql(
		"""
		SELECT mr.name, mr.transaction_date, mr.status, mr.docstatus,
		       CASE WHEN mr.custom_van_return = 'Yes' THEN 'Return' ELSE 'Request' END AS kind,
		       IFNULL(mr.custom_total_qty, 0) AS total_qty,
		       IFNULL(mr.custom_total_stock_value, 0) AS total_value,
		       IFNULL(mr.per_ordered, 0) AS per_ordered
		FROM `tabMaterial Request` mr
		WHERE mr.docstatus < 2 AND mr.transaction_date BETWEEN %(f)s AND %(t)s
		  AND ((mr.custom_van_request = 'Yes' AND mr.set_warehouse = %(van)s)
		    OR (mr.custom_van_return = 'Yes' AND mr.set_from_warehouse = %(van)s))
		ORDER BY mr.transaction_date DESC, mr.name DESC
		""",
		params,
		as_dict=True,
	)
	transfers = frappe.db.sql(
		"""
		SELECT se.name, se.posting_date, IFNULL(se.custom_sales_rep_confirmed, '') AS confirmed,
		       SUM(CASE WHEN sed.t_warehouse = %(van)s THEN sed.transfer_qty ELSE 0 END) AS qty_in,
		       SUM(CASE WHEN sed.s_warehouse = %(van)s THEN sed.transfer_qty ELSE 0 END) AS qty_out
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
		WHERE se.docstatus = 1 AND se.purpose = 'Material Transfer'
		  AND se.posting_date BETWEEN %(f)s AND %(t)s
		  AND (sed.t_warehouse = %(van)s OR sed.s_warehouse = %(van)s)
		GROUP BY se.name, se.posting_date, se.custom_sales_rep_confirmed
		ORDER BY se.posting_date DESC, se.name DESC
		""",
		params,
		as_dict=True,
	)
	return {"requests": requests, "transfers": transfers}


@frappe.whitelist()
def expenses(from_date, to_date):
	"""The rep's field expenses in the period (cancelled ones left out)."""
	rep = _rep()
	f, t = _period(from_date, to_date)
	return frappe.db.sql(
		"""
		SELECT fe.name, fe.expense_date, IFNULL(fe.status, '') AS status, fe.total_amount,
		       IFNULL(fe.paid_from_account, '') AS paid_from_account,
		       IFNULL(fe.journal_entry, '') AS journal_entry, IFNULL(fe.remarks, '') AS remarks,
		       (SELECT GROUP_CONCAT(DISTINCT i.expense_type SEPARATOR ', ')
		        FROM `tabField Expense Item` i WHERE i.parent = fe.name) AS expense_types
		FROM `tabField Expense` fe
		WHERE fe.sales_person = %(sp)s AND fe.expense_date BETWEEN %(f)s AND %(t)s
		  AND IFNULL(fe.status, '') != 'Cancelled'
		ORDER BY fe.expense_date DESC, fe.name DESC
		""",
		{"sp": rep.name, "f": f, "t": t},
		as_dict=True,
	)


@frappe.whitelist()
def end_of_day(date=None):
	"""One day's settlement for the rep: sales, returns, every payment taken
	by method, expenses, and the cash to hand over (cash taken less expenses
	paid from the rep's cash account). The phone adds what it has not sent."""
	rep = _rep()
	d = getdate(date) if date else getdate()
	invoices = sales_invoices(d, d, 1)
	payments = collections(d, d)
	day_expenses = expenses(d, d)

	sales = [i for i in invoices if not cint(i.is_return) and cint(i.docstatus) == 1]
	returns = [i for i in invoices if cint(i.is_return)]
	by_mode = {}
	cash_taken = 0.0
	for p in payments:
		mode = p.mode_of_payment or _("Not set")
		by_mode[mode] = by_mode.get(mode, 0.0) + flt(p.paid_amount)
		is_cash = (p.mode_of_payment or "").strip().lower() == "cash" or (
			not p.mode_of_payment and rep.cash_account and p.paid_to == rep.cash_account
		)
		if is_cash:
			cash_taken += flt(p.paid_amount)
	expenses_from_cash = sum(
		flt(e.total_amount)
		for e in day_expenses
		if rep.cash_account and e.paid_from_account == rep.cash_account
	)
	return {
		"date": str(d),
		"sales_count": len(sales),
		"sales_total": sum(flt(i.grand_total) for i in sales),
		"returns_total": -sum(flt(i.grand_total) for i in returns if cint(i.docstatus) == 1),
		"pending_returns_total": -sum(flt(i.grand_total) for i in returns if cint(i.docstatus) == 0),
		"collections_by_mode": [{"mode": m, "amount": a} for m, a in sorted(by_mode.items())],
		"collections_total": sum(by_mode.values()),
		"on_account_total": sum(flt(p.unallocated_amount) for p in payments),
		"cash_taken": cash_taken,
		"expenses_total": sum(flt(e.total_amount) for e in day_expenses),
		"expenses_from_cash": expenses_from_cash,
		"cash_to_hand_over": cash_taken - expenses_from_cash,
		"invoices": invoices,
		"payments": payments,
		"expenses": day_expenses,
	}
