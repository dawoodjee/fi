import uuid

import frappe
from frappe.model.document import Document


class FiReceipt(Document):
	def before_insert(self):
		if not self.client_id:
			self.client_id = str(uuid.uuid4()).upper()

	def validate(self):
		for row in self.items or []:
			if not row.amount:
				row.amount = (row.quantity or 0) * (row.unit_price or 0)
		if self.total is None and self.items:
			self.total = sum((row.amount or 0) for row in self.items) + (self.tax_amount or 0)
