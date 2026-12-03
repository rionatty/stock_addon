# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

import unittest

import frappe

from stock_addon.stock_addon.report.landed_cost_breakdown.landed_cost_breakdown import (
	SECTIONS,
	allocate,
	get_rows,
	group_by_receipt,
	make_shipment,
	print_body,
)

# A shipment of clothes: 10,000 of goods, 4,000 of import charges
ITEMS = (("Red Tops", 300, 11.5), ("Blue Tops", 100, 9.5), ("Green Pants", 400, 10), ("Red Pants", 200, 8))
CHARGES = (
	("International Freight Charges", 500),
	("Import Duty and Taxes", 2350),
	("Local Handling Charges", 550),
	("Custom Clearance Charges", 300),
	("Local Delivery Charges", 200),
	("Finance and Insurance Charges", 100),
)


def make_voucher(name="LCV-1", items=ITEMS, charges=CHARGES, receipts=("REC-1",), method="Qty", docstatus=1):
	return frappe._dict(
		name=name,
		posting_date=frappe.utils.getdate("2026-12-01"),
		docstatus=docstatus,
		distribute_charges_based_on=method,
		receipts=[frappe._dict(receipt_document=receipt, supplier="Textile Mills") for receipt in receipts],
		lines=[
			frappe._dict(item_code=item, qty=qty, rate=rate, amount=qty * rate, receipt_document=receipts[0])
			for item, qty, rate in items
		],
		charges=[frappe._dict(description=description, base_amount=amount) for description, amount in charges],
	)


class TestLandedCostBreakdown(unittest.TestCase):
	def rows(self, *vouchers, section=None):
		"""The rows of a shipment, or the lines and the total of one of its tables."""
		rows = get_rows(make_shipment(vouchers), [section] if section else list(SECTIONS))
		return [row for row in rows if row.get("kind") in ("line", "total")] if section else rows

	def figures(self, rows, *fieldnames):
		return [
			tuple(round(row[fieldname], 4) if fieldname in row else None for fieldname in fieldnames) for row in rows
		]

	def test_summary(self):
		rows = self.rows(make_voucher(), section="summary")
		self.assertEqual(
			self.figures(rows, "amount", "share"),
			[
				(10000, None),  # cost of goods
				(500, 5),
				(2350, 23.5),
				(550, 5.5),
				(300, 3),
				(200, 2),
				(100, 1),
				(4000, 40),  # total import costs
				(14000, None),  # total landed cost
			],
		)

	def test_by_unit(self):
		rows = self.rows(make_voucher(), section="unit")
		self.assertEqual(
			self.figures(rows, "qty", "amount", "share", "allocated", "landed", "landed_rate"),
			[
				(300, 3450, 30, 1200, 4650, 15.5),
				(100, 950, 10, 400, 1350, 13.5),
				(400, 4000, 40, 1600, 5600, 14),
				(200, 1600, 20, 800, 2400, 12),
				(1000, 10000, 100, 4000, 14000, None),
			],
		)

	def test_by_value(self):
		rows = self.rows(make_voucher(), section="value")
		self.assertEqual(
			self.figures(rows, "qty", "amount", "share", "allocated", "landed", "landed_rate"),
			[
				(300, 3450, 34.5, 1380, 4830, 16.1),
				(100, 950, 9.5, 380, 1330, 13.3),
				(400, 4000, 40, 1600, 5600, 14),
				(200, 1600, 16, 640, 2240, 11.2),
				(1000, 10000, 100, 4000, 14000, None),
			],
		)

	def test_the_table_the_voucher_uses_is_marked(self):
		for method, marked in (
			("Qty", ["Landed Cost by Unit"]),
			("Amount", ["Landed Cost by Value"]),
			("Distribute Manually", []),
		):
			titles = [row["particulars"] for row in self.rows(make_voucher(method=method)) if row.get("kind") == "section"]
			self.assertEqual(
				[title for title in titles if "used by the voucher" in title],
				[f"{title} (used by the voucher)" for title in marked],
			)

	def test_rounding_left_over_goes_on_the_last_item(self):
		self.assertEqual(allocate([1, 1, 1], 100), [33.33, 33.33, 33.34])
		self.assertEqual(allocate([1, 1, 1], 100, precision=0), [33, 33, 34])

	def test_nothing_to_spread_by(self):
		self.assertEqual(allocate([0, 0], 100), [0, 0])
		rows = self.rows(make_voucher(items=[("Free Sample", 0, 0)]), section="value")
		self.assertEqual([row.get("share") for row in rows], [None, None])

	def test_two_vouchers_on_a_receipt_are_one_shipment(self):
		freight = make_voucher("LCV-1", charges=CHARGES[:1])
		the_rest = make_voucher("LCV-2", charges=CHARGES[1:])
		self.assertEqual(group_by_receipt([freight, the_rest]), [[freight, the_rest]])

		# the goods once, the charges of both
		shipment = make_shipment([freight, the_rest])
		self.assertEqual((shipment.goods, shipment.import_costs), (10000, 4000))
		together = self.rows(freight, the_rest, section="unit")
		self.assertEqual(self.figures(together, "landed"), [(4650,), (1350,), (5600,), (2400,), (14000,)])

	def test_an_item_on_two_lines_keeps_both(self):
		# two batches on a Stock Entry: no purchase_receipt_item to tell them apart
		batches = [("Red Tops", 300, 11.5), ("Red Tops", 100, 12)]
		freight = make_voucher("LCV-1", items=batches, charges=[("Freight", 400)])
		duty = make_voucher("LCV-2", items=batches, charges=[("Duty", 100)])
		self.assertEqual(
			self.figures(self.rows(freight, duty, section="unit"), "qty", "amount", "allocated"),
			[(300, 3450, 375), (100, 1200, 125), (400, 4650, 500)],
		)

	def test_vouchers_are_grouped_through_a_shared_receipt(self):
		first = make_voucher("LCV-1", receipts=("REC-1",))
		apart = make_voucher("LCV-2", receipts=("REC-9",))
		second = make_voucher("LCV-3", receipts=("REC-2",))
		both = make_voucher("LCV-4", receipts=("REC-2", "REC-1"))
		groups = group_by_receipt([first, apart, second, both])
		self.assertEqual(
			sorted(sorted(voucher.name for voucher in group) for group in groups),
			[["LCV-1", "LCV-3", "LCV-4"], ["LCV-2"]],
		)

	def test_print_escapes_names(self):
		voucher = make_voucher(items=[("<b>Tops</b>", 1, 10)], charges=[("Duty & <i>Taxes</i>", 5)])
		html = print_body(self.rows(voucher))
		self.assertEqual(html.count("<table"), 3)
		self.assertIn("&lt;b&gt;Tops&lt;/b&gt;", html)
		self.assertIn("Duty &amp; &lt;i&gt;Taxes&lt;/i&gt;", html)
		self.assertNotIn("<b>Tops</b>", html)
