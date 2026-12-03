# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Landed Cost Breakdown.

For each shipment, the three tables its landed cost is worked out on:

  1. Landed Cost Summary: the cost of the goods, every import charge with its
     share of that cost, and the total landed cost;
  2. Landed Cost by Unit: the import charges spread over the items by how many
     units there are of each, and the landed cost of one unit;
  3. Landed Cost by Value: the same charges spread by what the items cost.

The second and third are the two ways ERPNext distributes a Landed Cost
Voucher (by Qty, by Amount), worked out side by side whichever one the voucher
uses. That one is marked: its figures are what the stock was valued at. Pick a
draft voucher to compare the two before submitting it.

A shipment is every voucher charged to the same receipts. With the freight on
one voucher and the duty on another, neither has the goods' whole cost.

Amounts are in the company's currency, a charge entered in another one at the
voucher's rate. VAT Paid on a voucher is claimed back, so it is not a cost here.
"""

from collections import Counter, defaultdict

import frappe
from frappe import _
from frappe.utils import escape_html, flt, fmt_money, formatdate

TITLE = "Landed Cost Breakdown"

# the tables, and the choice in the Show filter that leaves only one of them
SECTIONS = {"summary": "Summary", "unit": "By Unit", "value": "By Value"}
# what the charges are spread by in each: a field of the voucher's items, and
# the voucher's own name for distributing them that way
SPREAD_BY = {"unit": ("qty", "Qty"), "value": ("amount", "Amount")}


def execute(filters=None):
	filters = frappe._dict(filters or {})
	currency = frappe.get_cached_value("Company", filters.company, "default_currency")
	shown = [section for section, choice in SECTIONS.items() if filters.show == choice] or list(SECTIONS)

	shipments = get_shipments(filters, currency)
	data = []
	for shipment in shipments:
		data.extend(get_rows(shipment, shown))
	for row in data:
		row["currency"] = currency

	return get_columns(shown), data, None, None, get_report_summary(shipments, currency)


def get_columns(shown):
	share = {"summary": _("% of Goods"), "unit": _("% of Units"), "value": _("% of Value")}
	columns = [
		{"fieldname": "particulars", "label": _("Item"), "fieldtype": "Data", "width": 380},
		{"fieldname": "qty", "label": _("Qty"), "fieldtype": "Float", "width": 90},
		{"fieldname": "rate", "label": _("Unit Price"), "fieldtype": "Currency", "options": "currency", "width": 120},
		{"fieldname": "amount", "label": _("Total"), "fieldtype": "Currency", "options": "currency", "width": 145},
		{
			"fieldname": "share",
			"label": share[shown[0]] if len(shown) == 1 else _("Share %"),
			"fieldtype": "Percent",
			"width": 105,
		},
		{"fieldname": "allocated", "label": _("Cost Allocated"), "fieldtype": "Currency", "options": "currency", "width": 140},
		{"fieldname": "landed", "label": _("Total Landed Cost"), "fieldtype": "Currency", "options": "currency", "width": 150},
		{
			"fieldname": "landed_rate",
			"label": _("Landed Cost Per Unit"),
			"fieldtype": "Currency",
			"options": "currency",
			"width": 160,
		},
		{"fieldname": "currency", "label": _("Currency"), "fieldtype": "Link", "options": "Currency", "hidden": 1},
	]
	if shown == ["summary"]:
		columns = [column for column in columns if column["fieldname"] in ("particulars", "amount", "share", "currency")]
		# no blank cells beside the titles for them to run over
		columns[0]["width"] = 480
	for column in columns:
		# sorted by a column, the rows of the tables would be mixed together
		column.update({"sortable": False, "dropdown": False})
	return columns


# ─── The vouchers ───────────────────────────────────────────────────────────
def get_shipments(filters, currency):
	"""The shipments of the vouchers asked for, the latest first."""
	vouchers = load_vouchers(find_vouchers(filters))
	if not vouchers:
		return []

	precision = frappe.get_precision("Landed Cost Item", "applicable_charges", currency=currency)
	item_names = dict(
		frappe.get_all(
			"Item",
			filters={"name": ["in", list({line.item_code for voucher in vouchers for line in voucher.lines}) or [""]]},
			fields=["name", "item_name"],
			as_list=True,
		)
	)
	shipments = [make_shipment(group, item_names, precision) for group in group_by_receipt(vouchers)]
	return sorted(shipments, key=lambda shipment: (shipment.posting_date, shipment.vouchers), reverse=True)


def find_vouchers(filters):
	"""Names of the vouchers asked for, and of any other on the same receipts.

	A voucher picked by name is shown whatever its date, and as a draft too.
	Otherwise only submitted ones count: a draft has not cost anything yet.
	"""
	if filters.landed_cost_voucher:
		conditions = [["name", "=", filters.landed_cost_voucher], ["docstatus", "<", 2]]
	else:
		conditions = [["company", "=", filters.company], ["docstatus", "=", 1]]
		if filters.purchase_receipt:
			conditions.append(["name", "in", vouchers_on([filters.purchase_receipt]) or [""]])
		else:
			if filters.from_date:
				conditions.append(["posting_date", ">=", filters.from_date])
			if filters.to_date:
				conditions.append(["posting_date", "<=", filters.to_date])

	names = set(frappe.get_all("Landed Cost Voucher", filters=conditions, pluck="name"))
	while names:
		receipts = frappe.get_all(
			"Landed Cost Purchase Receipt",
			filters={"parent": ["in", list(names)], "parenttype": "Landed Cost Voucher"},
			pluck="receipt_document",
		)
		others = set(vouchers_on(receipts)) - names
		if not others:
			break
		# theirs may be charged by yet another voucher
		names |= others
	return names


def vouchers_on(receipts):
	"""Names of the submitted vouchers charged to any of these receipts."""
	if not receipts:
		return []
	return frappe.get_all(
		"Landed Cost Purchase Receipt",
		filters={"receipt_document": ["in", list(set(receipts))], "parenttype": "Landed Cost Voucher", "docstatus": 1},
		pluck="parent",
	)


def load_vouchers(names):
	"""The vouchers, each with its receipts, its items (lines) and its charges."""
	if not names:
		return []

	def rows_of(doctype, fields):
		rows = defaultdict(list)
		for row in frappe.get_all(
			doctype,
			filters={"parent": ["in", list(names)], "parenttype": "Landed Cost Voucher"},
			fields=["parent", *fields],
			order_by="idx",
		):
			rows[row.parent].append(row)
		return rows

	receipts = rows_of("Landed Cost Purchase Receipt", ["receipt_document", "supplier"])
	lines = rows_of(
		"Landed Cost Item", ["item_code", "qty", "rate", "amount", "receipt_document", "purchase_receipt_item"]
	)
	charges = rows_of("Landed Cost Taxes and Charges", ["description", "expense_account", "base_amount"])

	vouchers = frappe.get_all(
		"Landed Cost Voucher",
		filters={"name": ["in", list(names)]},
		fields=["name", "posting_date", "docstatus", "distribute_charges_based_on"],
		order_by="posting_date asc, name asc",
	)
	for voucher in vouchers:
		voucher.receipts = receipts[voucher.name]
		voucher.lines = lines[voucher.name]
		voucher.charges = charges[voucher.name]
	return vouchers


def group_by_receipt(vouchers):
	"""The vouchers in groups, those with a receipt in common together."""
	groups = []
	for voucher in vouchers:
		receipts = {row.receipt_document for row in voucher.receipts}
		together = [voucher]
		apart = []
		for group in groups:
			if group[0] & receipts:
				receipts |= group[0]
				together = group[1] + together
			else:
				apart.append(group)
		groups = [*apart, (receipts, together)]
	return [group for _receipts, group in groups]


# ─── The arithmetic ─────────────────────────────────────────────────────────
def allocate(weights, total, precision=2):
	"""`total` spread by the weights, to the cent as ERPNext's voucher does it:
	each share rounded, and what that leaves over put on the last."""
	whole = sum(flt(weight) for weight in weights)
	if not whole:
		return [0.0] * len(weights)
	shares = [flt(flt(weight) * (flt(total) / whole), precision) for weight in weights]
	shares[-1] = flt(shares[-1] + (flt(total) - sum(shares)), precision)
	return shares


def make_shipment(vouchers, item_names=None, precision=2):
	"""What a shipment's goods cost, what each item bears of the charges both
	ways, and where the charges came from."""
	lines = {}
	for voucher in vouchers:
		total = sum(flt(charge.base_amount) for charge in voucher.charges)
		spread = {
			section: allocate([line.get(fieldname) for line in voucher.lines], total, precision)
			for section, (fieldname, _name) in SPREAD_BY.items()
		}
		times = Counter()
		for index, line in enumerate(voucher.lines):
			# The same line of a receipt on two vouchers is the same goods. A line of
			# a Stock Entry has no purchase_receipt_item: it goes by its item, and by
			# which of the item's lines there it is.
			item = (line.receipt_document, line.item_code)
			times[item] += 1
			key = (line.receipt_document, line.get("purchase_receipt_item") or (*item, times[item]))
			goods = lines.setdefault(
				key,
				frappe._dict(
					item_code=line.item_code,
					item_name=(item_names or {}).get(line.item_code),
					qty=flt(line.qty),
					rate=flt(line.rate),
					amount=flt(line.amount),
					allocated=dict.fromkeys(SPREAD_BY, 0.0),
				),
			)
			for section in SPREAD_BY:
				goods.allocated[section] += spread[section][index]

	methods = {voucher.distribute_charges_based_on for voucher in vouchers}
	return frappe._dict(
		vouchers=[voucher.name for voucher in vouchers],
		drafts=[voucher.name for voucher in vouchers if not voucher.docstatus],
		posting_date=max(voucher.posting_date for voucher in vouchers),
		receipts=unique(row.receipt_document for voucher in vouchers for row in voucher.receipts),
		suppliers=unique(row.supplier for voucher in vouchers for row in voucher.receipts),
		# the table the vouchers were distributed by, when they all were by the same one
		used=next((section for section, (_field, name) in SPREAD_BY.items() if methods == {name}), None),
		lines=list(lines.values()),
		charges=[
			frappe._dict(
				description=" ".join((charge.description or charge.expense_account or "").split()),
				amount=flt(charge.base_amount),
				voucher=voucher.name,
			)
			for voucher in vouchers
			for charge in voucher.charges
		],
		goods=sum(line.amount for line in lines.values()),
		import_costs=sum(flt(charge.base_amount) for voucher in vouchers for charge in voucher.charges),
	)


def unique(values):
	return list(dict.fromkeys(value for value in values if value))


def percent(part, whole):
	return flt(part / whole * 100, 2) if whole else None


# ─── The tables ─────────────────────────────────────────────────────────────
# A row's kind says how it is drawn, here and on paper: the shipment it belongs
# to, the band over a table (section), a band within one (group), a line, the
# sum the lines below share (note), a total.
def get_rows(shipment, shown):
	details = [", ".join(shipment.vouchers), formatdate(shipment.posting_date)]
	details += [", ".join(values) for values in (shipment.suppliers, shipment.receipts) if values]
	if shipment.drafts:
		details.append(_("Draft"))

	rows = [{"kind": "shipment", "particulars": " · ".join(details), "vouchers": shipment.vouchers}]
	for section in shown:
		rows += summary_rows(shipment) if section == "summary" else spread_rows(shipment, section)
		rows.append({})
	return rows


def summary_rows(shipment):
	rows = [
		{"kind": "section", "particulars": _("Landed Cost Summary"), "share_label": _("% of Goods")},
		{"kind": "line", "particulars": _("Cost of Goods"), "amount": shipment.goods},
		{"kind": "group", "particulars": _("Import Charges")},
	]
	for charge in shipment.charges:
		# whose charge it is, once more than one voucher has some
		source = f" ({charge.voucher})" if len(shipment.vouchers) > 1 else ""
		rows.append({
			"kind": "line",
			"particulars": charge.description + source,
			"amount": charge.amount,
			"share": percent(charge.amount, shipment.goods),
		})
	return rows + [
		{
			"kind": "total",
			"particulars": _("Total Import Costs"),
			"amount": shipment.import_costs,
			"share": percent(shipment.import_costs, shipment.goods),
		},
		{
			"kind": "total",
			"particulars": _("Total Landed Cost (Cost of Goods + Total Import Costs)"),
			"amount": shipment.goods + shipment.import_costs,
		},
	]


def spread_rows(shipment, section):
	fieldname, _name = SPREAD_BY[section]
	title, share_label = {
		"unit": (_("Landed Cost by Unit"), _("% of Units")),
		"value": (_("Landed Cost by Value"), _("% of Value")),
	}[section]
	if shipment.used == section:
		title = _("{0} (used by the voucher)").format(title)

	whole = sum(line[fieldname] for line in shipment.lines)
	rows = [
		{"kind": "section", "particulars": title, "share_label": share_label},
		{"kind": "note", "particulars": _("Total Import Costs"), "allocated": shipment.import_costs},
	]
	for line in shipment.lines:
		allocated = line.allocated[section]
		landed = line.amount + allocated
		rows.append({
			"kind": "line",
			"particulars": line.item_name or line.item_code,
			"item_code": line.item_code,
			"qty": line.qty,
			"rate": line.rate,
			"amount": line.amount,
			"share": percent(line[fieldname], whole),
			"allocated": allocated,
			"landed": landed,
			"landed_rate": landed / line.qty if line.qty else None,
		})
	allocated = sum(line.allocated[section] for line in shipment.lines)
	rows.append({
		"kind": "total",
		"particulars": _("Total"),
		"qty": sum(line.qty for line in shipment.lines),
		"amount": shipment.goods,
		"share": 100.0 if whole else None,
		"allocated": allocated,
		"landed": shipment.goods + allocated,
	})
	return rows


def get_report_summary(shipments, currency):
	if not shipments:
		return None
	goods = sum(shipment.goods for shipment in shipments)
	import_costs = sum(shipment.import_costs for shipment in shipments)
	return [
		{"label": _("Cost of Goods"), "value": goods, "datatype": "Currency", "currency": currency, "indicator": "Blue"},
		{
			"label": _("Total Import Costs"),
			"value": import_costs,
			"datatype": "Currency",
			"currency": currency,
			"indicator": "Orange",
		},
		{
			"label": _("Total Landed Cost"),
			"value": goods + import_costs,
			"datatype": "Currency",
			"currency": currency,
			"indicator": "Green",
		},
		{
			"label": _("Import Costs, % of Goods"),
			"value": percent(import_costs, goods) or 0,
			"datatype": "Percent",
			"indicator": "Grey",
		},
	]


# ─── Print PDF ──────────────────────────────────────────────────────────────
# Columns on paper: fieldname, heading, width in %. The heading of a share is
# its own table's, and the summary's figures are headed by their currency.
SUMMARY_COLUMNS = (("particulars", "Item", 66), ("share", None, 12), ("amount", None, 22))
SPREAD_COLUMNS = (
	("particulars", "Item", 23),
	("qty", "Qty", 8),
	("rate", "Unit Price", 12),
	("amount", "Total", 13),
	("share", None, 8),
	("allocated", "Cost Allocated", 12),
	("landed", "Total Landed Cost", 13),
	("landed_rate", "Landed Cost Per Unit", 11),
)


@frappe.whitelist()
def get_pdf_html(filters, data, columns=None):
	"""The rows on the screen as pages to print: a shipment to a page, its
	tables one under the other."""
	from stock_addon.stock_addon.report.report_print_utils import render_report_page

	filters = frappe._dict(frappe.parse_json(filters) or {})
	if filters.show not in SECTIONS.values():
		filters.pop("show", None)  # all of them: nothing filtered
	if filters.landed_cost_voucher or filters.purchase_receipt:
		# picked by name: the dates had no say in it
		filters.pop("from_date", None)
		filters.pop("to_date", None)
	return render_report_page(TITLE, filters, print_body(frappe.parse_json(data) or []), PRINT_CSS)


def print_body(data):
	html = ""
	shipments = 0
	table = []  # the rows of the table being read
	for row in [*data, {}]:
		kind = row.get("kind")
		if table and kind in (None, "section", "shipment"):
			html += print_table(table)
			table = []
		if kind == "shipment":
			shipments += 1
			css_class = "shipment next-page" if shipments > 1 else "shipment"
			html += f'<h2 class="{css_class}">{escape_html(row.get("particulars") or "")}</h2>'
		elif kind:
			table.append(row)
	return html


def print_table(rows):
	band, *lines = rows
	currency = escape_html(band.get("currency") or "")
	# the sum being spread, where the table spreads one
	note = next((line for line in lines if line.get("kind") == "note"), None)
	columns = SPREAD_COLUMNS if note else SUMMARY_COLUMNS

	def cells(tag, value_of):
		return "".join(
			f'<{tag} class="{"name" if fieldname == "particulars" else "figure"}">{value_of(fieldname, label)}</{tag}>'
			for fieldname, label, _width in columns
		)

	def heading(fieldname, label):
		if fieldname == "share":
			return escape_html(band.get("share_label") or "")
		return escape_html(_(label)) if label else currency

	head = f'<tr><th class="band" colspan="{len(columns)}">{escape_html(band.get("particulars") or "")}</th></tr>'
	if note:
		total = f"{currency} {print_value('allocated', note.get('allocated'))}"
		head += f'<tr><th class="note" colspan="{len(columns)}">{escape_html(note["particulars"])} &nbsp; {total}</th></tr>'
	head += f"<tr>{cells('th', heading)}</tr>"

	body = ""
	for line in lines:
		if line is not note:
			figures = cells("td", lambda fieldname, _label, line=line: print_value(fieldname, line.get(fieldname)))
			body += f'<tr class="{escape_html(line["kind"])}">{figures}</tr>'
	widths = "".join(f'<col style="width: {width}%">' for _fieldname, _label, width in columns)
	return (
		f'<table class="breakdown"><colgroup>{widths}</colgroup>'
		f"<thead>{head}</thead><tbody>{body}</tbody></table>"
	)


def print_value(fieldname, value):
	if value is None or value == "":
		return ""
	if fieldname == "particulars":
		return escape_html(value)
	if fieldname == "share":
		return f"{flt(value):,.2f}".rstrip("0").rstrip(".") + "%"
	if fieldname == "qty":
		return f"{flt(value):,.3f}".rstrip("0").rstrip(".")
	return fmt_money(flt(value))


PRINT_CSS = """
	@page { size: A4 portrait; margin: 9mm; }
	.report-header { background: #232c3d; }
	.filters-section { background: #f4f5f7; border-left-color: #232c3d; }
	.filters-title { color: #232c3d; }
	h2.shipment { font-size: 10pt; color: #232c3d; margin: 14px 0 8px; }
	h2.shipment.next-page { page-break-before: always; }
	table.breakdown { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 7.5pt; margin-bottom: 16px; }
	table.breakdown th, table.breakdown td { border: 1px solid #d9dde4; padding: 4px 5px; text-align: left; vertical-align: bottom; }
	table.breakdown th { font-weight: 600; color: #4a5568; }
	table.breakdown th.band { background: #232c3d; color: #ffffff; border-color: #232c3d; text-align: center; font-size: 9pt; padding: 6px; }
	table.breakdown th.note { text-align: center; font-weight: 400; }
	table.breakdown .figure { text-align: right; font-variant-numeric: tabular-nums; }
	table.breakdown td.figure { white-space: nowrap; }
	table.breakdown tr.group td { background: #e9ebef; font-weight: 700; }
	table.breakdown tr.total td { font-weight: 700; }
"""
