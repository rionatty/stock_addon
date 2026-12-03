# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""Take the 'Landed Cost Breakdown' report off the site: it has moved to the
CyveTech UI app. Where that app has made the report's record its own, the record
stays, and so does the link to it on the Buying workspace."""

import frappe

from stock_addon.stock_addon.workspace_setup import BUYING_WORKSPACE, _remove_from_workspace

REPORT = "Landed Cost Breakdown"


def execute():
	if frappe.db.get_value("Report", REPORT, "module") == "Stock Addon":
		frappe.delete_doc("Report", REPORT, force=True, ignore_permissions=True)

	if frappe.db.exists("Report", REPORT) or not frappe.db.exists("Workspace", BUYING_WORKSPACE):
		return

	# With a link to a report that is gone, the workspace could not be saved again
	buying = frappe.get_doc("Workspace", BUYING_WORKSPACE)
	if _remove_from_workspace(buying, REPORT):
		buying.flags.ignore_permissions = True
		buying.flags.ignore_links = True
		buying.save()
