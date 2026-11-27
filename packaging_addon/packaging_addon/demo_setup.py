# Copyright (c) 2026, CyveTech and contributors
# For license information, please see license.txt

"""A flexible packaging and printing company, ready to demonstrate:

	bench --site SITE execute packaging_addon.packaging_addon.demo_setup.run \\
		--kwargs "{'company': 'Packaging Demo Ltd', 'abbr': 'PDL'}"

A company that does not exist yet is made the way the setup wizard makes
one (standard chart, stores, UGX), so on a shared site the demo keeps to a
company of its own. On a site with only the wizard's company, the company
can be left out. It adds generic demonstration data across the business:

	Stock       raw materials (resins, masterbatch, inks, non-woven fabric,
	            label stock), film rolls in progress, finished goods
	            (carrier and garbage bags, DPC sheets, non-woven bags,
	            labels), plastic waste, production scrap and recycled
	            granules, a recycling yard, opening stock
	Production  workstations with hourly costs (extruder, flexo and
	            rotogravure printers, digital printer, bag machines, DPC
	            line, recycling line), operations, and BOMs from recycling
	            through extrusion and printing to bags, sheets and labels -
	            each returning its trim as recyclable scrap, and film and
	            DPC sheets taking recycled granules back in
	Buying,     resin, ink and fabric suppliers, plastic waste collectors,
	Selling     customers, buying and selling prices
	HR, Payroll a holiday list, a day shift, eight factory employees, a
	            monthly salary structure (Basic, NSSF, PAYE by slab),
	            weekly overtime at 56 hours, and two weeks of attendance
	            that show it

Run it once; running it again adds only what is missing. Each record is
made on its own, so one that ERPNext refuses is reported and the rest still
go in. The figures - prices, rates, tax bands, hours - are for
demonstration and not anyone's real data.
"""

import calendar
import datetime

import frappe
from frappe import _
from frappe.utils import add_days, getdate

PERIOD_START = datetime.date(2026, 11, 1)
WEEKS = (datetime.date(2026, 11, 9), datetime.date(2026, 11, 16))  # Mondays of the two demo weeks
SHIFT = "Factory Day Shift"
HOLIDAY_LIST = "Factory Holidays 2026"
STRUCTURE = "Factory Staff - Monthly"
TAX_SLAB = "PAYE Uganda 2026 (demo)"
OVERTIME_TYPE = "Weekly Overtime"


class Ref:
	"""A link to a record whose name is only known on the site (an employee's
	ID, a ledger's number). Resolved just before the record using it is made.
	Optional references that do not resolve drop the row they sit in."""

	def __init__(self, doctype, filters, optional=False):
		self.doctype, self.filters, self.optional = doctype, filters, optional

	def __repr__(self):
		return f"Ref({self.doctype}, {self.filters})"


class Record:
	def __init__(self, doc, key, submit=False):
		self.doc, self.key, self.submit = doc, key, submit

	@property
	def doctype(self):
		return self.doc["doctype"]


# ─── what the company makes, buys and keeps ──────────────────────────────────
# (code, name, group, stock UOM, valuation rate, weight per unit in kg, store, kind)
# kind: "buy" (bought), "make" (made in production), "sell" (made and sold)
ITEMS = [
	("LDPE-VIRGIN", "LDPE Granules (Virgin)", "Resins", "Kg", 7800, None, "Stores", "buy"),
	("HDPE-VIRGIN", "HDPE Granules (Virgin)", "Resins", "Kg", 7500, None, "Stores", "buy"),
	("LLDPE-VIRGIN", "LLDPE Granules", "Resins", "Kg", 8200, None, "Stores", "buy"),
	("MB-BLACK", "Black Masterbatch", "Masterbatch & Additives", "Kg", 9500, None, "Stores", "buy"),
	("MB-WHITE", "White Masterbatch", "Masterbatch & Additives", "Kg", 11000, None, "Stores", "buy"),
	("INK-FLEXO", "Flexo Printing Ink", "Inks & Solvents", "Kg", 28000, None, "Stores", "buy"),
	("INK-ROTO", "Rotogravure Printing Ink", "Inks & Solvents", "Kg", 32000, None, "Stores", "buy"),
	("SOLVENT", "Ink Solvent (Ethanol/IPA)", "Inks & Solvents", "Litre", 9000, None, "Stores", "buy"),
	("NW-FABRIC", "Non-Woven PP Fabric 80gsm", "Fabrics & Label Stock", "Kg", 9000, None, "Stores", "buy"),
	("LABEL-STOCK", "Self-Adhesive Label Stock 330mm", "Fabrics & Label Stock", "Meter", 1200, 0.03, "Stores", "buy"),
	("PLASTIC-WASTE", "Plastic Waste (Bought In)", "Plastic Waste", "Kg", 600, None, "Recycling Yard", "buy"),
	("PROD-SCRAP", "Production Scrap (Trim & Rejects)", "Plastic Waste", "Kg", 1500, None, "Recycling Yard", "make"),
	("RECYCLED-LDPE", "Recycled LDPE Granules", "Recycled Granules", "Kg", 3000, None, "Stores", "make"),
	("FILM-LDPE-40", "LDPE Film Roll 40 micron (Unprinted)", "Film Rolls", "Kg", 9000, None, "Work In Progress", "make"),
	("FILM-HDPE-BLK", "HDPE Black Film Roll 25 micron", "Film Rolls", "Kg", 8800, None, "Work In Progress", "make"),
	("FILM-LDPE-PRT", "Printed LDPE Film Roll", "Film Rolls", "Kg", 10500, None, "Work In Progress", "make"),
	("BAG-CARRIER-4060", "Printed Carrier Bag 40x60cm", "Polythene Bags", "Nos", 120, 0.0177, "Finished Goods", "sell"),
	("BAG-GARBAGE-6090", "Black Garbage Bag 60x90cm", "Polythene Bags", "Nos", 200, 0.0257, "Finished Goods", "sell"),
	("DPC-1M-30M", "DPC Sheet 1m x 30m (1000 gauge)", "DPC Sheets", "Roll", 75000, 6.9, "Finished Goods", "sell"),
	("NW-BAG-4045", "Non-Woven Shopping Bag 40x45cm", "Non-Woven Bags", "Nos", 1300, 0.036, "Finished Goods", "sell"),
	("LABEL-ROLL-1000", "Printed Labels (Roll of 1,000)", "Printed Labels", "Roll", 35000, 1.5, "Finished Goods", "sell"),
]
RECYCLED = {"RECYCLED-LDPE"}
BUNDLED = {"BAG-CARRIER-4060": 1000, "BAG-GARBAGE-6090": 1000}  # also sold by the bundle
SELLING = {"BAG-CARRIER-4060": 150, "BAG-GARBAGE-6090": 250, "DPC-1M-30M": 95000, "NW-BAG-4045": 1800,
	"LABEL-ROLL-1000": 45000}

ITEM_GROUPS = [
	# (group, parent, is_group); "Raw Material" is ERPNext's own, made a group
	("Raw Material", "All Item Groups", 1),
	("Resins", "Raw Material", 0),
	("Masterbatch & Additives", "Raw Material", 0),
	("Inks & Solvents", "Raw Material", 0),
	("Fabrics & Label Stock", "Raw Material", 0),
	("Work In Progress", "All Item Groups", 1),
	("Film Rolls", "Work In Progress", 0),
	("Finished Goods", "All Item Groups", 1),
	("Polythene Bags", "Finished Goods", 0),
	("DPC Sheets", "Finished Goods", 0),
	("Non-Woven Bags", "Finished Goods", 0),
	("Printed Labels", "Finished Goods", 0),
	("Recycling", "All Item Groups", 1),
	("Plastic Waste", "Recycling", 0),
	("Recycled Granules", "Recycling", 0),
]

# (stock in kg/units, valuation rate) at the start of the demo period
OPENING_STOCK = {
	"LDPE-VIRGIN": 5000, "HDPE-VIRGIN": 3000, "LLDPE-VIRGIN": 2000, "MB-BLACK": 500, "MB-WHITE": 500,
	"INK-FLEXO": 200, "INK-ROTO": 150, "SOLVENT": 400, "NW-FABRIC": 1000, "LABEL-STOCK": 5000,
	"PLASTIC-WASTE": 2000, "RECYCLED-LDPE": 600,
}

# (workstation, electricity, consumables, rent, wages) per hour
WORKSTATIONS = [
	("Blown Film Extruder", 45000, 8000, 5000, 12000),
	("Flexo Printer 6-Colour", 25000, 10000, 4000, 10000),
	("Rotogravure Printer 8-Colour", 40000, 15000, 6000, 12000),
	("Digital Label Printer", 8000, 12000, 2000, 8000),
	("Bag Making Machine", 12000, 3000, 3000, 10000),
	("Non-Woven Bag Machine", 15000, 3000, 3000, 10000),
	("DPC Sheet Line", 40000, 6000, 5000, 12000),
	("Recycling Line", 30000, 8000, 4000, 14000),
]
COST_COMPONENTS = ("Electricity", "Consumables", "Rent", "Wages")
OPERATIONS = [
	("Washing & Shredding", "Recycling Line", "Wash, sort and shred plastic waste."),
	("Pelletising", "Recycling Line", "Melt, filter and pelletise into recycled granules."),
	("Extrusion", "Blown Film Extruder", "Blow film from granules and masterbatch; edge trim to recycling."),
	("Flexo Printing", "Flexo Printer 6-Colour", "Print film rolls; set-up waste to recycling."),
	("Rotogravure Printing", "Rotogravure Printer 8-Colour", "High-volume printing of film rolls."),
	("Digital Printing", "Digital Label Printer", "Print short-run labels."),
	("Bag Making", "Bag Making Machine", "Cut, seal and punch bags; trim to recycling."),
	("Non-Woven Bag Making", "Non-Woven Bag Machine", "Cut, seal and attach handles."),
	("DPC Sheet Extrusion", "DPC Sheet Line", "Extrude damp-proof course sheet."),
]

# BOMs, in the order they must be made (a BOM's sub-assemblies first)
# (item, quantity made, default?, [(item, qty)], [(operation, minutes)], scrap kg)
BOMS = [
	("RECYCLED-LDPE", 100, 1, [("PLASTIC-WASTE", 118)], [("Washing & Shredding", 90), ("Pelletising", 120)], 0),
	("RECYCLED-LDPE", 100, 0, [("PROD-SCRAP", 104)], [("Pelletising", 90)], 0),
	("FILM-LDPE-40", 100, 1, [("LDPE-VIRGIN", 78), ("RECYCLED-LDPE", 20), ("MB-WHITE", 4)], [("Extrusion", 75)], 2),
	("FILM-HDPE-BLK", 100, 1, [("HDPE-VIRGIN", 90), ("RECYCLED-LDPE", 8), ("MB-BLACK", 4)], [("Extrusion", 80)], 2),
	("FILM-LDPE-PRT", 100, 1, [("FILM-LDPE-40", 101), ("INK-FLEXO", 1.2), ("SOLVENT", 2)], [("Flexo Printing", 60)], 1),
	("BAG-CARRIER-4060", 1000, 1, [("FILM-LDPE-PRT", 18.6)], [("Bag Making", 30)], 0.8),
	("BAG-GARBAGE-6090", 1000, 1, [("FILM-HDPE-BLK", 26.6)], [("Bag Making", 40)], 0.8),
	("DPC-1M-30M", 10, 1, [("LDPE-VIRGIN", 25), ("RECYCLED-LDPE", 42), ("MB-BLACK", 3)], [("DPC Sheet Extrusion", 60)], 0.8),
	("NW-BAG-4045", 1000, 1, [("NW-FABRIC", 39)], [("Non-Woven Bag Making", 120)], 2.6),
	("LABEL-ROLL-1000", 10, 1, [("LABEL-STOCK", 520)], [("Digital Printing", 90)], 0),
]

SUPPLIERS = [
	("Polymer Imports (EA) Ltd", "Raw Material", "Company"),
	("ColourTech Inks Ltd", "Raw Material", "Company"),
	("NonWoven Fabrics Ltd", "Raw Material", "Company"),
	("Kawempe Waste Collectors Group", "Waste Collectors", "Partnership"),
	("Nateete Recyclers Association", "Waste Collectors", "Partnership"),
]
CUSTOMERS = ["Lakeview Supermarkets Ltd", "Pearl Beverages Ltd", "Green Valley Agro Ltd",
	"Kampala Hardware Distributors", "Sunrise Bakery Ltd"]

# ─── people ──────────────────────────────────────────────────────────────────
DESIGNATIONS = ["Machine Operator", "Production Supervisor", "Quality Controller", "Storekeeper",
	"Sales Executive", "Accountant"]
# (first, last, gender, born, joined, department, designation, basic salary,
#  hours Monday-Saturday in week one, in week two; None = absent that day)
EMPLOYEES = [
	("James", "Okello", "Male", "1990-03-14", "2021-02-01", "Production", "Machine Operator", 900000,
		[10, 10, 10, 10, 10, 10], [10, 10, 10, 10, 10, 8]),
	("Grace", "Namuli", "Female", "1994-07-22", "2022-05-16", "Production", "Machine Operator", 900000,
		[10, 8, 10, 8, 10, 8], [9.5, 9.5, 9.5, 9.5, 9.5, 9.5]),
	("Peter", "Mugisha", "Male", "1985-11-02", "2018-09-03", "Production", "Production Supervisor", 1800000,
		[11, 11, 11, 11, 11, 6], [9, 9, 9, 9, 9, None]),
	("Sarah", "Akello", "Female", "1992-01-30", "2020-01-13", "Quality Management", "Quality Controller", 1200000,
		[9, 9, 9, 9, 9, 9], [9, 9, 9, 9, 9, 9]),
	("David", "Ssempala", "Male", "1988-06-18", "2019-04-01", "Purchase", "Storekeeper", 800000,
		[10, 10, 10, 10, 4, 10], [10, 10, 10, 10, 10, 10]),
	("Ruth", "Nakato", "Female", "1991-09-09", "2021-08-02", "Accounts", "Accountant", 2000000,
		[8.5, 8.5, 8.5, 8.5, 8.5, 8.5], [8.5, 8.5, 8.5, 8.5, 8.5, 8.5]),
	("Brian", "Kato", "Male", "1996-12-05", "2023-03-06", "Sales", "Sales Executive", 1100000,
		[9, 9, 9, 9, 9, 9], [9, 9, 9, 9, 9, 9]),
	("Esther", "Atim", "Female", "1995-04-27", "2022-10-10", "Production", "Machine Operator", 950000,
		[12, 12, 12, 12, 12, None], [10, 10, 10, 10, 10, 10]),
]

# Uganda public holidays 2026 (Eid dates as expected; confirm when gazetted)
PUBLIC_HOLIDAYS = [
	("2026-01-01", "New Year's Day"), ("2026-01-26", "Liberation Day"),
	("2026-02-16", "Archbishop Janani Luwum Day"), ("2026-03-08", "International Women's Day"),
	("2026-03-20", "Eid al-Fitr"), ("2026-04-03", "Good Friday"), ("2026-04-06", "Easter Monday"),
	("2026-05-01", "Labour Day"), ("2026-05-27", "Eid al-Adha"), ("2026-06-03", "Martyrs' Day"),
	("2026-06-09", "National Heroes' Day"), ("2026-10-09", "Independence Day"),
	("2026-12-25", "Christmas Day"), ("2026-12-26", "Boxing Day"),
]
# PAYE (resident individuals), the monthly bands times twelve: demo figures, confirm current rates.
# Each band starts one shilling above the last: HRMS taxes a band as (to - from + 1).
TAX_BANDS = [(0, 2820000, 0), (2820001, 4020000, 10), (4020001, 4920000, 20), (4920001, 120000000, 30),
	(120000001, None, 40)]
COMPONENTS = [  # salary component, abbreviation, type, the ledger it books to, settings
	("Basic Salary", "BS", "Earning", "Salary", {"depends_on_payment_days": 1, "is_tax_applicable": 1}),
	("Overtime", "OT", "Earning", "Salary", {"depends_on_payment_days": 0, "is_tax_applicable": 1}),
	("NSSF Employee", "NSSF", "Deduction", "NSSF Payable", {"depends_on_payment_days": 0}),
	("PAYE", "PAYE", "Deduction", "PAYE Payable", {"depends_on_payment_days": 0, "is_income_tax_component": 1,
		"variable_based_on_taxable_salary": 1}),
]


def records(company, abbr, currency):
	"""Everything the demo adds, in the order it must be made."""

	def wh(name):
		return f"{name} - {abbr}"

	def dept(name):
		return f"{name} - {abbr}"

	account = lambda account_name: Ref("Account", {"account_name": account_name, "company": company, "is_group": 0},
		optional=True)
	employee = lambda first, last: Ref("Employee", {"first_name": first, "last_name": last, "company": company})
	out = []

	for uom in ("Roll", "Bundle"):
		out.append(Record({"doctype": "UOM", "uom_name": uom, "must_be_whole_number": 1}, {"uom_name": uom}))

	for name, parent, is_group in ITEM_GROUPS:
		out.append(Record({"doctype": "Item Group", "item_group_name": name, "parent_item_group": parent,
			"is_group": is_group}, {"item_group_name": name}))

	out.append(Record({"doctype": "Warehouse", "warehouse_name": "Recycling Yard", "company": company,
		"parent_warehouse": wh("All Warehouses")}, {"warehouse_name": "Recycling Yard", "company": company}))

	for component in COST_COMPONENTS:
		out.append(Record({"doctype": "Workstation Operating Component", "component_name": component},
			{"component_name": component}))
	for name, *costs in WORKSTATIONS:
		out.append(Record({"doctype": "Workstation", "workstation_name": name, "production_capacity": 1,
			"workstation_costs": [{"operating_component": c, "operating_cost": cost}
				for c, cost in zip(COST_COMPONENTS, costs)]}, {"workstation_name": name}))
	for name, workstation, description in OPERATIONS:
		out.append(Record({"doctype": "Operation", "name": name, "workstation": workstation,
			"description": description}, {"name": name}))

	for code, name, group, uom, rate, weight, store, kind in ITEMS:
		doc = {"doctype": "Item", "item_code": code, "item_name": name, "description": name, "item_group": group,
			"stock_uom": uom, "is_stock_item": 1, "include_item_in_manufacturing": 1, "valuation_rate": rate,
			"is_purchase_item": int(kind == "buy"), "is_sales_item": int(kind == "sell"),
			"item_defaults": [{"company": company, "default_warehouse": wh(store)}]}
		if weight:
			doc.update(weight_per_unit=weight, weight_uom="Kg")
		if code in RECYCLED:
			doc["custom_is_recycled_material"] = 1
		if code in BUNDLED:
			doc["uoms"] = [{"uom": uom, "conversion_factor": 1}, {"uom": "Bundle", "conversion_factor": BUNDLED[code]}]
		out.append(Record(doc, {"item_code": code}))

	for code, name, group, uom, rate, weight, store, kind in ITEMS:
		if kind == "buy":
			out.append(Record({"doctype": "Item Price", "item_code": code, "price_list": "Standard Buying",
				"uom": uom, "price_list_rate": rate}, {"item_code": code, "price_list": "Standard Buying"}))
	for code, price in SELLING.items():
		uom = next(i[3] for i in ITEMS if i[0] == code)
		out.append(Record({"doctype": "Item Price", "item_code": code, "price_list": "Standard Selling",
			"uom": uom, "price_list_rate": price}, {"item_code": code, "price_list": "Standard Selling"}))

	info = {i[0]: i for i in ITEMS}
	out.append(Record({
		"doctype": "Stock Reconciliation", "company": company, "purpose": "Opening Stock",
		"posting_date": str(PERIOD_START), "posting_time": "08:00:00", "set_posting_time": 1,
		"expense_account": Ref("Account", {"account_type": "Temporary", "company": company, "is_group": 0}),
		"items": [{"item_code": code, "warehouse": wh(info[code][6]), "qty": qty, "valuation_rate": info[code][4]}
			for code, qty in OPENING_STOCK.items()],
	}, {"purpose": "Opening Stock", "company": company, "posting_date": str(PERIOD_START), "docstatus": 1},
		submit=True))

	for item, quantity, default, inputs, operations, scrap in BOMS:
		doc = {"doctype": "BOM", "item": item, "company": company, "currency": currency, "quantity": quantity,
			"is_active": 1, "is_default": default, "with_operations": 1, "rm_cost_as_per": "Valuation Rate",
			"items": [{"item_code": code, "qty": qty, "uom": info[code][3]} for code, qty in inputs],
			"operations": [{"operation": op, "workstation": next(o[1] for o in OPERATIONS if o[0] == op),
				"time_in_mins": minutes} for op, minutes in operations]}
		if scrap:
			doc["secondary_items"] = [{"secondary_item_type": "Scrap", "item_code": "PROD-SCRAP", "qty": scrap,
				"uom": "Kg", "conversion_factor": 1, "valuation_type": "Valuation Rate"}]
		key = {"item": item, "docstatus": 1}
		key.update({"is_default": 1} if default else {"is_default": 0})
		out.append(Record(doc, key, submit=True))

	out.append(Record({"doctype": "Supplier Group", "supplier_group_name": "Waste Collectors",
		"parent_supplier_group": "All Supplier Groups"}, {"supplier_group_name": "Waste Collectors"}))
	for name, group, kind in SUPPLIERS:
		out.append(Record({"doctype": "Supplier", "supplier_name": name, "supplier_group": group, "supplier_type": kind},
			{"supplier_name": name}))
	for name in CUSTOMERS:
		out.append(Record({"doctype": "Customer", "customer_name": name, "customer_type": "Company",
			"customer_group": "Commercial"}, {"customer_name": name}))

	# ── HR and payroll
	for name in DESIGNATIONS:
		out.append(Record({"doctype": "Designation", "designation_name": name}, {"designation_name": name}))

	holidays, seen = [], {}
	for date, description in PUBLIC_HOLIDAYS:
		seen[date] = description
	day = datetime.date(2026, 1, 1)
	while day.year == 2026:
		if day.weekday() == 6:
			description = "Sunday" + (f" - {seen.pop(str(day))}" if str(day) in seen else "")
			holidays.append({"holiday_date": str(day), "description": description, "weekly_off": 1})
		day += datetime.timedelta(days=1)
	holidays += [{"holiday_date": d, "description": text, "weekly_off": 0} for d, text in seen.items()]
	holidays.sort(key=lambda h: h["holiday_date"])
	out.append(Record({"doctype": "Holiday List", "holiday_list_name": HOLIDAY_LIST, "from_date": "2026-01-01",
		"to_date": "2026-12-31", "weekly_off": "Sunday", "holidays": holidays}, {"holiday_list_name": HOLIDAY_LIST}))

	for name, abbreviation, kind, ledger_name, extra in COMPONENTS:
		doc = {"doctype": "Salary Component", "salary_component": name, "salary_component_abbr": abbreviation,
			"type": kind, "accounts": [{"company": company, "account": account(ledger_name)}]}
		doc.update(extra)
		out.append(Record(doc, {"salary_component": name}))

	out.append(Record({"doctype": "Overtime Type", "name": OVERTIME_TYPE, "overtime_salary_component": "Overtime",
		"overtime_calculation_method": "Salary Component Based",
		"applicable_salary_component": [{"salary_component": "Basic Salary"}],
		"standard_multiplier": 1.5, "applicable_for_weekend": 0, "applicable_for_public_holiday": 0},
		{"name": OVERTIME_TYPE}))
	out.append(Record({"doctype": "Shift Type", "name": SHIFT, "start_time": "07:30:00", "end_time": "17:00:00",
		"holiday_list": HOLIDAY_LIST}, {"name": SHIFT}))

	out.append(Record({"doctype": "Income Tax Slab", "name": TAX_SLAB, "effective_from": "2026-07-01",
		"company": company, "currency": currency,
		"slabs": [{"from_amount": low, "to_amount": high or 0, "percent_deduction": rate} for low, high, rate in TAX_BANDS]},
		{"name": TAX_SLAB, "docstatus": 1}, submit=True))
	out.append(Record({"doctype": "Salary Structure", "name": STRUCTURE, "company": company, "currency": currency,
		"is_active": "Yes", "payroll_frequency": "Monthly",
		"earnings": [{"salary_component": "Basic Salary", "abbr": "BS", "amount_based_on_formula": 1,
			"formula": "base", "depends_on_payment_days": 1}],
		"deductions": [
			{"salary_component": "NSSF Employee", "abbr": "NSSF", "amount_based_on_formula": 1, "formula": "BS * 0.05"},
			{"salary_component": "PAYE", "abbr": "PAYE"},
		]}, {"name": STRUCTURE, "docstatus": 1}, submit=True))

	for n, (first, last, gender, born, joined, department, designation, salary, week1, week2) in enumerate(EMPLOYEES, 1):
		# sites that name employees by Employee Number (HR Settings) make it mandatory
		out.append(Record({"doctype": "Employee", "first_name": first, "last_name": last, "gender": gender,
			"employee_number": f"{abbr}-{n:03d}", "date_of_birth": born, "date_of_joining": joined, "company": company, "status": "Active",
			"department": dept(department), "designation": designation, "holiday_list": HOLIDAY_LIST,
			"default_shift": SHIFT}, {"first_name": first, "last_name": last, "company": company}))
	for first, last, gender, born, joined, department, designation, salary, week1, week2 in EMPLOYEES:
		out.append(Record({"doctype": "Salary Structure Assignment", "employee": employee(first, last),
			"salary_structure": STRUCTURE, "from_date": str(PERIOD_START), "company": company, "currency": currency,
			"base": salary, "income_tax_slab": TAX_SLAB},
			{"employee": employee(first, last), "salary_structure": STRUCTURE, "docstatus": 1}, submit=True))
	for first, last, gender, born, joined, department, designation, salary, week1, week2 in EMPLOYEES:
		for monday, hours in zip(WEEKS, (week1, week2)):
			for offset, worked in enumerate(hours):
				date = str(monday + datetime.timedelta(days=offset))
				doc = {"doctype": "Attendance", "employee": employee(first, last), "attendance_date": date,
					"company": company, "shift": SHIFT,
					"status": "Absent" if worked is None else "Present", "working_hours": worked or 0}
				out.append(Record(doc, {"employee": employee(first, last), "attendance_date": date, "docstatus": 1},
					submit=True))
	return out


# ─── making it ───────────────────────────────────────────────────────────────
def run(company=None, abbr=None):
	company = company or default_company()
	if not frappe.db.exists("Company", company):
		make_company(company, abbr)
	abbr, currency = frappe.get_cached_value("Company", company, ["abbr", "default_currency"])

	prepare(company, abbr)
	made, kept, failed = [], [], []
	for record in records(company, abbr, currency):
		if record.doctype == "Attendance" and not weekly_overtime_ready():
			# on before the first attendance, so each week is worked out as it is marked
			set_weekly_overtime()
		outcome = ensure(record)
		(made if outcome is True else kept if outcome is None else failed).append((record, outcome))
	link_component_accounts(company)
	frappe.db.set_value("Company", company, "default_holiday_list", HOLIDAY_LIST)
	frappe.db.commit()

	print(f"Packaging demo for {company}: {len(made)} made, {len(kept)} already there, {len(failed)} refused.")
	for record, error in failed:
		print(f"  REFUSED {record.doctype} {describe(record)}: {error}")
	return {"made": len(made), "kept": len(kept), "refused": len(failed)}


def default_company():
	"""The site's only company. With several, the demo is not put into one of them unasked."""
	companies = frappe.get_all("Company", pluck="name")
	if len(companies) == 1:
		return companies[0]
	frappe.throw(_("Name the demo's company: --kwargs \"{{'company': 'Packaging Demo Ltd', 'abbr': 'PDL'}}\". "
		"A new name makes a new company. This site has: {0}").format(", ".join(companies) or _("none")))


def make_company(company, abbr=None):
	"""A company of its own for the demo, made as the setup wizard makes one; ERPNext
	adds the standard chart, the stores and a cost centre as it is inserted."""
	frappe.get_doc({
		"doctype": "Company", "company_name": company, "abbr": abbr, "default_currency": "UGX",
		"country": "Uganda", "enable_perpetual_inventory": 1,
		"create_chart_of_accounts_based_on": "Standard Template", "chart_of_accounts": "Standard",
	}).insert(ignore_permissions=True)
	print(f"Made company {company}.")


def prepare(company, abbr):
	"""What the records lean on: ERPNext's "Raw Material" item group made a group, and
	the ledgers the demo books to, made where the company's chart has none."""
	if frappe.db.exists("Item Group", "Raw Material") and not frappe.db.get_value("Item Group", "Raw Material", "is_group"):
		if not frappe.db.exists("Item", {"item_group": "Raw Material"}):
			frappe.db.set_value("Item Group", "Raw Material", "is_group", 1)

	ledger(company, "Temporary Opening", "Asset", ("Temporary Accounts",), account_type="Temporary")  # opening stock
	ledger(company, "Salary", "Expense", ("Indirect Expenses",))
	for name in ("NSSF Payable", "PAYE Payable"):
		ledger(company, name, "Liability", ("Duties and Taxes", "Current Liabilities"))
	# HRMS submits a Payroll Entry only against a payroll payable ledger of type Payable
	payable = frappe.db.get_value("Company", company, "default_payroll_payable_account") or ledger(
		company, "Payroll Payable", "Liability", ("Current Liabilities", "Duties and Taxes"))
	if payable:
		frappe.db.set_value("Account", payable, "account_type", "Payable")
		frappe.db.set_value("Company", company, "default_payroll_payable_account", payable)


def ledger(company, account_name, root_type, groups=(), account_type=None):
	"""The company's ledger of that name (with an account type: any ledger of that type).
	When it has none, it is made under the first of `groups` the chart has, else under
	the chart's root of that type."""
	wanted = {"account_type": account_type} if account_type else {"account_name": account_name}
	found = frappe.db.get_value("Account", {"company": company, "is_group": 0, **wanted})
	if found:
		return found
	found = frappe.db.get_value("Account", {"account_name": account_name, "company": company, "is_group": 0})
	if found:  # there, without the type the demo needs
		frappe.db.set_value("Account", found, "account_type", account_type)
		return found
	parent = next(filter(None, (frappe.db.get_value("Account", {"account_name": group, "company": company,
		"is_group": 1}) for group in groups)), None) or next(iter(frappe.get_all("Account", filters={
		"company": company, "root_type": root_type, "is_group": 1}, order_by="lft asc", limit=1, pluck="name")), None)
	if not parent:
		return None
	return frappe.get_doc({"doctype": "Account", "account_name": account_name, "parent_account": parent,
		"company": company, "is_group": 0, "account_type": account_type or ""}).insert(ignore_permissions=True).name


def link_component_accounts(company):
	"""Salary components already on the site (made for another company, say) get this
	company's ledgers too, or its payroll could not be booked."""
	for name, _abbreviation, _kind, ledger_name, _extra in COMPONENTS:
		account = frappe.db.get_value("Account", {"account_name": ledger_name, "company": company, "is_group": 0})
		if not account or not frappe.db.exists("Salary Component", name):
			continue
		component = frappe.get_doc("Salary Component", name)
		if any(row.get("company") == company for row in component.get("accounts") or []):
			continue
		frappe.db.savepoint("packaging_demo")
		try:
			component.append("accounts", {"company": company, "account": account})
			component.save(ignore_permissions=True)
		except Exception as e:
			frappe.db.rollback(save_point="packaging_demo")
			print(f"  Salary Component {name}: could not add {account}: {e}")


def weekly_overtime_ready():
	return frappe.db.get_single_value("Payroll Settings", "custom_weekly_overtime_type") == OVERTIME_TYPE


def set_weekly_overtime():
	"""Weekly overtime at 56 hours, on before any attendance is marked."""
	for field, value in {"create_overtime_slip": 1, "custom_weekly_overtime": 1, "custom_weekly_overtime_hours": 56,
			"custom_week_ends_on": "Sunday", "custom_working_days_per_week": 6,
			"custom_weekly_overtime_type": OVERTIME_TYPE}.items():
		frappe.db.set_single_value("Payroll Settings", field, value)


def ensure(record):
	"""Make the record if it is not there. True when made, None when already there,
	the reason when ERPNext refused it."""
	frappe.db.savepoint("packaging_demo")
	try:
		key = resolve(record.key)
		if frappe.db.exists(record.doctype, key):
			return None
		doc = frappe.get_doc(resolve(record.doc))
		doc.insert(ignore_permissions=True)
		if record.submit:
			doc.submit()
		return True
	except Exception as e:
		frappe.db.rollback(save_point="packaging_demo")
		frappe.clear_last_message()
		return str(e) or e.__class__.__name__


def resolve(value):
	"""Replace references by the names they stand for; drop rows whose optional
	reference does not resolve."""
	if isinstance(value, Ref):
		name = frappe.db.get_value(value.doctype, value.filters, "name")
		if not name and not value.optional:
			raise frappe.DoesNotExistError(f"{value.doctype} {value.filters} not found")
		return name
	if isinstance(value, dict):
		out = {}
		for k, v in value.items():
			resolved = resolve(v)
			if isinstance(v, Ref) and v.optional and resolved is None:
				return None  # a row that needs a missing optional record: leave the row out
			if isinstance(resolved, list):
				resolved = [row for row in resolved if row is not None]
			out[k] = resolved
		return out
	if isinstance(value, list):
		return [resolve(v) for v in value]
	return value


def describe(record):
	doc = record.doc
	for field in ("name", "item_code", "item", "workstation_name", "item_group_name", "supplier_name", "customer_name",
		"salary_component", "designation_name", "holiday_list_name", "uom_name", "warehouse_name", "component_name",
		"supplier_group_name"):
		if doc.get(field):
			return doc[field]
	if doc.get("first_name"):
		return f"{doc['first_name']} {doc.get('last_name', '')}"
	if doc.get("employee"):
		return f"{doc['employee']} {doc.get('attendance_date', '')}"
	return ""
