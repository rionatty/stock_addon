# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Which way each kind of document travels between SAP and ERPNext.

What can be entered in either system has one setting that says where it is
entered, rather than two switches that can contradict each other:

    Off               nothing moves (a new setting reads as this)
    SAP to ERPNext    entered in SAP, copied here
    ERPNext to SAP    entered here, copied to SAP
    Both Ways         entered in either; the other gets a copy

A document belongs to the system it was entered in. The copy says so
("Entered in SAP"), is never sent back, and is cancelled where it belongs.
"""

import frappe
from frappe import _

from stock_addon.stock_addon.sap_integration.connection import get_settings, integration_enabled

OFF = "Off"
FROM_SAP = "SAP to ERPNext"
TO_SAP = "ERPNext to SAP"
BOTH = "Both Ways"


def direction(field):
    if not integration_enabled():
        return OFF
    return (get_settings().get(field) or OFF).strip() or OFF


def from_sap(field):
    return direction(field) in (FROM_SAP, BOTH)


def to_sap(field):
    return direction(field) in (TO_SAP, BOTH)


def not_sent(field):
    """Why a document may not go to SAP, for the person who pressed the
    button, or None where it may."""
    if to_sap(field):
        return None
    label = frappe.get_meta("SAP Integration Settings").get_label(field)
    return _("'{0}' in SAP Integration Settings does not send anything to SAP.").format(_(label))


def switched_off(flag, doctype):
    """The same for what goes one way only, and has a switch of its own."""
    if integration_enabled(flag):
        return None
    return _("Pushing {0} is switched off in SAP Integration Settings.").format(_(doctype))
