import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate


class FiBusinessReport(Document):
	def validate(self):
		if getdate(self.from_date) > getdate(self.to_date):
			frappe.throw(_("The report ends before it starts"))
