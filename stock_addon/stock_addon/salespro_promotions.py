"""The office's offers for the Sales Pro mobile app.

Sales reps may not read Pricing Rules, and a phone without signal has to know
the offers in advance. So this gives the signed-in rep the selling rules that
can apply to their own sales, cut down to what the phone needs to work them
out, with the trees (item groups, customer groups, territories, warehouses)
already opened up.

A rule the phone can't work out is not sent as an offer. It is listed under
"not_on_phone" with the reason, so nobody has to wonder why it does nothing.

It only reads. Method:
/api/method/stock_addon.stock_addon.salespro_promotions.offers
"""

import frappe
from frappe.utils import add_days, cint, flt, getdate, nowdate

from stock_addon.stock_addon.salespro_reports import _rep

# Offers starting within these days are sent along: a phone that doesn't sync
# on the first morning still has them. The phone checks the dates itself.
AHEAD_DAYS = 14

FIELDS = (
	"name", "title", "apply_on", "price_or_product_discount", "warehouse", "company", "currency",
	"mixed_conditions", "is_cumulative", "coupon_code_based", "apply_rule_on_other", "condition",
	"validate_applied_rule", "customer", "customer_group", "territory", "sales_partner", "campaign",
	"min_qty", "max_qty", "min_amt", "max_amt", "valid_from", "valid_upto", "for_price_list",
	"margin_rate_or_amount", "rate_or_discount", "rate", "discount_amount", "discount_percentage",
	"same_item", "free_item", "free_qty", "free_item_uom", "free_item_rate", "is_recursive",
	"recurse_for", "apply_recursion_over", "priority", "has_priority",
	"apply_multiple_pricing_rules", "apply_discount_on_rate",
)  # fmt: skip

LEVELS = {"Item Code": 0, "Item Group": 1, "Brand": 2}


@frappe.whitelist()
def offers():
	"""The offers for the signed-in rep's sales, and the ones left out."""
	rep = _rep()
	serving = frappe.db.get_value("Sales Person", rep.name, "custom_serving_warehouse") or ""
	company = (
		(frappe.db.get_value("Warehouse", rep.van, "company") if rep.van else None)
		or frappe.db.get_single_value("Global Defaults", "default_company")
		or ""
	)
	currency = frappe.db.get_value("Company", company, "default_currency") if company else None

	rules = _open_rules(company)
	if not rules:
		return {"offers": [], "not_on_phone": []}

	van_and_above = _above("Warehouse", rep.van)
	serving_and_above = _above("Warehouse", serving)
	own_customers = set(
		frappe.get_all(
			"Sales Team",
			filters={"parenttype": "Customer", "sales_person": rep.name},
			pluck="parent",
		)
	)

	send, left_out = [], []
	for r in rules:
		r.van = not r.warehouse or r.warehouse in van_and_above
		r.serving = not r.warehouse or r.warehouse in serving_and_above
		if not (r.van or r.serving):
			continue
		# Another rep's customer: not this phone's business.
		if r.customer and r.customer not in own_customers:
			continue
		why = _why_not(r, currency)
		if why:
			left_out.append({"name": r.name, "title": r.title or r.name, "why": why})
		else:
			send.append(r)

	items, groups = _targets(send)
	return {
		"offers": [
			_for_phone(r, items.get(r.name, {}), groups.get(r.name, {}))
			for r in send
			if items.get(r.name) or groups.get(r.name)
		],
		"not_on_phone": left_out,
	}


def _open_rules(company):
	"""Selling rules in force now or starting soon."""
	meta = frappe.get_meta("Pricing Rule")
	today = getdate(nowdate())
	soon = getdate(add_days(today, AHEAD_DAYS))
	rules = frappe.get_all(
		"Pricing Rule",
		filters={"disable": 0, "selling": 1},
		fields=[f for f in FIELDS if f == "name" or meta.has_field(f)],
		order_by="name asc",
	)
	return [
		r
		for r in rules
		if (not r.company or r.company == company)
		and (not r.valid_upto or getdate(r.valid_upto) >= today)
		and (not r.valid_from or getdate(r.valid_from) <= soon)
	]


def _why_not(r, currency):
	"""Why the phone can't work this rule out, or None when it can."""
	if r.apply_on not in LEVELS:
		return "It is for the whole invoice, not for items."
	if r.condition:
		return "It has its own condition."
	if cint(r.coupon_code_based):
		return "It needs a coupon code."
	if cint(r.is_cumulative):
		return "It adds up earlier purchases."
	if r.apply_rule_on_other:
		return "It gives its discount on other items."
	if r.sales_partner or r.campaign:
		return "It is for a sales partner or a campaign."
	if cint(r.validate_applied_rule):
		return "It only checks prices, it does not change them."
	if r.price_or_product_discount == "Product":
		if not cint(r.same_item) and not r.free_item:
			return "It does not say which item is free."
		if cint(r.mixed_conditions):
			return "It gives free goods on several items counted together."
		return None
	if flt(r.margin_rate_or_amount):
		return "It adds a margin to the price."
	if r.rate_or_discount == "Discount Percentage":
		return None if flt(r.discount_percentage) > 0 else "It has no discount."
	if r.rate_or_discount not in ("Rate", "Discount Amount"):
		return "It has no price or discount."
	if r.currency and currency and r.currency != currency:
		return "It is in another currency."
	amount = r.rate if r.rate_or_discount == "Rate" else r.discount_amount
	return None if flt(amount) > 0 else "It has no price or discount."


def _targets(rules):
	"""({rule: {item: unit}}, {rule: {item group: unit}}): what each is for."""
	items, groups = {}, {}
	names = [r.name for r in rules]
	if not names:
		return items, groups

	def rows(apply_on, field):
		return frappe.get_all(
			f"Pricing Rule {apply_on}",
			filters={"parenttype": "Pricing Rule", "parent": ["in", names]},
			fields=["parent", field, "uom"],
		)

	level = {r.name: r.apply_on for r in rules}

	for row in rows("Item Code", "item_code"):
		if level[row.parent] == "Item Code" and row.item_code:
			items.setdefault(row.parent, {})[row.item_code] = row.uom or ""
	# A rule on a template item covers its variants.
	named = {code for codes in items.values() for code in codes}
	if named:
		for v in frappe.get_all(
			"Item",
			filters={"variant_of": ["in", list(named)], "disabled": 0},
			fields=["name", "variant_of"],
		):
			for codes in items.values():
				if v.variant_of in codes:
					codes.setdefault(v.name, codes[v.variant_of])

	for row in rows("Item Group", "item_group"):
		if level[row.parent] == "Item Group" and row.item_group:
			for group in _below("Item Group", row.item_group):
				groups.setdefault(row.parent, {}).setdefault(group, row.uom or "")

	brands = {}
	for row in rows("Brand", "brand"):
		if level[row.parent] == "Brand" and row.brand:
			brands.setdefault(row.brand, []).append(row)
	if brands:
		for item in frappe.get_all(
			"Item", filters={"brand": ["in", list(brands)], "disabled": 0}, fields=["name", "brand"]
		):
			for row in brands[item.brand]:
				items.setdefault(row.parent, {})[item.name] = row.uom or ""

	return items, groups


def _for_phone(r, items, groups):
	product = r.price_or_product_discount == "Product"
	value = {
		"Rate": r.rate,
		"Discount Percentage": r.discount_percentage,
		"Discount Amount": r.discount_amount,
	}.get(r.rate_or_discount)
	return {
		"name": r.name,
		"title": r.title or "",
		"level": LEVELS[r.apply_on],
		"items": items,
		"groups": groups,
		"min_qty": flt(r.min_qty),
		"max_qty": flt(r.max_qty),
		"min_amt": flt(r.min_amt),
		"max_amt": flt(r.max_amt),
		"valid_from": str(r.valid_from) if r.valid_from else None,
		"valid_upto": str(r.valid_upto) if r.valid_upto else None,
		"customer": r.customer or "",
		"customer_groups": _below("Customer Group", r.customer_group) if r.customer_group else None,
		"territories": _below("Territory", r.territory) if r.territory else None,
		"price_list": r.for_price_list or "",
		"van": cint(r.van),
		"serving": cint(r.serving),
		"priority": r.priority or "",
		"has_priority": cint(r.has_priority),
		"stacks": cint(r.apply_multiple_pricing_rules),
		"on_discounted": cint(r.apply_discount_on_rate),
		"mixed": cint(r.mixed_conditions),
		"type": "Product" if product else "Price",
		"kind": "" if product else r.rate_or_discount,
		"value": 0 if product else flt(value),
		"same_item": cint(r.same_item) if product else 0,
		"free_item": (r.free_item or "") if product and not cint(r.same_item) else "",
		"free_qty": flt(r.free_qty) if product else 0,
		"free_uom": (r.free_item_uom or "") if product else "",
		"free_rate": flt(r.free_item_rate) if product else 0,
		"recursive": cint(r.is_recursive) if product else 0,
		"every": flt(r.recurse_for) if product else 0,
		"after": flt(r.apply_recursion_over) if product else 0,
	}


def _above(doctype, name):
	"""The node itself and everything above it in its tree."""
	place = frappe.db.get_value(doctype, name, ["lft", "rgt"]) if name else None
	if not place:
		return set()
	return set(
		frappe.get_all(
			doctype, filters={"lft": ["<=", place[0]], "rgt": [">=", place[1]]}, pluck="name"
		)
	)


def _below(doctype, name):
	"""The node itself and everything below it in its tree."""
	place = frappe.db.get_value(doctype, name, ["lft", "rgt"]) if name else None
	if not place:
		return []
	return frappe.get_all(
		doctype, filters={"lft": [">=", place[0]], "rgt": ["<=", place[1]]}, pluck="name"
	)
