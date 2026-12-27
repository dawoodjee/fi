import frappe

LOGO_URL = "/assets/fi/logo.svg"


def apply_branding():
	for doctype, fields in (
		("Navbar Settings", {"app_logo": LOGO_URL}),
		(
			"Website Settings",
			{
				"app_name": "Fi",
				"app_logo": LOGO_URL,
				"banner_image": LOGO_URL,
				"favicon": LOGO_URL,
				"home_page": "index",
			},
		),
	):
		if frappe.db.exists("DocType", doctype):
			doc = frappe.get_single(doctype)
			for field, val in fields.items():
				if hasattr(doc, field):
					setattr(doc, field, val)
			doc.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_cache()
