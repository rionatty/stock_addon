# Copyright (c) 2026, CyveTech and contributors
# For license information, please see license.txt

"""How a rep's phone is doing, as the Sales Pro app on it last reported.

One record per rep, overwritten each time (salespro_supervisor.phone). It
shows the office what has not arrived yet, and which phones still run an old
version of the app.
"""

from frappe.model.document import Document


class SalesProPhone(Document):
	pass
