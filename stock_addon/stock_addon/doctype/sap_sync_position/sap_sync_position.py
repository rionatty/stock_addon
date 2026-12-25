# Copyright (c) 2026, mohtashim and contributors
# For license information, please see license.txt

"""How far each kind of SAP document has been read. Written by
sap_integration.pulling; delete one to start that kind again from now."""

from frappe.model.document import Document


class SAPSyncPosition(Document):
    pass
