# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class SAPIntegrationLog(Document):
    @staticmethod
    def clear_old_logs(days=90):
        """Called by Frappe's daily log clearing (Log Settings).

        Every sync writes here every few minutes. Not less than 30 days: what
        failed is counted and sent again from these entries.
        """
        table = frappe.qb.DocType("SAP Integration Log")
        frappe.db.delete(table, filters=(table.creation < (Now() - Interval(days=max(30, int(days))))))
