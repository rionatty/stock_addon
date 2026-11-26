# Copyright (c) 2026, CyveTech and contributors
# For license information, please see license.txt

"""Overtime by the week: only the hours beyond the weekly hours count.

HRMS works overtime out per day: the hours of a day beyond its shift's
length, put on that day's attendance (Shift Type: Allow Overtime). Many
factories pay on the week instead - a weekly target, 56 hours here, and
overtime only for what the week went beyond it. A long Monday made up for
by a short Friday earns nothing.

With "Pay Overtime on Weekly Hours" ticked in Payroll Settings, the week
decides. Each time an attendance is submitted or cancelled, the employee's
week is added up again (Present, Half Day and Work From Home days, from
their working hours) and its overtime - the hours beyond the weekly hours -
is put on the week's last worked day, the day the week's hours were
reached. The week's other days carry none, including any daily overtime
HRMS had put on them.

Everything after that is HRMS's own and unchanged: the Overtime Slip reads
overtime from attendance, Payroll Entry creates and submits the slips, and
the amount reaches the salary slip as Additional Salary, at the Overtime
Type's rate and multiplier.
"""

from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

SETTINGS = "Payroll Settings"
WORKED = ("Present", "Half Day", "Work From Home")
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def get_settings():
	"""The weekly overtime settings, or None when the week does not decide."""
	if not cint(frappe.db.get_single_value(SETTINGS, "custom_weekly_overtime")):
		return None

	overtime_type = frappe.db.get_single_value(SETTINGS, "custom_weekly_overtime_type")
	if not overtime_type:
		frappe.throw(
			_("Set the Overtime Type for weekly overtime in Payroll Settings."), title=_("Weekly Overtime")
		)

	hours = flt(frappe.db.get_single_value(SETTINGS, "custom_weekly_overtime_hours")) or 56
	days = cint(frappe.db.get_single_value(SETTINGS, "custom_working_days_per_week")) or 6
	week_ends_on = frappe.db.get_single_value(SETTINGS, "custom_week_ends_on") or "Sunday"
	return frappe._dict(hours=hours, days=days, week_ends_on=week_ends_on, overtime_type=overtime_type)


def week_of(date, week_ends_on):
	"""The first and last day of the week a date falls in."""
	date = getdate(date)
	end = date + timedelta(days=(WEEKDAYS.index(week_ends_on) - date.weekday()) % 7)
	return end - timedelta(days=6), end


def on_attendance_change(doc, method=None):
	"""Attendance on_submit and on_cancel (hooks.py)."""
	settings = get_settings()
	if settings:
		recalculate_week(doc.employee, doc.attendance_date, settings)


def recalculate_week(employee, date, settings):
	"""Put the week's overtime on its last worked day, and none on the others."""
	start, end = week_of(date, settings.week_ends_on)
	records = frappe.get_all(
		"Attendance",
		filters={"employee": employee, "docstatus": 1, "attendance_date": ["between", [start, end]]},
		fields=[
			"name",
			"attendance_date",
			"status",
			"working_hours",
			"overtime_type",
			"actual_overtime_duration",
			"standard_working_hours",
		],
		order_by="attendance_date asc",
	)
	worked = [r for r in records if r.status in WORKED]
	total = sum(flt(r.working_hours) for r in worked)
	overtime = flt(total - settings.hours, 2) if total > settings.hours else 0.0
	last = worked[-1].name if worked else None

	for r in records:
		if r.name == last and overtime > 0:
			wanted = {
				"overtime_type": settings.overtime_type,
				"actual_overtime_duration": overtime,
				# what the Overtime Type works its hourly rate from: a working day's hours
				"standard_working_hours": flt(settings.hours / settings.days, 2),
			}
		else:
			wanted = {"overtime_type": None, "actual_overtime_duration": 0.0}

		current = {
			"overtime_type": r.overtime_type or None,
			"actual_overtime_duration": flt(r.actual_overtime_duration),
			"standard_working_hours": flt(r.standard_working_hours),
		}
		if any(current[k] != v for k, v in wanted.items()):
			frappe.db.set_value("Attendance", r.name, wanted, update_modified=False)

	return overtime


@frappe.whitelist()
def recalculate(from_date, to_date, employee=None):
	"""Work weekly overtime out again for every week in a period, for attendance
	marked before the setting was ticked or changed:

		bench --site SITE execute packaging_addon.packaging_addon.weekly_overtime.recalculate \\
			--kwargs "{'from_date': '2026-11-01', 'to_date': '2026-11-30'}"
	"""
	frappe.only_for(("HR Manager", "System Manager"))
	settings = get_settings()
	if not settings:
		frappe.throw(_("Tick Pay Overtime on Weekly Hours in Payroll Settings first."), title=_("Weekly Overtime"))

	filters = {"docstatus": 1, "attendance_date": ["between", [getdate(from_date), getdate(to_date)]]}
	if employee:
		filters["employee"] = employee

	weeks = set()
	for r in frappe.get_all("Attendance", filters=filters, fields=["employee", "attendance_date"]):
		weeks.add((r.employee, week_of(r.attendance_date, settings.week_ends_on)[1]))

	for emp, week_end in sorted(weeks):
		recalculate_week(emp, week_end, settings)
	return len(weeks)
