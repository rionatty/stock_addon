## Packaging Addon

Flexible packaging and printing on ERPNext and HRMS (v16): a weekly overtime
rule, a production wastage and recycling report, and a ready demonstration
of a packaging business.

### Weekly overtime

HRMS counts overtime per day: a day's hours beyond its shift. Many factories
pay on the week: only the hours beyond a weekly target count. Tick
**Payroll Settings > Weekly Overtime > Pay Overtime on Weekly Hours**, set
the weekly hours (56), the day the week ends and the Overtime Type, and each
week's overtime is put on its last worked day as attendance is marked. The
Overtime Slip, Payroll Entry and salary slip then work as HRMS made them.

For attendance marked before the setting was ticked:

```bash
bench --site SITE execute packaging_addon.packaging_addon.weekly_overtime.recalculate \
    --kwargs "{'from_date': '2026-11-01', 'to_date': '2026-11-30'}"
```

### Production Wastage

Per work order or per product, in kilos: material used, good output,
recyclable waste (scrap and by-products), unrecovered loss, **wastage %**,
and **recycled content %** for items ticked *Recycled Material*. Items are
weighed through their stock UOM (Kg) or their Weight per Unit; items with
neither are listed rather than guessed.

### Demo

```bash
bench --site SITE execute packaging_addon.packaging_addon.demo_setup.run \
    --kwargs "{'company': 'COMPANY NAME'}"
```

It sets up a packaging and printing company on a company made by the setup
wizard: items, stores including a recycling yard, machines with hourly
costs, BOMs from recycling through extrusion and printing to bags, DPC
sheets and labels, suppliers including waste collectors, customers,
employees, payroll with weekly overtime, and two weeks of attendance.
Running it again adds only what is missing. [DEMO_SCRIPT.md](DEMO_SCRIPT.md)
walks through it. All figures are for demonstration.

### Install

```bash
bench get-app --branch main <repository url>
bench --site SITE install-app packaging_addon
bench --site SITE migrate
```

Needs ERPNext and HRMS.

#### License

MIT
