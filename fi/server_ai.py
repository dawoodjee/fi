"""Optional server-side AI extraction worker for Fi receipts.

When an admin sets `Fi Settings.ai_mode == 'server_api'` and configures a provider API key,
uploaded receipts are queued via `frappe.enqueue` so non-technical team members get automatic
extraction without any desktop MCP session running.
"""

from __future__ import annotations

import base64
import json
import urllib.request

import frappe
from frappe.utils.password import get_decrypted_password

CATEGORIES = [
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

PROMPT = (
	"Extract structured data from this receipt or invoice image and return ONLY a valid JSON object "
	"with keys: merchant (string), transactionDate (YYYY-MM-DD), currency (3-letter ISO code), "
	"subtotal (number or null), taxAmount (number or null), total (number or null), "
	f"category (one of: {', '.join(CATEGORIES)}), paymentMethod (string), "
	"documentType ('receipt' or 'invoice'), and lineItems (array of objects with description, quantity, unitPrice, amount). "
	"Do not wrap in markdown fences."
)


def _get_settings_and_key():
	if not frappe.db.exists("DocType", "Fi Settings"):
		return None, None
	settings = frappe.get_single("Fi Settings")
	if getattr(settings, "ai_mode", "shared_mcp") != "server_api":
		return settings, None
	api_key = get_decrypted_password("Fi Settings", "Fi Settings", "ai_api_key", raise_exception=False)
	return settings, api_key


def enqueue_if_configured(receipt_name: str) -> bool:
	try:
		settings, api_key = _get_settings_and_key()
		if not settings or not api_key:
			return False
		frappe.enqueue(
			"fi.server_ai.extract_receipt_job",
			queue="short",
			receipt_name=receipt_name,
		)
		return True
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Fi Server AI Enqueue Error")
		return False


def extract_receipt_job(receipt_name: str) -> None:
	try:
		settings, api_key = _get_settings_and_key()
		if not settings or not api_key:
			return

		doc = frappe.get_doc("Fi Receipt", receipt_name)
		if not doc.image:
			return

		file_name = frappe.db.get_value("File", {"file_url": doc.image}, "name")
		if not file_name:
			return
		content = frappe.get_doc("File", file_name).get_content()
		if isinstance(content, str):
			content = content.encode()
		image_b64 = base64.b64encode(content).decode("ascii")

		provider = (getattr(settings, "ai_provider", None) or "gemini").lower()
		model = (getattr(settings, "ai_model", None) or "").strip()

		from fi.api import _apply_record, _parse_categories, _parse_vendor_rules

		categories = _parse_categories(getattr(settings, "categories_json", None))
		vendor_rules = _parse_vendor_rules(getattr(settings, "training_rules_json", None))[:15]

		text_prompt = (
			"Extract structured data from this receipt or invoice image and return ONLY a valid JSON object "
			"with keys: merchant (string), transactionDate (YYYY-MM-DD), currency (3-letter ISO code), "
			"subtotal (number or null), taxAmount (number or null), total (number or null), "
			f"category (one of: {', '.join(categories)}), paymentMethod (string), "
			"documentType ('receipt' or 'invoice'), isHandwritten (boolean), uncertainFields (array of field names you are unsure about), "
			"and lineItems (array of objects with description, quantity, unitPrice, amount). "
			"Do not wrap in markdown fences."
		)
		if getattr(doc, "is_handwritten", 0) or getattr(doc, "image_filter", "") == "enhanced":
			text_prompt += (
				"\n\nNOTE: This document may contain handwritten text or faint pen/pencil ink. "
				"Read every digit and decimal point very carefully, double-check line-item math against the total, "
				"and list any ambiguous fields in `uncertainFields`."
			)
		if vendor_rules:
			examples = [
				f"- '{r.get('pattern')}' -> merchant='{r.get('merchant')}', category='{r.get('category')}', scope='{r.get('scope')}', currency='{r.get('currency')}'"
				for r in vendor_rules
			]
			text_prompt += "\n\nApply these learned user correction rules when matching a vendor:\n" + "\n".join(examples)
		if doc.ocr_text:
			text_prompt += f"\n\nCross-check against this on-device OCR transcript:\n{doc.ocr_text[:4000]}"

		if provider == "openai":
			raw_text = _call_openai(api_key, model or "gpt-4o-mini", text_prompt, image_b64)
		elif provider == "anthropic":
			raw_text = _call_anthropic(api_key, model or "claude-3-5-sonnet-latest", text_prompt, image_b64)
		else:
			raw_text = _call_gemini(api_key, model or "gemini-2.5-flash", text_prompt, image_b64)

		parsed = _parse_json_object(raw_text)
		if not parsed:
			frappe.log_error(raw_text[:2000], f"Fi Server AI Parse Failed ({receipt_name})")
			return

		_apply_record(doc, parsed, include_status=False, include_asset=False)
		doc.status = "Extracted"
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Fi Server AI Failed ({receipt_name})")


def _parse_json_object(raw: str) -> dict | None:
	cleaned = raw.strip()
	if cleaned.startswith("```"):
		lines = cleaned.splitlines()
		lines = [ln for ln in lines if not ln.strip().startswith("```")]
		cleaned = "\n".join(lines).strip()
	start = cleaned.find("{")
	end = cleaned.rfind("}")
	if start == -1 or end == -1 or end <= start:
		return None
	try:
		obj = json.loads(cleaned[start : end + 1])
		return obj if isinstance(obj, dict) else None
	except ValueError:
		return None


def _post_json(url: str, headers: dict[str, str], payload: dict) -> dict:
	req = urllib.request.Request(
		url,
		data=json.dumps(payload).encode("utf-8"),
		headers={"Content-Type": "application/json", **headers},
		method="POST",
	)
	with urllib.request.urlopen(req, timeout=45) as resp:
		return json.loads(resp.read().decode("utf-8"))


def _call_gemini(api_key: str, model: str, prompt: str, image_b64: str) -> str:
	url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
	payload = {
		"contents": [
			{
				"parts": [
					{"text": prompt},
					{"inline_data": {"mime_type": "image/jpeg", "data": image_b64}},
				]
			}
		],
		"generationConfig": {"responseMimeType": "application/json"},
	}
	res = _post_json(url, {}, payload)
	return res["candidates"][0]["content"]["parts"][0]["text"]


def _call_openai(api_key: str, model: str, prompt: str, image_b64: str) -> str:
	url = "https://api.openai.com/v1/chat/completions"
	payload = {
		"model": model,
		"messages": [
			{
				"role": "user",
				"content": [
					{"type": "text", "text": prompt},
					{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
				],
			}
		],
		"response_format": {"type": "json_object"},
	}
	res = _post_json(url, {"Authorization": f"Bearer {api_key}"}, payload)
	return res["choices"][0]["message"]["content"]


def _call_anthropic(api_key: str, model: str, prompt: str, image_b64: str) -> str:
	url = "https://api.anthropic.com/v1/messages"
	payload = {
		"model": model,
		"max_tokens": 1500,
		"messages": [
			{
				"role": "user",
				"content": [
					{
						"type": "image",
						"source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64},
					},
					{"type": "text", "text": prompt},
				],
			}
		],
	}
	res = _post_json(
		url,
		{"x-api-key": api_key, "anthropic-version": "2023-06-01"},
		payload,
	)
	return res["content"][0]["text"]
