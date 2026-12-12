# Jalaram Khakhra OMS: backend

FastAPI + SQLAlchemy + Alembic on Supabase Postgres. Deployed on Vercel (serverless Python).
Bill PDFs are made with Playwright (Chromium) by printing the frontend route `/invoice-pdf`.

The `whatsapp/` folder is a separate small Node service (sends bills from the shop's WhatsApp
number). It runs on Render, not Vercel; see [whatsapp/README.md](whatsapp/README.md).

Features and plans live in the frontend repo:
`docs/FEATURES.md` and `docs/ROADMAP.md`.

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.local.example .env.local                 # then fill the placeholders
alembic upgrade head                               # local database "oms-dev" only
uvicorn main:app --reload --port 8000              # add --host 0.0.0.0 to test from phones
```

## Environments

| | Development (your PC) | Production (Vercel) |
|---|---|---|
| Chosen by | `APP_ENV` unset and not on Vercel, or `APP_ENV=development` | `VERCEL` is set, or `APP_ENV=production` |
| Config from | `.env.local` (real env vars override it) | Vercel project env vars only; no file is read |
| Template | `.env.local.example` | `.env.production.example` |

`settings.py` refuses to start when the config could reach the wrong place:
- **development:** `DATABASE_URL` (and `DIRECT_DATABASE_URL`, if set) must be localhost;
  `SUPABASE_*` keys must be empty (no storage locally yet); `FRONTEND_BASE_URL`,
  `PDF_RENDER_URL` and `WA_GATEWAY_URL` must be this PC or the home network. WhatsApp is off
  by default (`WA_GATEWAY_URL` empty).
- **production:** `DATABASE_URL` and `DIRECT_DATABASE_URL` must not be localhost.

Alembic and `scripts/` import the same settings, so the same rules apply to migrations.

## File storage (`utils/storage.py`)

Routers call `upload_image`, `save_pdf`, `read_cached_pdf` (and `delete_file`). The provider
comes from `APP_ENV`, never guessed:

| | Development | Production |
|---|---|---|
| Provider | `LocalStorage`: files in `LOCAL_STORAGE_DIR` (default `uploads/`, gitignored) | `SupabaseStorage`: images in `SUPABASE_BUCKET` (public), PDFs in `SUPABASE_DOCUMENTS_BUCKET` (private; unset = same bucket, the Seoul layout) |
| Image URLs saved in the DB | `LOCAL_STORAGE_BASE_URL/<folder>/<uuid>.<ext>` (default `http://localhost:8000/uploads/...`) | Supabase public URL (unchanged) |
| Network | none (never contacts Supabase) | Supabase only |
| Missing config | n/a | uploads answer **503**, PDF cache is skipped; **never** falls back to local files |
| PDF reads | local file | authenticated download with the service role key; a private bucket is never read by public URL |
| Private bucket without `SUPABASE_SERVICE_ROLE_KEY` | n/a | refused (503); the anon key is never used for it |

Folders: `products/`, `profile-pictures/`, `qr-codes/` (public images) and `invoices/`,
`catalogue/` (generated PDFs, a cache keyed by a content fingerprint).

The PDF cache treats an empty or broken stored PDF (no `%PDF-` header or no `%%EOF` marker) as a
miss. A newly generated PDF is validated before it is stored. It replaces a broken entry but
never a valid one.

Locally the API serves only the three image folders at `/uploads/<folder>/<file>`
(`routers/local_files.py`, mounted in development only). Bills and the catalogue are never
served by URL: the app reads them through the logged-in endpoints.

Both providers enforce the same rules (`utils/storage_backends/base.py`):
- paths are exactly `<known folder>/<one safe file name>`: no `..`, slashes, backslashes,
  colons, hidden or Windows device names, and the resolved file must stay inside its folder;
- images: png / jpeg / webp only, checked by their **bytes** (not the browser's label), up to
  `MAX_UPLOAD_BYTES` (10 MB); PDFs only in `invoices/` and `catalogue/`;
- anything else (svg, html, exe, scripts) is rejected with 400.

Tests (no extra packages, Supabase mocked):

```powershell
python -m unittest discover -s tests -t . -v
```
To run Alembic against a production database from your PC, set the variables in the shell
(not in a file) with `APP_ENV=production`.

## Environment variables (real values never committed)

| Variable | Used for |
|---|---|
| `DATABASE_URL` | Running API. On serverless use the Supabase transaction pooler (`:6543`) |
| `DIRECT_DATABASE_URL` | Alembic migrations (direct connection) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT` | Keep small on serverless (1 / 0 / 10) |
| `SECRET_KEY`, `ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES` | JWT login |
| `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_BUCKET` | Images and saved PDFs |
| `FRONTEND_BASE_URL`, `OMS_PDF_TOKEN_SECRET` | PDF rendering (same secret on the frontend) |
| `WA_GATEWAY_URL`, `WA_GATEWAY_SECRET` | The `whatsapp/` service (same secret there). If empty, WhatsApp status is "not set up" and the app falls back to sharing from the phone |

## Data model

| Table | Notes |
|---|---|
| `users` | role `ADMIN` / `USER` (enums are stored by **name**) |
| `business_settings` | name, address, GST, UPI ID and QR, tax and shipping rates |
| `customers` | name, phone, address, city |
| `products` | price per kg, cost price, stock kg, minimum stock |
| `orders` | `order_status` PENDING / FULFILLED / CANCELLED, `payment_status` UNPAID / PARTIAL / PAID, `amount_paid`, invoice number |
| `order_items` | kg, price, line total, cost and profit snapshot |
| `order_payments` | one row per amount received; `amount_paid` and `payment_status` are recomputed from it |
| `inventory_transactions` | every stock change with a reason |
| `whatsapp_messages` | each bill sent from the shop number: who sent it, to which phone, ticks (`sending → sent → delivered → read` / `failed`) |
| `wa_auth` | made by the `whatsapp/` service (not Alembic): the WhatsApp login keys. RLS on |

### Migrations

```powershell
alembic upgrade head        # uses DIRECT_DATABASE_URL
alembic heads               # should print one head
```

Latest ones:
- `c3c9a7b0a9ab`: performance indexes
- `d4e5f6a7b8c9`: payments (`order_payments`, `orders.amount_paid`); merges the two
  heads; backfills PAID orders
- `e5f6a7b8c9d0`: `whatsapp_messages` (RLS on)

## API

Auth: `Authorization: Bearer <access token>`.
Roles in the list below: **admin** = owner, **login** = any user.

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/login`, `/auth/refresh`, `/auth/logout` |
| Users | `GET/POST /users/` (admin), `GET/PATCH /users/me`, `PATCH/DELETE /users/{id}`, `PATCH /users/{id}/change-password` (admin) |
| Customers | `GET/POST /customers/`, `GET /customers/{id}` (with khata: orders, billed, paid, balance due); `PATCH/DELETE` admin |
| Business | `GET /business/`; `POST/PATCH` admin |
| Products | `GET /products/`; `POST/PATCH/DELETE` admin; `POST /products/{id}/min-stock` (**no login: to fix**) |
| Inventory | `GET /inventory/summary`, `/inventory/items`; `POST /inventory/transactions` admin |
| Orders | `GET/POST /orders/`, `GET/PATCH/DELETE /orders/{id}`, `PATCH /orders/{id}/status/`, `GET /orders/{id}/invoice`, `GET /orders/{id}/invoice.pdf` |
| Payments | `POST /orders/{id}/payments` `{amount, note}`; `DELETE /orders/{id}/payments/{pid}` admin. The old `PATCH /orders/{id}/payment-status/` only accepts PAID (records the remaining balance) |
| Dashboard | `GET /dashboard/overview`; `GET /dashboard/profit-summary` admin |
| Profit | `GET /profit/summary`, `/profit/products`, `/profit/orders` (admin) |
| WhatsApp | `GET /whatsapp/status` (login; QR only for admin); `POST /whatsapp/connect`, `/pair` `{phone}`, `/logout` (admin); `POST /whatsapp/orders/{id}/send-bill` `{caption}` (login) |

`GET /orders/{id}` returns `order`, `customer`, `money` (total, paid, balance due),
`payments`, `whatsapp` (the last 10 sends) and `items`. Cost and profit are included only
for admin.

### How a bill is sent from the shop number

1. The app calls `POST /whatsapp/orders/{id}/send-bill`.
2. The backend writes a `whatsapp_messages` row (`sending`, with the sender's name).
3. It makes or reuses the PDF (`invoice_pdf_bytes`: stored in Supabase per invoice contents).
4. It calls the `whatsapp/` service `POST /send`, authenticated with the `x-gateway-secret` header.
5. The row becomes `sent` (or `failed` with the reason). Later, the service updates it to
   `delivered` / `read` as WhatsApp reports ticks.

## Known issues (fix before any public customer page)

- `POST /products/{id}/min-stock` has no auth.
- Order delete and status change are allowed for any logged-in user.
- Order and invoice numbers can collide under concurrent saves.
- There are duplicate edit-order routes.
- `create_admin.py` has a hard-coded admin name.

See `docs/ROADMAP.md` in the frontend repo.
