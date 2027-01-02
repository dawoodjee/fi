"""Fi mobile, team & MCP API.

All authenticated endpoints expect `Authorization: token <api_key>:<api_secret>`.
Receipt payloads use the same camelCase JSON shape as Swift `ReceiptCore.ReceiptRecord`
so iOS, Android (Swift via swift-java) and the desktop MCP server share one contract.
"""

from __future__ import annotations

import base64
import hashlib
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


DEFAULT_CATEGORIES = [
	"Meals & Supplies",
	"Transport & Travel",
	"Software & Tools",
	"Office & Equipment",
	"Groceries",
	"Utilities & Internet",
	"Professional Services",
	"Health",
	"Uncategorized",
]


# ---------------------------------------------------------------------------
# Health, Profile, Roles & Auth
# ---------------------------------------------------------------------------


def _safe_json_loads(raw, default):
	if not raw:
		return default
	try:
		return json.loads(raw)
	except Exception:
		return default


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def ping():
	return {
		"app": "fi",
		"version": "0.8.2",
		"status": "ok",
		"site": get_url(),
		"release_url": "https://github.com/dawoodjee/fi-app/releases/latest",
		"apk_url": "https://github.com/dawoodjee/fi-app/releases/download/0.8.2/fi-0.8.2.apk",
		"release_notes": "Auto-refresh, checked-cloud sync icon, resumable offline AI downloads & first-scan prompt.",
	}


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


def _parse_categories(raw: str | None) -> list[str]:
	if not raw:
		return list(DEFAULT_CATEGORIES)
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, list):
			cleaned: list[str] = []
			seen: set[str] = set()
			for item in parsed:
				s = str(item or "").strip()
				if s and s.lower() not in seen:
					seen.add(s.lower())
					cleaned.append(s)
			if cleaned:
				if "uncategorized" not in seen:
					cleaned.append("Uncategorized")
				return cleaned
	except Exception:
		pass
	return list(DEFAULT_CATEGORIES)


def _parse_budgets(raw: str | None) -> dict:
	if not raw:
		return {}
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, dict):
			return parsed
	except Exception:
		pass
	return {}


def _parse_vendor_rules(raw: str | None) -> list[dict]:
	if not raw:
		return []
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, list):
			return [r for r in parsed if isinstance(r, dict) and r.get("pattern")]
	except Exception:
		pass
	return []


def _parse_user_caps(raw: str | None) -> dict:
	if not raw:
		return {}
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, dict):
			return {str(k).strip().lower(): round(flt(v), 2) for k, v in parsed.items() if str(k).strip() and flt(v) > 0}
	except Exception:
		pass
	return {}


APPROVAL_TO_LABEL = {
	"pending_review": "Pending Review",
	"approved": "Approved",
	"reimbursed": "Reimbursed",
	"rejected": "Rejected",
}
LABEL_TO_APPROVAL = {v: k for k, v in APPROVAL_TO_LABEL.items()}


def _get_fi_settings_dict() -> dict:
	defaults = {
		"company_name": "",
		"workspace_stage": "pilot",
		"setup_completed": False,
		"default_currency": "ZMW",
		"default_scope": "business",
		"tax_country": "ZM",
		"team_visibility": "own_only",
		"ai_mode": "shared_mcp",
		"ai_provider": "gemini",
		"ai_model": "gemini-2.5-flash",
		"has_server_ai_key": False,
		"erpnext_url": "",
		"erpnext_company": "",
		"has_erpnext_credentials": False,
		"categories": list(DEFAULT_CATEGORIES),
		"budgets": {},
		"vendor_rules": [],
		"user_caps": {},
	}
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return defaults
	try:
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		raw_scope = (getattr(doc, "default_scope", None) or "Business").lower()
		raw_stage = (getattr(doc, "workspace_stage", None) or "pilot").strip().lower()
		has_key = bool(
			get_decrypted_password(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "ai_api_key", raise_exception=False)
		)
		erp_key = (getattr(doc, "erpnext_api_key", None) or "").strip()
		erp_secret = get_decrypted_password(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "erpnext_api_secret", raise_exception=False)
		return {
			"company_name": (getattr(doc, "company_name", None) or "").strip(),
			"workspace_stage": "live" if raw_stage == "live" else "pilot",
			"setup_completed": bool(cint(getattr(doc, "setup_completed", 0))),
			"default_currency": ((getattr(doc, "default_currency", None) or "ZMW").strip().upper() or "ZMW"),
			"default_scope": "personal" if raw_scope == "personal" else "business",
			"tax_country": (getattr(doc, "tax_country", None) or "ZM").strip().upper() or "ZM",
			"team_visibility": (
				"everyone" if getattr(doc, "team_visibility", "own_only") == "everyone" else "own_only"
			),
			"ai_mode": "server_api" if getattr(doc, "ai_mode", "shared_mcp") == "server_api" else "shared_mcp",
			"ai_provider": (getattr(doc, "ai_provider", None) or "gemini").strip().lower(),
			"ai_model": (getattr(doc, "ai_model", None) or "gemini-2.5-flash").strip(),
			"has_server_ai_key": has_key,
			"erpnext_url": (getattr(doc, "erpnext_url", None) or "").strip().rstrip("/"),
			"erpnext_company": (getattr(doc, "erpnext_company", None) or "").strip(),
			"has_erpnext_credentials": bool(erp_key and erp_secret),
			"categories": _parse_categories(getattr(doc, "categories_json", None)),
			"budgets": _parse_budgets(getattr(doc, "budgets_json", None)),
			"vendor_rules": _parse_vendor_rules(getattr(doc, "training_rules_json", None))[:200],
			"user_caps": _parse_user_caps(getattr(doc, "user_caps_json", None)),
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
		"features": ["business_reports"],
		"roles": roles,
		"is_system_manager": is_sys_mgr,
		"is_admin": is_admin,
		"company_name": effective_company,
		"workspace_stage": settings["workspace_stage"],
		"suggested_companies": suggested,
		"setup_completed": settings["setup_completed"],
		"default_currency": settings["default_currency"],
		"default_scope": settings["default_scope"],
		"tax_country": settings["tax_country"],
		"team_visibility": settings["team_visibility"],
		"ai_mode": settings["ai_mode"],
		"ai_provider": settings["ai_provider"],
		"ai_model": settings["ai_model"],
		"has_server_ai_key": settings["has_server_ai_key"],
		"erpnext_url": settings["erpnext_url"],
		"erpnext_company": settings["erpnext_company"],
		"has_erpnext_credentials": settings["has_erpnext_credentials"],
		"categories": settings["categories"],
		"budgets": settings["budgets"],
		"vendor_rules": settings["vendor_rules"],
		"user_caps": settings["user_caps"],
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
	workspace_stage: str | None = None,
	default_currency: str | None = None,
	default_scope: str | None = None,
	tax_country: str | None = None,
	team_visibility: str | None = None,
	ai_mode: str | None = None,
	ai_provider: str | None = None,
	ai_model: str | None = None,
	ai_api_key: str | None = None,
	erpnext_url: str | None = None,
	erpnext_company: str | None = None,
	erpnext_api_key: str | None = None,
	erpnext_api_secret: str | None = None,
	categories_json: str | None = None,
	budgets_json: str | None = None,
	user_caps_json: str | None = None,
):
	"""Update workspace settings (System Manager only)."""
	if "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only System Managers can update workspace settings."), frappe.PermissionError)

	doc = frappe.get_single(SETTINGS_DOCTYPE)
	current_stage = (getattr(doc, "workspace_stage", None) or "pilot").strip().lower()
	next_stage = current_stage
	if workspace_stage is not None and workspace_stage.strip().lower() in {"pilot", "live"}:
		next_stage = workspace_stage.strip().lower()
		doc.workspace_stage = next_stage

	if company_name is not None and company_name.strip():
		incoming_name = company_name.strip()
		# Allow changing company name freely while in pilot (or when switching back to pilot).
		if current_stage != "live" or next_stage == "pilot" or not (doc.company_name or "").strip():
			doc.company_name = incoming_name
		elif incoming_name != (doc.company_name or "").strip():
			frappe.throw(_("Company name is locked in Live mode. Switch back to Pilot to change it."))

	if default_currency is not None and default_currency.strip():
		doc.default_currency = default_currency.strip().upper()[:6]
	if default_scope is not None:
		doc.default_scope = "Personal" if default_scope.strip().lower() == "personal" else "Business"
	if tax_country is not None and tax_country.strip().upper() in {"ZM", "ZA", "KE", "GB", "US", "NONE"}:
		doc.tax_country = tax_country.strip().upper()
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
	if erpnext_url is not None:
		raw_erp = erpnext_url.strip().rstrip("/")
		if raw_erp and not raw_erp.startswith(("http://", "https://")):
			raw_erp = f"https://{raw_erp}"
		doc.erpnext_url = raw_erp
	if erpnext_company is not None:
		doc.erpnext_company = erpnext_company.strip()
	if erpnext_api_key is not None and erpnext_api_key.strip():
		doc.erpnext_api_key = erpnext_api_key.strip()
	if erpnext_api_secret is not None and erpnext_api_secret.strip():
		doc.erpnext_api_secret = erpnext_api_secret.strip()
	if categories_json is not None:
		cats = _parse_categories(categories_json)
		doc.categories_json = json.dumps(cats)
	if budgets_json is not None:
		budgets = _parse_budgets(budgets_json)
		doc.budgets_json = json.dumps(budgets)
	if user_caps_json is not None:
		doc.user_caps_json = json.dumps(_parse_user_caps(user_caps_json))

	doc.setup_completed = 1
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_cache()

	return _build_profile_payload(frappe.session.user)


@frappe.whitelist(methods=["POST"])
def save_budgets_and_categories(
	categories_json: str | None = None,
	budgets_json: str | None = None,
	user_caps_json: str | None = None,
):
	"""Save workspace categories and/or monthly budgets."""
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		frappe.throw(_("Fi Settings is not installed."))
	doc = frappe.get_single(SETTINGS_DOCTYPE)
	if categories_json is not None:
		cats = _parse_categories(categories_json)
		doc.categories_json = json.dumps(cats)
	if budgets_json is not None:
		budgets = _parse_budgets(budgets_json)
		doc.budgets_json = json.dumps(budgets)
	if user_caps_json is not None:
		doc.user_caps_json = json.dumps(_parse_user_caps(user_caps_json))
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	frappe.clear_cache()
	return _build_profile_payload(frappe.session.user)


def _upsert_vendor_rule(
	raw_merchant: str = "",
	corrected_merchant: str = "",
	category: str = "",
	scope: str = "",
	currency: str = "",
	ocr_snippet: str = "",
	field_diffs: str = "",
) -> list[dict]:
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return []
	doc = frappe.get_single(SETTINGS_DOCTYPE)
	rules = _parse_vendor_rules(getattr(doc, "training_rules_json", None))

	clean_merch = (corrected_merchant or "").strip()
	raw_key = (raw_merchant or clean_merch or "").strip().lower()
	if not raw_key and ocr_snippet:
		first_line = next((ln.strip() for ln in ocr_snippet.splitlines() if len(ln.strip()) >= 3), "")
		raw_key = first_line[:60].lower()
	if not raw_key:
		return rules

	now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
	target_scope = "personal" if (scope or "").strip().lower() == "personal" else ("business" if (scope or "").strip().lower() == "business" else "")
	clean_cat = (category or "").strip()
	clean_cur = (currency or "").strip().upper()[:6]

	existing = next((r for r in rules if str(r.get("pattern") or "").lower() == raw_key), None)
	if existing:
		existing["count"] = cint(existing.get("count") or 1) + 1
		if clean_merch:
			existing["merchant"] = clean_merch
		if clean_cat and clean_cat != "Uncategorized":
			existing["category"] = clean_cat
		if target_scope:
			existing["scope"] = target_scope
		if clean_cur:
			existing["currency"] = clean_cur
		if ocr_snippet:
			existing["ocrSnippet"] = ocr_snippet[:240]
		if field_diffs:
			existing["fieldDiffs"] = field_diffs[:240]
		existing["updatedAt"] = now_iso
	else:
		rules.insert(
			0,
			{
				"pattern": raw_key[:80],
				"merchant": clean_merch or raw_merchant.strip(),
				"category": clean_cat or "Uncategorized",
				"scope": target_scope or "business",
				"currency": clean_cur or "ZMW",
				"ocrSnippet": (ocr_snippet or "")[:240],
				"fieldDiffs": (field_diffs or "")[:240],
				"count": 1,
				"updatedAt": now_iso,
			},
		)

	rules.sort(key=lambda r: (str(r.get("updatedAt") or ""), cint(r.get("count") or 1)), reverse=True)
	rules = rules[:250]
	doc.training_rules_json = json.dumps(rules)
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return rules


@frappe.whitelist(methods=["POST"])
def record_correction(
	raw_merchant: str = "",
	corrected_merchant: str = "",
	category: str = "",
	scope: str = "",
	currency: str = "",
	ocr_snippet: str = "",
	field_diffs: str = "",
	receipt_id: str = "",
):
	"""Store a user correction as training data for on-device rules, Server AI, and MCP prompts."""
	rules = _upsert_vendor_rule(
		raw_merchant=raw_merchant,
		corrected_merchant=corrected_merchant,
		category=category,
		scope=scope,
		currency=currency,
		ocr_snippet=ocr_snippet,
		field_diffs=field_diffs,
	)
	if receipt_id:
		existing = frappe.db.get_value(DOCTYPE, {"client_id": str(receipt_id).upper()})
		if existing:
			frappe.db.set_value(DOCTYPE, existing, "user_corrected", 1)
			frappe.db.commit()
	return {"saved": True, "vendor_rules": rules[:200]}


@frappe.whitelist(methods=["GET", "POST"])
def price_comparison(query: str | None = None, currency: str | None = None, limit: int = 100):
	"""Aggregate unit prices across accessible receipts for price comparison."""
	filters: dict = {}
	if currency and currency.strip() and currency.strip().upper() != "ALL":
		filters["currency"] = currency.strip().upper()
	can_view_all = _can_access_all_team_receipts(frappe.session.user, for_write=False)
	if not can_view_all:
		filters["owner"] = frappe.session.user

	names = frappe.get_all(
		DOCTYPE,
		filters=filters,
		pluck="name",
		order_by="transaction_date desc, creation desc",
		limit_page_length=min(cint(limit) or 100, 300),
	)
	needle = (query or "").strip().lower()
	grouped: dict[tuple[str, str], dict] = {}

	for name in names:
		doc = frappe.get_doc(DOCTYPE, name)
		cur = (doc.currency or "ZMW").strip().upper()
		merch = (doc.merchant or "").strip() or doc.name
		tx_date = str(doc.transaction_date or doc.creation)[:10]
		for row in (doc.items or []):
			desc = (row.description or "").strip()
			if not desc:
				continue
			qty = flt(row.quantity) or 1.0
			unit_price = flt(row.unit_price) or (flt(row.amount) / qty if qty else 0.0)
			if unit_price <= 0:
				continue
			norm = " ".join(desc.lower().split())
			if needle and needle not in norm and needle not in merch.lower():
				continue
			key = (norm, cur)
			entry = grouped.setdefault(
				key,
				{"displayName": desc, "normalizedName": norm, "currency": cur, "observations": []},
			)
			entry["observations"].append(
				{
					"merchant": merch,
					"unitPrice": round(unit_price, 2),
					"quantity": round(qty, 2),
					"currency": cur,
					"date": tx_date,
					"receiptName": doc.name,
				}
			)

	results = []
	for entry in grouped.values():
		obs = sorted(entry["observations"], key=lambda o: o["date"], reverse=True)
		prices = [o["unitPrice"] for o in obs]
		lowest_obs = min(obs, key=lambda o: o["unitPrice"])
		latest_obs = obs[0]
		results.append(
			{
				"normalizedName": entry["normalizedName"],
				"displayName": entry["displayName"],
				"currency": entry["currency"],
				"lowestUnitPrice": lowest_obs["unitPrice"],
				"lowestMerchant": lowest_obs["merchant"],
				"highestUnitPrice": max(prices),
				"latestUnitPrice": latest_obs["unitPrice"],
				"latestMerchant": latest_obs["merchant"],
				"averageUnitPrice": round(sum(prices) / len(prices), 2),
				"observationCount": len(obs),
				"observations": obs[:10],
			}
		)

	results.sort(key=lambda r: (r["observationCount"], r["displayName"]), reverse=True)
	return results[:100]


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
	if (doc.merchant or "").strip() and flt(doc.total) > 0 and doc.status in {"Captured", "Ready for AI"}:
		try:
			_cfg = frappe.get_single(SETTINGS_DOCTYPE)
			_ai_mode = (getattr(_cfg, "ai_mode", None) or "shared_mcp").strip().lower()
			_has_key = bool((getattr(_cfg, "ai_api_key", None) or "").strip())
		except Exception:
			_ai_mode, _has_key = "shared_mcp", False
		if (
			data.get("userCorrected")
			or flt(data.get("confidenceScore")) >= 0.70
			or _ai_mode != "server_api"
			or not _has_key
		):
			doc.status = "Extracted"
	if device:
		doc.device = device[:140]

	if existing:
		doc.save(ignore_permissions=_can_access_all_team_receipts(frappe.session.user, for_write=True))
	else:
		doc.insert()

	if data.get("userCorrected") and (data.get("merchant") or "").strip():
		try:
			_upsert_vendor_rule(
				raw_merchant=str(data.get("merchant") or ""),
				corrected_merchant=str(data.get("merchant") or ""),
				category=str(data.get("category") or ""),
				scope=str(data.get("scope") or ""),
				currency=str(data.get("currency") or ""),
				ocr_snippet=str(data.get("ocrText") or "")[:240],
			)
		except Exception:
			pass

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


@frappe.whitelist(methods=["POST"])
def merge_vendors(source_merchants_json: str, target_merchant: str):
	"""Normalize matching Fi Receipt merchant names to target_merchant and save VendorRule entries."""
	target = (target_merchant or "").strip()
	if not target:
		frappe.throw(_("target_merchant is required."))
	try:
		sources = json.loads(source_merchants_json) if isinstance(source_merchants_json, str) else source_merchants_json
	except Exception:
		sources = []
	if not isinstance(sources, list):
		sources = []
	norm_sources = {" ".join(str(s).lower().split()) for s in sources if str(s).strip()}
	if not norm_sources:
		return {"updated": 0, "target": target}

	can_all = _can_access_all_team_receipts(frappe.session.user, for_write=True)
	filters = {} if can_all else {"owner": frappe.session.user}
	rows = frappe.get_all(DOCTYPE, filters=filters, fields=["name", "merchant", "category", "scope", "currency"], limit_page_length=1000)
	updated = 0
	for row in rows:
		norm_m = " ".join((row.merchant or "").lower().split())
		if norm_m in norm_sources and (row.merchant or "").strip() != target:
			frappe.db.set_value(DOCTYPE, row.name, "merchant", target, update_modified=False)
			updated += 1
	for src in norm_sources:
		try:
			_upsert_vendor_rule(raw_merchant=src, corrected_merchant=target)
		except Exception:
			pass
	if updated:
		frappe.db.commit()
	return {"updated": updated, "target": target}


@frappe.whitelist(methods=["POST"])
def reconcile_ready_receipts():
	"""Promote existing Ready for AI receipts that already have merchant + total > 0 to Extracted."""
	roles = set(frappe.get_roles())
	if "System Manager" not in roles and frappe.session.user != "Administrator":
		frappe.throw(_("Only System Managers can reconcile receipts."), frappe.PermissionError)
	rows = frappe.get_all(
		DOCTYPE,
		filters={"status": ["in", ["Captured", "Ready for AI"]]},
		fields=["name", "merchant", "total"],
		limit_page_length=500,
	)
	updated = []
	for row in rows:
		if (row.merchant or "").strip() and flt(row.total) > 0:
			frappe.db.set_value(DOCTYPE, row.name, "status", "Extracted", update_modified=False)
			updated.append(row.name)
	if updated:
		frappe.db.commit()
	return {"updated": updated, "count": len(updated)}


@frappe.whitelist(methods=["POST", "GET"])
def check_duplicate(
	image_sha256: str = "",
	sha256: str = "",
	merchant: str = "",
	transaction_date: str = "",
	total: float = 0.0,
):
	"""Check whether a candidate receipt matches an existing one by SHA-256 or merchant+date+total (±1%)."""
	digest = (image_sha256 or sha256 or "").strip().lower()
	can_view_all = _can_access_all_team_receipts(frappe.session.user, for_write=False)
	owner_filter = {} if can_view_all else {"owner": frappe.session.user}

	if digest:
		existing_name = frappe.db.get_value(DOCTYPE, {**owner_filter, "sha256": digest}, "name")
		if existing_name:
			doc = frappe.get_doc(DOCTYPE, existing_name)
			return {"is_duplicate": True, "reason": "image_sha256", "existing": to_record(doc)}

	norm_merchant = " ".join((merchant or "").lower().split())
	tx_day = str(transaction_date or "").strip()[:10]
	target_total = flt(total)
	if norm_merchant and tx_day and target_total > 0:
		candidates = frappe.get_all(
			DOCTYPE,
			filters={**owner_filter, "transaction_date": tx_day},
			fields=["name", "merchant", "total"],
			limit_page_length=100,
		)
		tolerance = max(0.01, target_total * 0.01)
		for row in candidates:
			row_merchant = " ".join((row.merchant or "").lower().split())
			if row_merchant == norm_merchant and abs(flt(row.total) - target_total) <= tolerance:
				doc = frappe.get_doc(DOCTYPE, row.name)
				return {"is_duplicate": True, "reason": "merchant_date_total", "existing": to_record(doc)}

	return {"is_duplicate": False, "reason": "", "existing": None}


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
# Business reports: sums of a day, week or month from a till such as Mii POS.
# They are kept apart from receipts, because every receipt counts as spending.
# ---------------------------------------------------------------------------

REPORT_DOCTYPE = "Fi Business Report"
REPORT_AMOUNTS = {
	"charged": "charged",
	"taxAmount": "tax_amount",
	"sales": "sales",
	"salesWithoutCost": "sales_without_cost",
	"costOfGoods": "cost_of_goods",
	"grossProfit": "gross_profit",
	"expenses": "expenses",
	"stockLosses": "stock_losses",
	"leftAfterExpenses": "left_after_expenses",
	"received": "received",
	"owed": "owed",
	"stockValue": "stock_value",
	"cashDifference": "cash_difference",
}


def _report_record(doc) -> dict:
	return {
		"id": doc.client_id,
		"name": doc.name,
		"business": doc.business,
		"period": doc.period.lower(),
		"fromDate": str(doc.from_date),
		"toDate": str(doc.to_date),
		"currency": doc.currency,
		"source": doc.source,
		"itemsWithoutCost": cint(doc.items_without_cost),
		**{key: flt(doc.get(field)) for key, field in REPORT_AMOUNTS.items()},
	}


@frappe.whitelist(methods=["POST"])
def save_business_report(payload: dict | str):
	"""Create a report, or replace the one with the same `id`, so that sending it again never makes a second one."""
	data = _as_dict(payload)
	client_id = str(data.get("id") or "").strip().upper()
	period = str(data.get("period") or "").strip().capitalize()
	if not client_id or len(client_id) > 140:
		frappe.throw(_("A report needs an id"))
	if period not in {"Day", "Week", "Month"} or not data.get("fromDate") or not data.get("toDate"):
		frappe.throw(_("A report needs its period, fromDate and toDate"))

	existing = frappe.db.get_value(REPORT_DOCTYPE, {"client_id": client_id})
	doc = frappe.get_doc(REPORT_DOCTYPE, existing) if existing else frappe.new_doc(REPORT_DOCTYPE)
	if not existing:
		doc.client_id = client_id
	doc.update(
		{
			"business": str(data.get("business") or "").strip()[:140] or "Business",
			"period": period,
			"from_date": getdate(str(data["fromDate"])[:10]),
			"to_date": getdate(str(data["toDate"])[:10]),
			"currency": str(data.get("currency") or "ZMW").strip().upper()[:3],
			"source": str(data.get("source") or "")[:140],
			"items_without_cost": cint(data.get("itemsWithoutCost")),
			**{field: flt(data.get(key)) for key, field in REPORT_AMOUNTS.items()},
		}
	)
	# Both check that this user may: only the owner and System Managers can change a report.
	doc.save() if existing else doc.insert()
	return _report_record(doc)


@frappe.whitelist(methods=["GET", "POST"])
def list_business_reports(period: str | None = None, limit: int = 100):
	"""The reports this user may see, the latest first."""
	filters = {"period": period.strip().capitalize()} if period else {}
	names = frappe.get_list(
		REPORT_DOCTYPE, filters=filters, order_by="from_date desc", limit_page_length=min(max(cint(limit), 1), 500), pluck="name"
	)
	return [_report_record(frappe.get_doc(REPORT_DOCTYPE, name)) for name in names]


@frappe.whitelist(methods=["POST"])
def delete_business_report(client_id: str):
	"""Delete a report that this user may delete."""
	name = frappe.db.get_value(REPORT_DOCTYPE, {"client_id": (client_id or "").strip().upper()})
	if not name:
		frappe.throw(_("Fi Business Report not found"), frappe.DoesNotExistError)
	frappe.delete_doc(REPORT_DOCTYPE, name)
	return {"deleted": True, "name": name}


def _normalize_external_url(raw: str | None) -> str:
	url = (raw or "").strip().rstrip("/")
	if url and not url.startswith(("http://", "https://")):
		url = f"https://{url}"
	return url


def _remote_erpnext_request(url: str, api_key: str, api_secret: str, method: str = "GET", payload: dict | None = None) -> dict:
	import urllib.error
	import urllib.request

	headers = {
		"Accept": "application/json",
		"Authorization": f"token {api_key}:{api_secret}",
	}
	data = None
	if payload is not None:
		headers["Content-Type"] = "application/json; charset=utf-8"
		data = json.dumps(payload).encode("utf-8")
	req = urllib.request.Request(url, data=data, headers=headers, method=method)
	try:
		with urllib.request.urlopen(req, timeout=10) as resp:
			raw = resp.read().decode("utf-8") or "{}"
			return json.loads(raw)
	except urllib.error.HTTPError as err:
		body = err.read().decode("utf-8", errors="ignore")[:300]
		frappe.throw(_("ERPNext site error ({0}): {1}").format(err.code, body or err.reason))
	except Exception as exc:
		frappe.throw(_("Could not reach ERPNext site: {0}").format(str(exc)))


@frappe.whitelist(methods=["POST"])
def test_erpnext_connection():
	"""Verify connectivity to the Admin-configured external ERPNext site."""
	if "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only System Managers can test ERPNext connections."), frappe.PermissionError)
	settings_doc = frappe.get_single(SETTINGS_DOCTYPE)
	erp_url = _normalize_external_url(getattr(settings_doc, "erpnext_url", None))
	erp_key = (getattr(settings_doc, "erpnext_api_key", None) or "").strip()
	erp_secret = get_decrypted_password(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "erpnext_api_secret", raise_exception=False) or ""
	if not erp_url or not erp_key or not erp_secret:
		frappe.throw(_("Save ERPNext URL, API Key, and API Secret first."))
	res = _remote_erpnext_request(f"{erp_url}/api/method/frappe.auth.get_logged_user", erp_key, erp_secret, method="GET")
	return {"ok": True, "erpnext_url": erp_url, "user": res.get("message") or ""}


@frappe.whitelist(methods=["POST"])
def set_approval_status(
	name: str | None = None,
	client_id: str | None = None,
	approval_status: str = "approved",
	names_json: str | None = None,
):
	"""Approve, reimburse, reject, or reset one or more receipts (Admin / Accounts Manager only)."""
	roles = set(frappe.get_roles())
	if "System Manager" not in roles and "Accounts Manager" not in roles:
		frappe.throw(_("Only Admins or Accounts Managers can approve receipts."), frappe.PermissionError)

	key = (approval_status or "approved").strip().lower()
	label = APPROVAL_TO_LABEL.get(key)
	if not label:
		frappe.throw(_("Invalid approval_status: {0}").format(approval_status))

	targets: list[str] = []
	if names_json:
		try:
			parsed = json.loads(names_json)
			if isinstance(parsed, list):
				targets.extend(str(x).strip() for x in parsed if str(x).strip())
		except Exception:
			pass
	if name or client_id:
		d = _get_doc(name, client_id)
		targets.append(d.name)
	if not targets:
		frappe.throw(_("No receipts specified."))

	updated_records = []
	now_dt = datetime.now(UTC).replace(tzinfo=None)
	for t in dict.fromkeys(targets):
		if not frappe.db.exists(DOCTYPE, t):
			continue
		doc = frappe.get_doc(DOCTYPE, t)
		doc.approval_status = label
		if key in {"approved", "reimbursed"}:
			doc.approved_by = frappe.session.user
			doc.approved_at = now_dt
		elif key == "pending_review":
			doc.approved_by = None
			doc.approved_at = None
		doc.save(ignore_permissions=True)
		updated_records.append(to_record(doc))

	frappe.db.commit()
	return {"updated": len(updated_records), "approvalStatus": key, "receipts": updated_records}


@frappe.whitelist(methods=["GET", "POST"])
def reimbursement_summary(
	from_date: str = "",
	to_date: str = "",
	currency: str = "",
	approval_status: str = "",
):
	"""Aggregate per-user pending / approved / reimbursed totals against monthly user caps."""
	filters: dict = {}
	if not _can_access_all_team_receipts(frappe.session.user, for_write=False):
		filters["owner"] = frappe.session.user
	if currency and currency.upper() != "ALL":
		filters["currency"] = currency.strip().upper()
	if approval_status and approval_status.lower() != "all":
		mapped = APPROVAL_TO_LABEL.get(approval_status.strip().lower())
		if mapped:
			filters["approval_status"] = mapped

	caps = _get_fi_settings_dict().get("user_caps") or {}
	names = frappe.get_all(DOCTYPE, filters=filters, pluck="name", limit_page_length=500)
	buckets: dict[tuple[str, str], dict] = {}
	for n in names:
		doc = frappe.get_doc(DOCTYPE, n)
		tx = str(doc.transaction_date or doc.creation)[:10]
		if from_date and tx < from_date[:10]:
			continue
		if to_date and tx > to_date[:10]:
			continue
		owner = (doc.owner or "").strip().lower()
		cur = (doc.currency or "ZMW").upper()
		key = (owner, cur)
		entry = buckets.setdefault(
			key,
			{
				"user": owner,
				"fullName": frappe.db.get_value("User", doc.owner, "full_name") or doc.owner,
				"currency": cur,
				"pendingTotal": 0.0,
				"approvedTotal": 0.0,
				"reimbursedTotal": 0.0,
				"monthlyCap": flt(caps.get(owner) or 0.0),
			},
		)
		amt = flt(doc.total)
		st = LABEL_TO_APPROVAL.get(getattr(doc, "approval_status", "Pending Review") or "Pending Review", "pending_review")
		if st == "approved":
			entry["approvedTotal"] = round(entry["approvedTotal"] + amt, 2)
		elif st == "reimbursed":
			entry["reimbursedTotal"] = round(entry["reimbursedTotal"] + amt, 2)
		elif st == "pending_review":
			entry["pendingTotal"] = round(entry["pendingTotal"] + amt, 2)

	rows = []
	for e in buckets.values():
		claimed = round(e["pendingTotal"] + e["approvedTotal"] + e["reimbursedTotal"], 2)
		e["totalClaimed"] = claimed
		e["isOverCap"] = bool(e["monthlyCap"] > 0 and claimed > e["monthlyCap"])
		rows.append(e)
	rows.sort(key=lambda r: (r["currency"], -r["totalClaimed"]))

	import csv
	import io
	buf = io.StringIO()
	w = csv.writer(buf)
	w.writerow(["user", "full_name", "currency", "pending_total", "approved_total", "reimbursed_total", "monthly_cap", "over_cap"])
	for r in rows:
		w.writerow([
			r["user"], r["fullName"], r["currency"],
			f"{r['pendingTotal']:.2f}", f"{r['approvedTotal']:.2f}", f"{r['reimbursedTotal']:.2f}",
			f"{r['monthlyCap']:.2f}" if r["monthlyCap"] > 0 else "",
			"yes" if r["isOverCap"] else "no",
		])
	return {"rows": rows, "csv": buf.getvalue()}


@frappe.whitelist(methods=["POST"])
def promote_receipt(
	name: str | None = None,
	client_id: str | None = None,
	target_doctype: str = "Purchase Invoice",
	company: str | None = None,
	employee: str | None = None,
):
	"""Promote a verified Fi Receipt to: (1) configured remote ERPNext site, (2) local ERPNext DocType, or (3) ERPNext Data Import CSV bundle."""
	target = (target_doctype or "Purchase Invoice").strip()
	if target not in {"Purchase Invoice", "Expense Claim"}:
		frappe.throw(_("target_doctype must be 'Purchase Invoice' or 'Expense Claim'."))

	doc = _get_doc(name, client_id)
	can_write_all = _can_access_all_team_receipts(frappe.session.user, for_write=True)
	if doc.owner != frappe.session.user and not can_write_all:
		doc.check_permission("write")

	if doc.linked_doctype and doc.linked_name:
		return {
			"promoted": True,
			"already_promoted": True,
			"linkedDoctype": doc.linked_doctype,
			"linkedName": doc.linked_name,
			"receipt": to_record(doc),
		}

	settings_doc = frappe.get_single(SETTINGS_DOCTYPE) if frappe.db.exists("DocType", SETTINGS_DOCTYPE) else None
	erp_url = _normalize_external_url(getattr(settings_doc, "erpnext_url", None)) if settings_doc else ""
	erp_key = (getattr(settings_doc, "erpnext_api_key", None) or "").strip() if settings_doc else ""
	erp_secret = (
		get_decrypted_password(SETTINGS_DOCTYPE, SETTINGS_DOCTYPE, "erpnext_api_secret", raise_exception=False) or ""
		if settings_doc
		else ""
	)
	resolved_company = (
		company
		or (getattr(settings_doc, "erpnext_company", None) or "").strip()
		or (getattr(settings_doc, "company_name", None) or "").strip()
		or frappe.db.get_default("company")
	)

	# Priority 1: External Admin-configured ERPNext site
	if erp_url and erp_key and erp_secret:
		encoded_target = urllib.parse.quote(target, safe="")
		if target == "Purchase Invoice":
			pi_items = [
				{
					"item_name": row.description or doc.category or "Expense",
					"qty": flt(row.quantity) or 1.0,
					"rate": flt(row.unit_price) or flt(row.amount),
				}
				for row in (doc.items or [])
				if flt(row.amount) > 0
			] or [
				{
					"item_name": f"{doc.merchant or 'Expense'} ({doc.category or 'Uncategorized'})",
					"qty": 1.0,
					"rate": flt(doc.total),
				}
			]
			payload = {
				"supplier": (doc.merchant or "Unknown Supplier").strip(),
				"company": resolved_company,
				"posting_date": str(doc.transaction_date or getdate())[:10],
				"bill_no": doc.name,
				"currency": (doc.currency or "ZMW").upper(),
				"items": pi_items,
			}
		else:
			payload = {
				"employee": employee or doc.owner,
				"company": resolved_company,
				"posting_date": str(doc.transaction_date or getdate())[:10],
				"expenses": [
					{
						"expense_date": str(doc.transaction_date or getdate())[:10],
						"expense_type": doc.category or "Uncategorized",
						"description": f"{doc.merchant or 'Expense'} ({doc.name})",
						"amount": flt(doc.total),
						"sanctioned_amount": flt(doc.total),
					}
				],
			}
		res = _remote_erpnext_request(f"{erp_url}/api/resource/{encoded_target}", erp_key, erp_secret, method="POST", payload=payload)
		remote_name = (res.get("data") or {}).get("name") or doc.name
		doc.db_set("linked_doctype", target)
		doc.db_set("linked_name", remote_name)
		doc.db_set("status", "Synced")
		return {
			"promoted": True,
			"mode": "remote_erpnext",
			"erpnextUrl": erp_url,
			"linkedDoctype": target,
			"linkedName": remote_name,
			"receipt": to_record(doc.reload() or doc),
		}

	# Priority 2: Local ERPNext/HRMS on the same bench
	if frappe.db.exists("DocType", target):
		if target == "Purchase Invoice":
			supplier_name = (doc.merchant or "Unknown Supplier").strip()
			if not frappe.db.exists("Supplier", supplier_name):
				sup = frappe.get_doc({"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": "All Supplier Groups"})
				sup.insert(ignore_permissions=True)
				supplier_name = sup.name
			pi_items = []
			for row in (doc.items or []):
				if flt(row.amount) > 0:
					pi_items.append({
						"item_name": row.description or doc.category or "Expense",
						"qty": flt(row.quantity) or 1.0,
						"rate": flt(row.unit_price) or flt(row.amount),
					})
			if not pi_items:
				pi_items.append({
					"item_name": f"{doc.merchant or 'Expense'} ({doc.category or 'Uncategorized'})",
					"qty": 1.0,
					"rate": flt(doc.total),
				})
			pi = frappe.get_doc({
				"doctype": "Purchase Invoice",
				"supplier": supplier_name,
				"company": resolved_company,
				"posting_date": str(doc.transaction_date or getdate())[:10],
				"bill_no": doc.name,
				"currency": (doc.currency or "ZMW").upper(),
				"items": pi_items,
			})
			pi.insert(ignore_permissions=True)
			doc.db_set("linked_doctype", "Purchase Invoice")
			doc.db_set("linked_name", pi.name)
			doc.db_set("status", "Synced")
			return {
				"promoted": True,
				"mode": "erpnext_doc",
				"linkedDoctype": "Purchase Invoice",
				"linkedName": pi.name,
				"receipt": to_record(doc.reload() or doc),
			}
		else:
			emp_name = employee or frappe.db.get_value("Employee", {"user_id": doc.owner}, "name")
			if not emp_name:
				frappe.throw(_("No Employee record linked to {0}. Specify employee or export the CSV bundle.").format(doc.owner))
			ec = frappe.get_doc({
				"doctype": "Expense Claim",
				"employee": emp_name,
				"company": resolved_company,
				"posting_date": str(doc.transaction_date or getdate())[:10],
				"expenses": [{
					"expense_date": str(doc.transaction_date or getdate())[:10],
					"expense_type": doc.category or "Uncategorized",
					"description": f"{doc.merchant or 'Expense'} ({doc.name})",
					"amount": flt(doc.total),
					"sanctioned_amount": flt(doc.total),
				}],
			})
			ec.insert(ignore_permissions=True)
			doc.db_set("linked_doctype", "Expense Claim")
			doc.db_set("linked_name", ec.name)
			doc.db_set("status", "Synced")
			return {
				"promoted": True,
				"mode": "erpnext_doc",
				"linkedDoctype": "Expense Claim",
				"linkedName": ec.name,
				"receipt": to_record(doc.reload() or doc),
			}

	csv_text = _build_accounting_csv([doc], target)
	return {
		"promoted": False,
		"erpnext_installed": False,
		"targetDoctype": target,
		"csv": csv_text,
		"accountingBundle": _accounting_row(doc, target),
		"message": f"ERPNext/HRMS is not installed on this site — ready-to-import {target} CSV bundle generated.",
	}


@frappe.whitelist(methods=["GET", "POST"])
def export_accounting_bundle(
	target_doctype: str = "Purchase Invoice",
	scope: str = "business",
	currency: str = "",
	from_date: str = "",
	to_date: str = "",
):
	"""Export matching Fi Receipts as an ERPNext Data Import-ready CSV bundle."""
	target = (target_doctype or "Purchase Invoice").strip()
	if target not in {"Purchase Invoice", "Expense Claim"}:
		target = "Purchase Invoice"

	filters: dict = {}
	if scope and scope != "all":
		filters["scope"] = "Personal" if scope == "personal" else "Business"
	if currency and currency.upper() != "ALL":
		filters["currency"] = currency.strip().upper()
	if not _can_access_all_team_receipts(frappe.session.user, for_write=False):
		filters["owner"] = frappe.session.user

	names = frappe.get_all(DOCTYPE, filters=filters, pluck="name", order_by="transaction_date desc", limit_page_length=500)
	docs = []
	for n in names:
		d = frappe.get_doc(DOCTYPE, n)
		tx = str(d.transaction_date or d.creation)[:10]
		if from_date and tx < from_date[:10]:
			continue
		if to_date and tx > to_date[:10]:
			continue
		docs.append(d)

	return {
		"targetDoctype": target,
		"count": len(docs),
		"csv": _build_accounting_csv(docs, target),
		"rows": [_accounting_row(d, target) for d in docs],
	}


def _accounting_row(doc, target: str) -> dict:
	tx_day = str(doc.transaction_date or doc.creation)[:10]
	cur = (doc.currency or "ZMW").upper()
	if target == "Expense Claim":
		return {
			"fi_receipt": doc.name,
			"posting_date": tx_day,
			"expense_type": doc.category or "Uncategorized",
			"description": f"{doc.merchant or 'Expense'} ({doc.category or 'Uncategorized'})",
			"amount": round(flt(doc.total), 2),
			"currency": cur,
			"sanctioned_amount": round(flt(doc.total), 2),
			"merchant": doc.merchant or "",
		}
	return {
		"fi_receipt": doc.name,
		"supplier": doc.merchant or "Unknown Supplier",
		"posting_date": tx_day,
		"bill_no": doc.name,
		"currency": cur,
		"expense_category": doc.category or "Uncategorized",
		"tax_id": getattr(doc, "tax_id", None) or "",
		"tax_amount": round(flt(doc.tax_amount), 2),
		"grand_total": round(flt(doc.total), 2),
		"scope": "personal" if doc.scope == "Personal" else "business",
	}


def _build_accounting_csv(docs: list, target: str) -> str:
	import csv
	import io

	buf = io.StringIO()
	w = csv.writer(buf)
	if target == "Expense Claim":
		cols = ["fi_receipt", "posting_date", "expense_type", "description", "amount", "currency", "sanctioned_amount", "merchant"]
	else:
		cols = ["fi_receipt", "supplier", "posting_date", "bill_no", "currency", "expense_category", "tax_id", "tax_amount", "grand_total", "scope"]
	w.writerow(cols)
	for d in docs:
		row = _accounting_row(d, target)
		w.writerow([row[c] for c in cols])
	return buf.getvalue()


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
		("taxId", "tax_id"),
	):
		if key in data and data[key] is not None:
			doc.set(field, data[key])

	for key, field in (("subtotal", "subtotal"), ("taxAmount", "tax_amount"), ("total", "total")):
		if key in data:
			doc.set(field, None if data[key] is None else flt(data[key]))

	if data.get("transactionDate"):
		doc.transaction_date = getdate(str(data["transactionDate"])[:10])

	if "isHandwritten" in data:
		doc.is_handwritten = 1 if data.get("isHandwritten") else 0
	if "confidenceScore" in data and data.get("confidenceScore") is not None:
		doc.confidence_score = flt(data.get("confidenceScore"))
	if "uncertainFields" in data and isinstance(data.get("uncertainFields"), list):
		doc.uncertain_fields = json.dumps([str(x) for x in data.get("uncertainFields") if x])
	if "userCorrected" in data:
		doc.user_corrected = 1 if data.get("userCorrected") else 0
	if "splits" in data and isinstance(data.get("splits"), list):
		doc.splits_json = json.dumps(data.get("splits"))
	if "approvalStatus" in data and data.get("approvalStatus"):
		mapped_ap = APPROVAL_TO_LABEL.get(str(data["approvalStatus"]).strip().lower())
		if mapped_ap and _can_access_all_team_receipts(frappe.session.user, for_write=True):
			doc.approval_status = mapped_ap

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
	computed_sha = hashlib.sha256(content).hexdigest()
	if not doc.sha256:
		doc.db_set("sha256", computed_sha)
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
	uncertain_list: list[str] = []
	raw_uncertain = getattr(doc, "uncertain_fields", None)
	if raw_uncertain:
		try:
			parsed_u = json.loads(raw_uncertain)
			if isinstance(parsed_u, list):
				uncertain_list = [str(x) for x in parsed_u if x]
		except Exception:
			uncertain_list = []
	conf_val = getattr(doc, "confidence_score", None)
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
		"taxId": getattr(doc, "tax_id", None) or None,
		"total": doc.total if doc.total else None,
		"category": doc.category or "Uncategorized",
		"paymentMethod": doc.payment_method or "",
		"notes": doc.notes or "",
		"ocrText": doc.ocr_text or None,
		"owner": owner or None,
		"ownerFullName": owner_full or None,
		"isHandwritten": bool(cint(getattr(doc, "is_handwritten", 0))),
		"confidenceScore": flt(conf_val) if conf_val else None,
		"uncertainFields": uncertain_list,
		"userCorrected": bool(cint(getattr(doc, "user_corrected", 0))),
		"approvalStatus": LABEL_TO_APPROVAL.get(getattr(doc, "approval_status", "Pending Review") or "Pending Review", "pending_review"),
		"approvedBy": getattr(doc, "approved_by", None) or None,
		"approvedAt": _iso(getattr(doc, "approved_at", None)) if getattr(doc, "approved_at", None) else None,
		"splits": _safe_json_loads(getattr(doc, "splits_json", None), []),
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
			"linkedDoctype": getattr(doc, "linked_doctype", None) or None,
			"linkedName": getattr(doc, "linked_name", None) or None,
		},
		"createdAt": _iso(doc.creation),
		"imageUrl": get_url(doc.image) if doc.image else None,
	}
