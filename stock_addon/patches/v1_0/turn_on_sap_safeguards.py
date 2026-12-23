# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Switch the new SAP safeguards on where the settings exist already.

A DocType default only reaches new records, and SAP Integration Settings is
a Single that every site already has. Without this the resending, the
cancellations and the nightly check would arrive switched off, with nothing
to say so.

Runs once, and leaves alone anything that has a value.
"""

import frappe

SETTINGS = "SAP Integration Settings"
DEFAULTS = {
    "push_cancellations": 1,
    "auto_resend": 1,
    "pull_cancellations": 1,
    "match_check": 1,
    "match_check_days": 7,
    "match_check_tolerance": 1,
}


def execute():
    if not frappe.db.exists("DocType", SETTINGS):
        return
    saved = {field for (field,) in frappe.db.sql(
        "SELECT field FROM `tabSingles` WHERE doctype = %s", (SETTINGS,))}
    if not saved:
        return                          # never opened: the defaults apply
    for field, value in DEFAULTS.items():
        if field not in saved:
            frappe.db.set_single_value(SETTINGS, field, value)
