# Copyright (c) 2026, CyveTech and contributors
# For license information, please see license.txt

"""An answer given in the Sales Pro app to a rep's request
(salespro_approvals.answer): who approved or refused what, when and why. The
rep's phone reads its own.
"""

from frappe.model.document import Document


class SalesProApproval(Document):
	pass
