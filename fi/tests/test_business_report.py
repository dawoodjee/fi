import frappe
from frappe.tests import IntegrationTestCase

from fi import api

MONTH = {"id": "mii-test-1", "business": "Mii", "period": "month", "fromDate": "2026-12-01", "toDate": "2026-12-31", "currency": "zmw"}


class TestBusinessReport(IntegrationTestCase):
	def setUp(self):
		for email in ("mii-a@example.com", "mii-b@example.com"):
			if not frappe.db.exists("User", email):
				frappe.get_doc({"doctype": "User", "email": email, "first_name": "Mii", "send_welcome_email": 0}).insert()
		frappe.set_user("mii-a@example.com")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_sending_again_replaces_and_is_no_spending(self):
		receipts = frappe.db.count("Fi Receipt")
		api.save_business_report({**MONTH, "sales": 100.5, "grossProfit": 40})
		again = api.save_business_report({**MONTH, "sales": 90, "grossProfit": 30, "cashDifference": -5})
		self.assertEqual((again["id"], again["sales"], again["cashDifference"], again["currency"]), ("MII-TEST-1", 90, -5, "ZMW"))
		self.assertEqual([r["sales"] for r in api.list_business_reports("month")], [90])
		self.assertEqual(frappe.db.count("Fi Receipt"), receipts)
		self.assertIn("business_reports", api.me()["features"])

	def test_others_neither_see_nor_change_it(self):
		api.save_business_report({**MONTH, "sales": 100})
		frappe.set_user("mii-b@example.com")
		self.assertEqual(api.list_business_reports(), [])
		with self.assertRaises(frappe.PermissionError):
			api.save_business_report({**MONTH, "sales": 1})
		with self.assertRaises(frappe.PermissionError):
			api.delete_business_report("mii-test-1")
		frappe.set_user("mii-a@example.com")
		self.assertTrue(api.delete_business_report("mii-test-1")["deleted"])

	def test_what_is_no_report_is_refused(self):
		for wrong in ({"id": ""}, {"period": "year"}, {"fromDate": None}, {"fromDate": "2027-01-01"}):
			with self.assertRaises(frappe.ValidationError):
				api.save_business_report({**MONTH, **wrong})
