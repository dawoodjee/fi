"""Fi mobile, team & MCP API.

All authenticated endpoints expect `Authorization: token <api_key>:<api_secret>`.
Receipt payloads use the same camelCase JSON shape as Swift `ReceiptCore.ReceiptRecord`
so iOS, Android (Swift via swift-java) and the desktop MCP server share one contract.
"""

from __future__ import annotations

import base64
import json
import urllib.parse
import uuid
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_url, getdate
from frappe.utils.password import get_decrypted_password

DOCTYPE = "Fi Receipt"
SETTINGS_DOCTYPE = "Fi Settings"

STATUS_TO_LABEL = {
	"captured": "Captured",
	"ready_for_ai": "Ready for AI",
	"extracted": "Extracted",
	"synced": "Synced",
}
LABEL_TO_STATUS = {v: k for k, v in STATUS_TO_LABEL.items()}

FILTERS = {"document_bw", "enhanced", "original"}

COMMON_WEBMAIL_DOMAINS = {
	"gmail.com",
	"googlemail.com",
	"yahoo.com",
	"outlook.com",
	"hotmail.com",
	"icloud.com",
	"me.com",
	"live.com",
	"proton.me",
	"protonmail.com",
}


# ---------------------------------------------------------------------------
# Health, Profile, Roles & Auth
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def ping():
	return {"app": "fi", "version": "0.2.0", "status": "ok", "site": get_url()}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def login(usr: str, pwd: str, device: str | None = None):
	"""Exchange username/password for a reusable API token plus company & role profile."""
	from frappe.auth import LoginManager

	login_manager = LoginManager()
	login_manager.authenticate(user=usr, pwd=pwd)
	user = login_manager.user

	if not user or user == "Guest":
		frappe.throw(_("Invalid login"), frappe.AuthenticationError)

	api_key, api_secret = _ensure_api_credentials(user)
	profile = _build_profile_payload(user)
	profile["api_key"] = api_key
	profile["api_secret"] = api_secret
	return profile


def _ensure_api_credentials(user: str) -> tuple[str, str]:
	user_doc = frappe.get_doc("User", user)
	api_secret = None
	if user_doc.api_key:
		api_secret = get_decrypted_password("User", user, "api_secret", raise_exception=False)

	if not user_doc.api_key or not api_secret:
		api_key = user_doc.api_key or frappe.generate_hash(length=15)
		api_secret = frappe.generate_hash(length=15)
		user_doc.api_key = api_key
		user_doc.api_secret = api_secret
		user_doc.save(ignore_permissions=True)
		frappe.db.commit()

	return user_doc.api_key, api_secret


def _get_fi_settings_dict() -> dict:
	defaults = {
		"company_name": "",
		"setup_completed": False,
		"default_currency": "ZMW",
		"default_scope": "business",
		"team_visibility": "own_only",
		"ai_mode": "shared_mcp",
		"ai_provider": "gemini",
		"ai_model": "gemini-2.5-flash",
		"has_server_ai_key": False,
	}
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return defaults
	try:
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		raw_scope = (getattr(doc, "default_scope", None) or "Business").lower()
		has_key = bool(
			get_decrypted_password(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "ai_api_key", raise_exception=False)
		)
		return {
			"company_name": (getattr(doc, "company_name", None) or "").strip(),
			"setup_completed": bool(cint(getattr(doc, "setup_completed", 0))),
			"default_currency": ((getattr(doc, "default_currency", None) or "ZMW").strip().upper() or "ZMW"),
			"default_scope": "personal" if raw_scope == "personal" else "business",
			"team_visibility": (
				"everyone" if getattr(doc, "team_visibility", "own_only") == "everyone" else "own_only"
			),
			"ai_mode": "server_api" if getattr(doc, "ai_mode", "shared_mcp") == "server_api" else "shared_mcp",
			"ai_provider": (getattr(doc, "ai_provider", None) or "gemini").strip().lower(),
			"ai_model": (getattr(doc, "ai_model", None) or "gemini-2.5-flash").strip(),
			"has_server_ai_key": has_key,
		}
	except Exception:
		return defaults


def _humanize_domain(host_or_domain: str) -> str:
	host = host_or_domain.split(":")[0].strip().lower()
	if not host:
		return ""
	parts = [p for p in host.split(".") if p]
	while len(parts) > 1 and parts[0] in {"fi", "app", "erp", "www", "receipts", "portal"}:
		parts.pop(0)
	while len(parts) > 1 and parts[-1] in {"app", "com", "org", "net", "co", "zm", "io", "casa", "uk", "za"}:
		parts.pop()
	stem = parts[0] if parts else host
	words = stem.replace("-", " ").replace("_", " ").split()
	return " ".join(w.capitalize() for w in words)


def _suggest_companies(user: str) -> tuple[str, list[str]]:
	suggestions: list[str] = []

	def add(candidate: str | None):
		val = (candidate or "").strip()
		if val and val.lower() not in {s.lower() for s in suggestions}:
			suggestions.append(val)

	if frappe.db.exists("DocType", "Global Defaults"):
		try:
			add(frappe.db.get_single_value("Global Defaults", "default_company"))
		except Exception:
			pass

	if frappe.db.exists("DocType", "Company"):
		try:
			for name in frappe.get_all("Company", pluck="name", limit_page_length=20):
				add(name)
		except Exception:
			pass

	if frappe.db.exists("DocType", "Website Settings"):
		try:
			app_name = frappe.db.get_single_value("Website Settings", "app_name")
			if app_name and app_name.strip().lower() not in {"fi", "frappe", "erpnext"}:
				add(app_name)
		except Exception:
			pass

	try:
		parsed_url = urllib.parse.urlparse(get_url())
		add(_humanize_domain(parsed_url.netloc))
	except Exception:
		pass

	if user and "@" in user:
		domain = user.split("@", 1)[1].strip().lower()
		if domain and domain not in COMMON_WEBMAIL_DOMAINS:
			add(_humanize_domain(domain))

	default_name = suggestions[0] if suggestions else "My Workspace"
	return default_name, suggestions


def _build_profile_payload(user: str) -> dict:
	roles = sorted(set(frappe.get_roles(user)))
	is_sys_mgr = "System Manager" in roles
	is_admin = is_sys_mgr or ("Accounts Manager" in roles)
	settings = _get_fi_settings_dict()
	default_company, suggested = _suggest_companies(user)
	effective_company = settings["company_name"] or default_company
	full_name = frappe.db.get_value("User", user, "full_name") or user

	receipt_filters = {} if _can_access_all_team_receipts(user, for_write=False) else {"owner": user}

	return {
		"user": user,
		"full_name": full_name,
		"site": get_url(),
		"receipt_count": frappe.db.count(DOCTYPE, receipt_filters),
		"roles": roles,
		"is_system_manager": is_sys_mgr,
		"is_admin": is_admin,
		"company_name": effective_company,
		"suggested_companies": suggested,
		"setup_completed": settings["setup_completed"],
		"default_currency": settings["default_currency"],
		"default_scope": settings["default_scope"],
		"team_visibility": settings["team_visibility"],
		"ai_mode": settings["ai_mode"],
		"ai_provider": settings["ai_provider"],
		"ai_model": settings["ai_model"],
		"has_server_ai_key": settings["has_server_ai_key"],
	}


def _can_access_all_team_receipts(user: str, for_write: bool = False) -> bool:
	roles = set(frappe.get_roles(user))
	if "System Manager" in roles or "Accounts Manager" in roles:
		return True
	if not for_write:
		settings = _get_fi_settings_dict()
		return settings["team_visibility"] == "everyone"
	return False


@frappe.whitelist(methods=["GET"])
def me():
	return _build_profile_payload(frappe.session.user)


@frappe.whitelist(methods=["POST"])
def update_site_config(
	company_name: str | None = None,
	default_currency: str | None = None,
	default_scope: str | None = None,
	team_visibility: str | None = None,
	ai_mode: str | None = None,
	ai_provider: str | None = None,
	ai_model: str | None = None,
	ai_api_key: str | None = None,
):
	"""Update workspace settings (System Manager only)."""
	if "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only System Managers can update workspace settings."), frappe.PermissionError)

	doc = frappe.get_single(SETTINGS_DOCTYPE)
	if company_name is not None and company_name.strip():
		doc.company_name = company_name.strip()
	if default_currency is not None and default_currency.strip():
		doc.default_currency = default_currency.strip().upper()[:6]
	if default_scope is not None:
		doc.default_scope = "Personal" if default_scope.strip().lower() == "personal" else "Business"
	if team_visibility is not None:
		doc.team_visibility = "everyone" if team_visibility.strip().lower() == "everyone" else "own_only"
	if ai_mode is not None:
		doc.ai_mode = "server_api" if ai_mode.strip().lower() == "server_api" else "shared_mcp"
	if ai_provider is not None and ai_provider.strip().lower() in {"gemini", "openai", "anthropic"}:
		doc.ai_provider = ai_provider.strip().lower()
	if ai_model is not None and ai_model.strip():
		doc.ai_model = ai_model.strip()
	if ai_api_key is not None and ai_api_key.strip():
		doc.ai_api_key = ai_api_key.strip()

	doc.setup_completed = 1
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_cache()

	return _build_profile_payload(frappe.session.user)


@frappe.whitelist(methods=["POST"])
def create_device_link():
	"""Issue a short-lived one-time pairing code + QR URI for the signed-in user."""
	user = frappe.session.user
	code = frappe.generate_hash(length=24)
	expires_in = 600
	frappe.cache.set_value(f"fi:device_link:{code}", user, expires_in_sec=expires_in)
	site = get_url()
	qr_payload = f"fi://link?site={urllib.parse.quote(site, safe='')}&code={code}"
	profile = _build_profile_payload(user)
	return {
		"site": site,
		"code": code,
		"qr_payload": qr_payload,
		"user": user,
		"full_name": profile["full_name"],
		"role": "admin" if profile["is_system_manager"] else "user",
		"company_name": profile["company_name"],
		"expires_in": expires_in,
	}


@frappe.whitelist(methods=["POST"])
def create_team_invite(email: str, full_name: str = "", role: str = "user"):
	"""System Manager invite: create the Frappe User if missing, assign role, and issue a QR pairing code."""
	if "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only System Managers can invite team members."), frappe.PermissionError)

	clean_email = (email or "").strip().lower()
	if not clean_email or "@" not in clean_email:
		frappe.throw(_("Enter a valid email address."))

	target_role = "admin" if (role or "").strip().lower() == "admin" else "user"
	clean_name = (full_name or "").strip() or clean_email.split("@", 1)[0].replace(".", " ").title()

	created = False
	if not frappe.db.exists("User", clean_email):
		user_doc = frappe.get_doc(
			{
				"doctype": "User",
				"email": clean_email,
				"first_name": clean_name,
				"enabled": 1,
				"send_welcome_email": 0,
				"user_type": "System User",
			}
		)
		user_doc.flags.no_welcome_mail = True
		user_doc.insert(ignore_permissions=True)
		created = True
	else:
		user_doc = frappe.get_doc("User", clean_email)

	existing_roles = {r.role for r in (user_doc.roles or [])}
	if target_role == "admin":
		if "System Manager" not in existing_roles and frappe.db.exists("Role", "System Manager"):
			user_doc.append("roles", {"role": "System Manager"})
	else:
		if "Accounts User" not in existing_roles and frappe.db.exists("Role", "Accounts User"):
			user_doc.append("roles", {"role": "Accounts User"})
		if created:
			user_doc.roles = [r for r in user_doc.roles if r.role != "System Manager"]

	user_doc.save(ignore_permissions=True)
	frappe.db.commit()

	code = frappe.generate_hash(length=24)
	expires_in = 900
	frappe.cache.set_value(f"fi:device_link:{code}", clean_email, expires_in_sec=expires_in)
	site = get_url()
	qr_payload = f"fi://link?site={urllib.parse.quote(site, safe='')}&code={code}"
	settings = _get_fi_settings_dict()
	default_company, _suggested = _suggest_companies(frappe.session.user)

	return {
		"site": site,
		"code": code,
		"qr_payload": qr_payload,
		"user": clean_email,
		"full_name": user_doc.full_name or clean_name,
		"role": target_role,
		"company_name": settings["company_name"] or default_company,
		"expires_in": expires_in,
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def redeem_device_link(code: str):
	"""Exchange a one-time QR pairing code for API credentials, company profile & roles."""
	key = f"fi:device_link:{(code or '').strip()}"
	user = frappe.cache.get_value(key)
	if not user:
		frappe.throw(_("Invalid or expired pairing code"), frappe.AuthenticationError)
	frappe.cache.delete_value(key)
	api_key, api_secret = _ensure_api_credentials(user)
	profile = _build_profile_payload(user)
	profile["api_key"] = api_key
	profile["api_secret"] = api_secret
	return profile


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def upload_receipt(payload, image_base64: str | None = None, device: str | None = None):
	"""Create (or idempotently update) a Fi Receipt from a ReceiptRecord JSON payload."""
	data = _as_dict(payload)
	client_id = str(data.get("id") or "").upper() or str(uuid.uuid4()).upper()

	existing = frappe.db.get_value(DOCTYPE, {"client_id": client_id})
	if existing:
		doc = frappe.get_doc(DOCTYPE, existing)
		if doc.owner != frappe.session.user and not _can_access_all_team_receipts(
			frappe.session.user, for_write=True
		):
			doc.check_permission("write")
	else:
		doc = frappe.new_doc(DOCTYPE)
		doc.client_id = client_id

	_apply_record(doc, data, include_status=not existing)
	if device:
		doc.device = device[:140]

	if existing:
		doc.save(ignore_permissions=_can_access_all_team_receipts(frappe.session.user, for_write=True))
	else:
		doc.insert()

	attached_new_image = False
	if image_base64 and not doc.image:
		_attach_image(doc, image_base64, data)
		attached_new_image = True

	if attached_new_image and doc.status in {"Captured", "Ready for AI"}:
		try:
			from fi.server_ai import enqueue_if_configured

			enqueue_if_configured(doc.name)
		except Exception:
			pass

	return to_record(doc.reload() or doc)


@frappe.whitelist(methods=["GET", "POST"])
def list_receipts(status: str | None = None, limit: int = 100, modified_after: str | None = None):
	filters: dict = {}
	if status:
		filters["status"] = STATUS_TO_LABEL.get(status, status)
	if modified_after:
		filters["modified"] = (">", modified_after)

	can_view_all = _can_access_all_team_receipts(frappe.session.user, for_write=False)
	if not can_view_all:
		filters["owner"] = frappe.session.user

	names = frappe.get_all(
		DOCTYPE,
		filters=filters,
		pluck="name",
		order_by="creation desc",
		limit_page_length=min(cint(limit) or 100, 500),
	)
	return [to_record(frappe.get_doc(DOCTYPE, name)) for name in names]


@frappe.whitelist(methods=["GET"])
def get_receipt(name: str | None = None, client_id: str | None = None, include_image: int = 0):
	doc = _get_doc(name, client_id)
	if doc.owner != frappe.session.user and not _can_access_all_team_receipts(
		frappe.session.user, for_write=False
	):
		doc.check_permission("read")
	record = to_record(doc)
	if cint(include_image) and doc.image:
		file_name = frappe.db.get_value("File", {"file_url": doc.image}, "name")
		if file_name:
			content = frappe.get_doc("File", file_name).get_content()
			if isinstance(content, str):
				content = content.encode()
			record["imageBase64"] = base64.b64encode(content).decode()
	return record


@frappe.whitelist(methods=["POST"])
def update_extraction(data, name: str | None = None, client_id: str | None = None):
	"""Called by the desktop AI/MCP server after reading the receipt image."""
	values = _as_dict(data)
	doc = _get_doc(name or values.get("remoteName"), client_id or values.get("id"))
	can_write_all = _can_access_all_team_receipts(frappe.session.user, for_write=True)
	if doc.owner != frappe.session.user and not can_write_all:
		doc.check_permission("write")

	_apply_record(doc, values, include_status=False, include_asset=False)
	doc.status = STATUS_TO_LABEL.get(values.get("status") or "", "Extracted")
	doc.save(ignore_permissions=can_write_all)
	return to_record(doc)


@frappe.whitelist(methods=["POST"])
def delete_receipt(name: str | None = None, client_id: str | None = None):
	"""Delete a Fi Receipt owned by the authenticated user (or Admin)."""
	doc = _get_doc(name, client_id)
	can_delete_all = _can_access_all_team_receipts(frappe.session.user, for_write=True)
	if doc.owner != frappe.session.user and not can_delete_all:
		doc.check_permission("delete")
	deleted_name = doc.name
	frappe.delete_doc(DOCTYPE, deleted_name, ignore_permissions=can_delete_all)
	return {"deleted": True, "name": deleted_name}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _as_dict(value) -> dict:
	if value is None:
		return {}
	if isinstance(value, dict):
		return value
	try:
		parsed = json.loads(value)
	except (TypeError, ValueError):
		frappe.throw(_("Expected a JSON object"))
	if not isinstance(parsed, dict):
		frappe.throw(_("Expected a JSON object"))
	return parsed


def _get_doc(name: str | None, client_id: str | None):
	if name and frappe.db.exists(DOCTYPE, name):
		return frappe.get_doc(DOCTYPE, name)
	if client_id:
		found = frappe.db.get_value(DOCTYPE, {"client_id": str(client_id).upper()})
		if found:
			return frappe.get_doc(DOCTYPE, found)
	frappe.throw(_("Fi Receipt not found"), frappe.DoesNotExistError)


def _apply_record(doc, data: dict, include_status: bool = True, include_asset: bool = True):
	if include_status and data.get("status"):
		doc.status = STATUS_TO_LABEL.get(data["status"], doc.status or "Ready for AI")

	if data.get("documentType"):
		doc.document_type = "Invoice" if data["documentType"] == "invoice" else "Receipt"
	if data.get("scope"):
		doc.scope = "Personal" if data["scope"] == "personal" else "Business"

	for key, field in (
		("merchant", "merchant"),
		("currency", "currency"),
		("category", "category"),
		("paymentMethod", "payment_method"),
		("notes", "notes"),
		("ocrText", "ocr_text"),
	):
		if key in data and data[key] is not None:
			doc.set(field, data[key])

	for key, field in (("subtotal", "subtotal"), ("taxAmount", "tax_amount"), ("total", "total")):
		if key in data:
			doc.set(field, None if data[key] is None else flt(data[key]))

	if data.get("transactionDate"):
		doc.transaction_date = getdate(str(data["transactionDate"])[:10])

	if isinstance(data.get("lineItems"), list) and (data["lineItems"] or not include_asset):
		doc.set("items", [])
		for item in data["lineItems"]:
			doc.append(
				"items",
				{
					"description": item.get("description") or "",
					"quantity": flt(item.get("quantity") or 1),
					"unit_price": flt(item.get("unitPrice")),
					"amount": flt(item.get("amount")),
				},
			)

	asset = data.get("asset") if include_asset else None
	if isinstance(asset, dict):
		doc.filename = asset.get("filename")
		doc.original_bytes = cint(asset.get("originalBytes"))
		doc.compressed_bytes = cint(asset.get("compressedBytes"))
		doc.width = cint(asset.get("width"))
		doc.height = cint(asset.get("height"))
		doc.image_filter = asset.get("filter")
		doc.sha256 = asset.get("sha256")


def _attach_image(doc, image_base64: str, data: dict):
	try:
		content = base64.b64decode(image_base64, validate=False)
	except Exception:
		frappe.throw(_("Invalid image_base64"))

	asset = data.get("asset") or {}
	file_name = asset.get("filename") or f"{doc.name}.jpg"
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"attached_to_doctype": DOCTYPE,
			"attached_to_name": doc.name,
			"attached_to_field": "image",
			"is_private": 1,
			"content": content,
		}
	)
	file_doc.save(ignore_permissions=True)
	doc.db_set("image", file_doc.file_url)


def _iso(value) -> str | None:
	if not value:
		return None
	if isinstance(value, date) and not isinstance(value, datetime):
		value = datetime(value.year, value.month, value.day, 12, 0, 0)
	if isinstance(value, str):
		value = frappe.utils.get_datetime(value)
	tz = ZoneInfo(frappe.utils.get_system_timezone() or "UTC")
	if value.tzinfo is None:
		value = value.replace(tzinfo=tz)
	return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_record(doc) -> dict:
	"""Serialize a Fi Receipt into the Swift `ReceiptRecord` JSON shape."""
	has_asset = bool(doc.filename or doc.compressed_bytes)
	owner = doc.owner or ""
	owner_full = frappe.db.get_value("User", owner, "full_name") or owner if owner else ""
	return {
		"id": (doc.client_id or str(uuid.uuid5(uuid.NAMESPACE_URL, doc.name))).upper(),
		"documentType": "invoice" if doc.document_type == "Invoice" else "receipt",
		"scope": "personal" if doc.scope == "Personal" else "business",
		"status": LABEL_TO_STATUS.get(doc.status, "ready_for_ai"),
		"merchant": doc.merchant or "",
		"transactionDate": _iso(doc.transaction_date or doc.creation),
		"currency": doc.currency or "ZMW",
		"subtotal": doc.subtotal if doc.subtotal else None,
		"taxAmount": doc.tax_amount if doc.tax_amount else None,
		"total": doc.total if doc.total else None,
		"category": doc.category or "Uncategorized",
		"paymentMethod": doc.payment_method or "",
		"notes": doc.notes or "",
		"ocrText": doc.ocr_text or None,
		"owner": owner or None,
		"ownerFullName": owner_full or None,
		"lineItems": [
			{
				"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc.name}/{row.name}")).upper(),
				"description": row.description or "",
				"quantity": flt(row.quantity) or 1,
				"unitPrice": flt(row.unit_price),
				"amount": flt(row.amount),
			}
			for row in (doc.items or [])
		],
		"asset": {
			"filename": doc.filename or "",
			"mimeType": "image/jpeg",
			"originalBytes": cint(doc.original_bytes),
			"compressedBytes": cint(doc.compressed_bytes),
			"width": cint(doc.width),
			"height": cint(doc.height),
			"filter": doc.image_filter if doc.image_filter in FILTERS else "document_bw",
			"sha256": doc.sha256 or "",
		}
		if has_asset
		else None,
		"frappeSync": {
			"remoteDocType": DOCTYPE,
			"remoteName": doc.name,
			"syncedAt": _iso(doc.modified),
		},
		"createdAt": _iso(doc.creation),
		"imageUrl": get_url(doc.image) if doc.image else None,
	}
