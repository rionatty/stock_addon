# Demo script: flexible packaging and printing on ERPNext

A one-on-one walkthrough for a Managing Director, 60 to 75 minutes. It shows
ERPNext as it comes, on generic data for a packaging business, and points out
where the business would be tailored. Each step says where to click, what to
show and the one thing to say.

**Standard** marks what ERPNext does out of the box. **Configured** is
standard features set up for this business. **Tailored** is this demo's
own additions (the `packaging_addon` app).

---

## Before the demo

1. A site with ERPNext, the company made in the setup wizard (currency
   UGX). Put the site's folder name (in `~/frappe-bench/sites`) on the
   first line, then paste:

   ```bash
   SITE=your-site-name
   cd ~/frappe-bench
   [ -d apps/hrms ] || bench get-app hrms --branch version-16
   git clone --branch plastic-addon --origin upstream https://github.com/rionatty/stock_addon.git apps/packaging_addon
   ./env/bin/pip install -e apps/packaging_addon
   grep -qx packaging_addon sites/apps.txt || printf '\npackaging_addon\n' >> sites/apps.txt
   bench --site "$SITE" install-app packaging_addon
   bench --site "$SITE" migrate
   bench restart
   bench --site "$SITE" execute packaging_addon.packaging_addon.demo_setup.run --kwargs "{'company': 'Packaging Demo Ltd', 'abbr': 'PDL'}"
   ```

   HRMS is fetched if the bench has none and goes on the site with the app.
   The last line makes the demo's company if it does not exist yet
   (standard chart, stores, UGX) and reports what it made and anything
   ERPNext refused.
2. Log in once and click through the steps below, so nothing surprises you.
3. Keep two browser tabs: one for the walkthrough, one on the Production
   Wastage report.

What the data holds: 21 items (resins, masterbatch, inks, non-woven fabric,
label stock, plastic waste, production scrap, recycled granules, film rolls,
carrier and garbage bags, DPC sheets, non-woven bags, labels); 8 machines
with hourly costs; 10 BOMs from recycling through extrusion and printing to
finished goods; 5 customers; 5 suppliers including 2 waste collectors; 8
employees with two weeks of attendance (9 to 21 November 2026).

---

## 1. One system (3 min)

**Show:** the Home page and the module workspaces: Stock, Manufacturing,
Selling, Buying, Accounting, HR, Payroll.
**Say:** "Production, stores, sales, finance and payroll in one place. A bag
made on the floor moves stock, costs and the books together."

## 2. What the business is made of (5 min) - Standard / Configured

**Show:** Item list grouped by Item Group: Raw Material (resins,
masterbatch, inks, fabrics), Work In Progress (film rolls), Finished Goods
(polythene bags, DPC sheets, non-woven bags, labels), Recycling (plastic
waste, recycled granules). Open *Printed Carrier Bag 40x60cm*: stock in Nos,
sold also by the Bundle of 1,000, weight 17.7 g per bag.
**Show:** Warehouses: Stores, Work In Progress, Finished Goods, **Recycling
Yard**.
**Say:** "Raw material, work in progress and finished goods are separate,
and waste has a home of its own."

## 3. Buying plastic waste (5 min) - Standard

**Do:** Purchase Receipt from *Kawempe Waste Collectors Group*: 1,500 kg
*Plastic Waste (Bought In)* at 600 into the Recycling Yard. Submit.
**Show:** Stock Ledger for the item: the 1,500 kg arriving.
**Say:** "Buy-back is ordinary buying: the collector, the weight, the price,
the stock. A weighbridge can feed the weight straight in." *(Tailored later:
weighbridge.)*

## 4. Planning production from an order (10 min) - Standard

**Do:** Sales Order for *Lakeview Supermarkets Ltd*: 20,000 *Printed Carrier
Bag 40x60cm*. Then **Create > Production Plan** (or a new Production Plan,
Get Sales Orders).
**Show:** the plan exploding the order through its BOMs: bags need printed
film, printed film needs film, film needs virgin LDPE, **recycled granules**
and masterbatch. *Get Raw Materials*: what is short and what is in stock.
**Show:** the BOM of *LDPE Film Roll*: 78 kg virgin LDPE, 20 kg recycled
granules, 4 kg masterbatch make 100 kg of film, with 2 kg of edge trim
returned as **scrap**, and the Extrusion operation on the Blown Film
Extruder at its hourly cost.
**Say:** "Every product carries its recipe, its machine time and the waste it
is expected to make, so planning knows what to buy and costing knows what it
costs."

## 5. Running production (15 min) - Standard

**Do:** from the plan, make the Work Orders. Open the one for *LDPE Film
Roll*: Start (material to Work In Progress), then Finish, **raising the
LDPE used a little** (say 80 kg instead of 78).
**Show:** the Manufacture stock entry: what was consumed, the film made,
the **edge trim going to the Recycling Yard as scrap**.
**Show:** Job Cards for the operations, with time logged per machine.
**Say:** "What actually went into the machine is recorded against the order,
not assumed from the recipe. That is where wastage becomes visible."

## 6. The recycling loop (5 min) - Standard / Configured

**Do:** Work Order for *Recycled LDPE Granules* from plastic waste (118 kg
waste makes 100 kg of granules; washing and pelletising on the Recycling
Line). Then the second BOM: from **production scrap** (104 kg scrap makes
100 kg).
**Show:** granules arriving in Stores, ready for the next film or DPC run.
The *DPC Sheet* BOM takes 42 kg of recycled granules in 70 kg: 60% recycled
content.
**Say:** "Waste bought in and waste made inside come back as raw material,
and the system knows how much went back into which product."

## 7. Wastage, efficiency and cost (10 min) - Tailored + Standard

**Show:** **Production Wastage** report (Tailored), per work order, in kilos:
Material Used, Good Output, Recyclable Waste, Unrecovered Loss, **Wastage %**
and **Recycled Content %**, with a chart. Switch *Group By* to Production
Item.
**Show (Standard):** Process Loss Report, Work Order Summary, Job Card
Summary, BOM Search / BOM Stock Report, and a BOM's cost: materials plus
machine time at the workstation's hourly rate.
**Say:** "Raw material against output, wastage percentage and how much was
recovered, by order, by product, by period."

## 8. Selling (8 min) - Standard

**Do:** Quotation to *Pearl Beverages Ltd* (garbage bags, DPC sheets), make
it a Sales Order, then Delivery Note and Sales Invoice.
**Show:** the customer's ledger, Accounts Receivable, Sales Analytics.
**Say:** "From quote to cash, with stock and accounts updated at every step."
*(Tailored later: URA EFRIS e-invoicing on the Sales Invoice.)*

## 9. Finance (5 min) - Standard

**Show:** General Ledger for the Sales Invoice and the Manufacture entry,
Profit and Loss, Balance Sheet, Stock Balance and its value.
**Say:** "Production costing is not a separate spreadsheet: every entry above
has already posted to the books at cost."

## 10. HR, attendance and the 56-hour week (10 min) - Configured + Tailored

**Show:** Employees, the *Factory Holidays 2026* list (Sundays and Uganda's
public holidays), the *Factory Day Shift*.
**Show:** **Payroll Settings > Weekly Overtime**: *Pay Overtime on Weekly
Hours*, **56** weekly hours, week ending Sunday, Overtime Type *Weekly
Overtime* (1.5 times the hourly rate of Basic Salary).
**Say:** "ERPNext's standard overtime is daily: hours beyond the shift each
day. Your rule is weekly: only hours beyond 56 at the end of the week. We
set it up that way."

**Show:** Attendance for the week of 9 to 14 November:

| Employee | Week of 9 Nov | Overtime | Week of 16 Nov | Overtime |
|---|---|---|---|---|
| James Okello | 60 h | **4 h** (on Saturday) | 58 h | **2 h** |
| Grace Namuli | 54 h, three 10-hour days | **none** | 57 h | **1 h** |
| Peter Mugisha | 61 h | **5 h** | 45 h (absent Saturday) | none |
| David Ssempala | 54 h (a 4-hour Friday) | none | 60 h | **4 h** |
| Esther Atim | 60 h (absent Saturday) | **4 h** (on Friday) | 60 h | **4 h** |
| Sarah Akello, Brian Kato | 54 h | none | 54 h | none |
| Ruth Nakato | 51 h | none | 51 h | none |

**Point at Grace:** three 10-hour days. On a daily rule she would be paid
overtime. On a weekly rule, 54 hours earns none.

**Do:** Payroll Entry for November 2026, Get Employees, **Create Overtime
Slips**, submit them, then Create and Submit Salary Slips.
**Show:** a salary slip: Basic Salary, **Overtime**, NSSF (5%), PAYE by
band.
**Say:** "Hours come from attendance, normally from the biometric clock. The
week's overtime lands on the payslip with no spreadsheet in between."

## 11. Wrap-up (5 min)

**Standard, as shown:** stock and stores, BOMs and production planning, work
orders and job cards, recycling as ordinary production, buying and selling,
accounting, attendance and payroll.

**Tailored already for this demo:**
- Weekly overtime at 56 hours.
- Production Wastage report: wastage %, recyclable waste and recycled
  content by order and product.

**Likely tailoring, to agree with the department heads:**
1. Weighbridge integration for waste buy-back, raw material receipts and
   dispatch.
2. Packaging quotation calculator: bag size, gauge and colours to film
   weight and price per 1,000.
3. Print job details on orders: colours, cylinders or plates, artwork
   approval.
4. Waste collector pricing by grade, and payment by mobile money.
5. URA EFRIS e-invoicing.
6. Machine downtime and efficiency (OEE) on the shop floor.

**Next step:** demonstrations for the production, stores, finance and HR
heads, each on their own processes.

---

*All names, prices, yields, tax bands and hours are demonstration figures.*
