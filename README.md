# Fi (Frappe v16 app)

Backend for the Fi receipt capture apps (iOS / iPadOS / macOS / Android via Swift).

- `Fi Receipt` (+ `Fi Receipt Item`) — staging DocType for captured receipts & invoices.
- `fi.api.*` — mobile & MCP endpoints (token auth: `Authorization: token <api_key>:<api_secret>`).

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /api/method/fi.api.login` | guest | `usr` + `pwd` → `api_key` / `api_secret` |
| `GET /api/method/fi.api.me` | token | current user |
| `POST /api/method/fi.api.upload_receipt` | token | `payload` (ReceiptRecord JSON) + `image_base64` — idempotent on `id` |
| `GET /api/method/fi.api.list_receipts` | token | receipts as ReceiptRecord JSON (`status` filter optional) |
| `POST /api/method/fi.api.update_extraction` | token | AI/MCP writes extracted fields → `Extracted` |

Install:

```bash
cd ~/bench-casa
./env/bin/pip install -e apps/fi
bench --site fi.bantoo.app install-app fi
```

Follows the rules for every app on this bench: see "One home for everything" in the README of the private `audience` repo.
