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
| `POST /api/method/fi.api.save_business_report` | token | `payload` with the sums of a day, week or month from a till: idempotent on `id` |
| `GET /api/method/fi.api.list_business_reports` | token | those sums, the latest first (`period` filter optional) |
| `POST /api/method/fi.api.delete_business_report` | token | deletes one by `client_id` |

`Fi Business Report` is apart from `Fi Receipt` on purpose: every receipt counts as spending, and sales are not spending. It
holds sums only, no customers and no single sales. `me` and `redeem_device_link` answer with `features`, so that a till knows
whether this Fi takes reports. Mii POS connects with the link from `create_device_link`: see its README.

Run `bench --site <site> migrate` after this update, because the DocType is new. Nothing that is there changes.

Install:

```bash
cd ~/bench-casa
./env/bin/pip install -e apps/fi
bench --site fi.bantoo.app install-app fi
```

Follows the rules for every app on this bench: see "One home for everything" in the README of the private `audience` repo.
