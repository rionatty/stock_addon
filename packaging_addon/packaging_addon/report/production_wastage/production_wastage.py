# Copyright (c) 2026, CyveTech and contributors
# For license information, please see license.txt

"""Production Wastage: per work order (or per product), in kilos, what went
in, what came out good, what came back as recyclable waste, and what was lost.

	Material Used     - the raw materials consumed by the Manufacture entries
	Good Output       - the finished goods, co-products and additional
	                    finished goods they made
	Recyclable Waste  - the scrap and by-products they returned (edge trim,
	                    rejects, offcuts), which go back to recycling
	Unrecovered Loss  - Material Used - Good Output - Recyclable Waste
	Wastage %         - (Material Used - Good Output) / Material Used
	Recycled Content  - the share of Material Used that was recycled material
	                    (items ticked "Recycled Material")

Everything is weighed in kilos: items kept in kilos as they are, others
through their Weight per Unit. An item with neither is listed under "Not
Weighed" and left out of the sums, so a missing weight shows instead of
quietly bending the percentages.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate

KILOS = {"kg": 1.0, "kgs": 1.0, "kilogram": 1.0, "gram": 0.001, "gm": 0.001, "g": 0.001, "tonne": 1000.0, "ton": 1000.0}
GOOD = ("Co-Product", "Additional Finished Good")
WASTE = ("Scrap", "By-Product")


def execute(filters=None):
	filters = frappe._dict(filters or {})
	validate(filters)
	data = aggregate(fetch(filters), filters.get("group_by") or "Work Order")
	return get_columns(filters), data, None, get_chart(data), get_summary(data)


def validate(filters):
	if not filters.get("company"):
		frappe.throw(_("Select a company."))
	if not filters.get("from_date") or not filters.get("to_date"):
		frappe.throw(_("Select the period: From Date and To Date."))
	if getdate(filters.from_date) > getdate(filters.to_date):
		frappe.throw(_("From Date must not be after To Date."))


def fetch(filters):
	conditions = [
		"se.docstatus = 1",
		"se.purpose = 'Manufacture'",
		"se.company = %(company)s",
		"se.posting_date BETWEEN %(from_date)s AND %(to_date)s",
	]
	values = {
		"company": filters.company,
		"from_date": str(getdate(filters.from_date)),
		"to_date": str(getdate(filters.to_date)),
	}
	if filters.get("production_item"):
		conditions.append(
			"se.name IN (SELECT fg.parent FROM `tabStock Entry Detail` fg"
			" WHERE fg.is_finished_item = 1 AND fg.item_code = %(production_item)s)"
		)
		values["production_item"] = filters.production_item

	return frappe.db.sql(
		f"""
		SELECT se.name AS stock_entry, se.work_order, sed.item_code, sed.stock_uom, sed.transfer_qty,
			sed.is_finished_item, sed.secondary_item_type, sed.s_warehouse, sed.t_warehouse,
			it.item_name, it.weight_per_unit, it.weight_uom, it.custom_is_recycled_material AS is_recycled
		FROM `tabStock Entry` se
		JOIN `tabStock Entry Detail` sed ON sed.parent = se.name AND sed.parenttype = 'Stock Entry'
		LEFT JOIN `tabItem` it ON it.name = sed.item_code
		WHERE {" AND ".join(conditions)}
		ORDER BY se.posting_date, se.name, sed.idx
		""",
		values,
		as_dict=True,
	)


def kilos(row):
	"""The row's quantity in kilos, or None when the item has no weight."""
	qty = flt(row.transfer_qty)
	if (row.stock_uom or "").strip().lower() in KILOS:
		return qty * KILOS[row.stock_uom.strip().lower()]
	factor = KILOS.get((row.weight_uom or "").strip().lower())
	if flt(row.weight_per_unit) and factor:
		return qty * flt(row.weight_per_unit) * factor
	return None


def aggregate(rows, group_by):
	# the product each Manufacture entry made, to label and group by
	product = {}
	for r in rows:
		if r.is_finished_item and r.t_warehouse:
			product.setdefault(r.stock_entry, (r.item_code, r.item_name, r.stock_uom))

	groups = {}
	for r in rows:
		item, name, uom = product.get(r.stock_entry, (None, None, None))
		key = item if group_by == "Production Item" else (r.work_order or r.stock_entry)
		g = groups.setdefault(key, frappe._dict(
			work_order=r.work_order or r.stock_entry, production_item=item, item_name=name, uom=uom,
			produced_qty=0.0, input_kg=0.0, recycled_kg=0.0, output_kg=0.0, waste_kg=0.0, unweighed=set(),
		))
		if group_by == "Production Item":
			g.work_order = None

		weight = kilos(r)
		consumed = r.s_warehouse and not r.t_warehouse
		made = r.t_warehouse and not r.s_warehouse
		if made and r.is_finished_item and r.item_code == item:
			g.produced_qty += flt(r.transfer_qty)
		if weight is None:
			if consumed or made:
				g.unweighed.add(r.item_code)
			continue

		if consumed:
			g.input_kg += weight
			if r.is_recycled:
				g.recycled_kg += weight
		elif made and r.secondary_item_type in WASTE:
			g.waste_kg += weight
		elif made and (r.is_finished_item or r.secondary_item_type in GOOD):
			g.output_kg += weight

	data = []
	for g in groups.values():
		used = g.input_kg
		data.append({
			"work_order": g.work_order,
			"production_item": g.production_item,
			"item_name": g.item_name,
			"produced_qty": g.produced_qty,
			"uom": g.uom,
			"input_kg": used,
			"recycled_kg": g.recycled_kg,
			"recycled_pct": g.recycled_kg / used * 100 if used else 0.0,
			"output_kg": g.output_kg,
			"waste_kg": g.waste_kg,
			"loss_kg": used - g.output_kg - g.waste_kg,
			"wastage_pct": (used - g.output_kg) / used * 100 if used else 0.0,
			"unweighed": ", ".join(sorted(g.unweighed)),
		})
	return data


def get_columns(filters):
	by_item = filters.get("group_by") == "Production Item"
	columns = [] if by_item else [
		{"label": _("Work Order"), "fieldname": "work_order", "fieldtype": "Link", "options": "Work Order", "width": 160},
	]
	return columns + [
		{"label": _("Product"), "fieldname": "production_item", "fieldtype": "Link", "options": "Item", "width": 150},
		{"label": _("Product Name"), "fieldname": "item_name", "fieldtype": "Data", "width": 200},
		{"label": _("Produced"), "fieldname": "produced_qty", "fieldtype": "Float", "width": 100},
		{"label": _("UOM"), "fieldname": "uom", "fieldtype": "Link", "options": "UOM", "width": 70},
		{"label": _("Material Used (kg)"), "fieldname": "input_kg", "fieldtype": "Float", "width": 130},
		{"label": _("Recycled Input (kg)"), "fieldname": "recycled_kg", "fieldtype": "Float", "width": 130},
		{"label": _("Recycled Content %"), "fieldname": "recycled_pct", "fieldtype": "Percent", "width": 130},
		{"label": _("Good Output (kg)"), "fieldname": "output_kg", "fieldtype": "Float", "width": 130},
		{"label": _("Recyclable Waste (kg)"), "fieldname": "waste_kg", "fieldtype": "Float", "width": 140},
		{"label": _("Unrecovered Loss (kg)"), "fieldname": "loss_kg", "fieldtype": "Float", "width": 140},
		{"label": _("Wastage %"), "fieldname": "wastage_pct", "fieldtype": "Percent", "width": 100},
		{"label": _("Not Weighed"), "fieldname": "unweighed", "fieldtype": "Data", "width": 160},
	]


def get_summary(data):
	used = sum(d["input_kg"] for d in data)
	output = sum(d["output_kg"] for d in data)
	waste = sum(d["waste_kg"] for d in data)
	recycled = sum(d["recycled_kg"] for d in data)
	return [
		{"label": _("Material Used (kg)"), "value": used, "datatype": "Float", "indicator": "Blue"},
		{"label": _("Good Output (kg)"), "value": output, "datatype": "Float", "indicator": "Green"},
		{"label": _("Wastage %"), "value": (used - output) / used * 100 if used else 0.0, "datatype": "Percent",
			"indicator": "Red"},
		{"label": _("Recyclable Waste (kg)"), "value": waste, "datatype": "Float", "indicator": "Orange"},
		{"label": _("Recycled Content %"), "value": recycled / used * 100 if used else 0.0, "datatype": "Percent",
			"indicator": "Green"},
	]


def get_chart(data):
	if not data:
		return None
	rows = data[:15]
	return {
		"data": {
			"labels": [d["work_order"] or d["production_item"] for d in rows],
			"datasets": [
				{"name": _("Good Output (kg)"), "values": [round(d["output_kg"], 2) for d in rows]},
				{"name": _("Recyclable Waste (kg)"), "values": [round(d["waste_kg"], 2) for d in rows]},
				{"name": _("Unrecovered Loss (kg)"), "values": [round(max(d["loss_kg"], 0), 2) for d in rows]},
			],
		},
		"type": "bar",
		"barOptions": {"stacked": 1},
		"colors": ["#5cb37e", "#f5a96b", "#e57373"],
	}
