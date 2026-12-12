# WhatsApp service (`whatsapp/`)

Lives inside the backend repo but runs as its **own service on Render**. Vercel skips this
folder (`.vercelignore`).

Sends Jalaram Khakhra bills from the **shop's own WhatsApp number**. The number is linked
once, like WhatsApp Web, and then every bill goes from it, whoever taps "Send" in the app.

Built on [Baileys](https://github.com/WhiskeySockets/Baileys) (`baileys@7.1.0`, pinned),
which connects as a linked device.

```
Phone app ──> OMS backend (Vercel) ──x-gateway-secret──> whatsapp/ (Render, always on) ──> WhatsApp
                    │                                           │
                    └──────────── Supabase Postgres ────────────┘
                     whatsapp_messages (log, ticks)   wa_auth (WhatsApp login keys)
```

**Why it is a separate service:** WhatsApp needs a connection that stays open all the time.
On Vercel, code only runs while it is answering a request and is then frozen, so a
keep-alive ping can't hold the connection. This service must run on an always-on host.

## Routes

Every route except `/health` needs the header `x-gateway-secret: <WA_GATEWAY_SECRET>`.
Only the backend calls these routes.

| Route | Does |
|---|---|
| `GET /health` | `{ok, state}`, for keep-alive pings (no secret) |
| `GET /status` | `{state, qr, me}`, where state is `idle`, `connecting`, `qr`, `connected` or `logged_out` |
| `POST /connect` | Starts linking; a QR (data URL) appears in `/status` |
| `POST /pair` `{phone}` | 8-letter code instead of a QR (for when the QR is on the same phone) |
| `POST /logout` | Unlinks and deletes the stored keys |
| `POST /send` `{phone, pdf_base64, file_name, caption}` | Sends the PDF. Returns `{message_id, to}`. 404 if the number is not on WhatsApp |

Phone numbers: 10 digits get `91` added; spaces, `+` and a leading `0` are removed.

## Run locally

```bash
npm install
cp .env.local.example .env.local   # local PostgreSQL only; fill the placeholders
npm run dev                        # loads .env.local; http://localhost:8100
```

`src/env.js` runs first and refuses to start unless `DATABASE_URL` is this PC's PostgreSQL
(development), or refuses localhost on Render (production; Render sets `RENDER=true`).
`npm start` (production) loads no file: Render injects the variables
(see `.env.production.example`).

**Never run this service against the live database from your PC, and never scan with the shop
phone locally.** Two copies on the same `wa_auth` knock each other offline and can lose the
WhatsApp login. Use a separate test WhatsApp account.

In the backend `.env.local`, set `WA_GATEWAY_URL=http://localhost:8100` and the **same**
`WA_GATEWAY_SECRET` (both are empty by default, so WhatsApp is off locally).
Then open the app → Settings → Shop WhatsApp → Connect.

| Variable | |
|---|---|
| `APP_ENV` | `development` (local) or `production`; defaults to production on Render |
| `DATABASE_URL` | Local: `postgresql://postgres:<LOCAL_PASSWORD>@localhost:5432/oms-dev`. Render: the Supabase session pooler |
| `WA_GATEWAY_SECRET` | 24+ random characters, the same value as the backend. Generate one with `node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"` |
| `PORT` | Default 8100 (Render sets this itself) |
| `LOG_LEVEL` | `warn` by default |
| `KEEP_ALIVE_URL` | Only off Render: its own public URL for the self-ping (Render uses `RENDER_EXTERNAL_URL`) |

On first start it creates the `wa_auth` table, with row level security on, so Supabase's
public REST API can't read the WhatsApp keys.

## Deploy on Render (free)

1. Render → **New → Web Service** → connect GitHub → pick `jalaram-khakhra-oms-be`.
2. Settings:
   - **Root Directory: `whatsapp`**, Branch `main`
   - Runtime **Node**, build `npm ci`, start `npm start`, plan **Free**,
     region **Singapore** (closest to India)
   - Environment: `DATABASE_URL`, `WA_GATEWAY_SECRET`.
3. Copy the service URL, for example `https://oms-whatsapp.onrender.com`.
4. In the backend's Vercel project, set `WA_GATEWAY_URL` to that URL and `WA_GATEWAY_SECRET`,
   then redeploy.
5. **Keeps itself awake:** Render's free plan sleeps a service after 15 minutes without
   traffic. The service calls its own public `/health` every ~10 minutes (Render provides
   `RENDER_EXTERNAL_URL` automatically), so nothing else is needed. One service running all
   month (about 720 hours) fits Render's 750 free hours. On another host, set `KEEP_ALIVE_URL`.
6. App → Settings → Shop WhatsApp → Connect, and scan with the shop phone.

After a restart or redeploy, the service reconnects by itself using the keys in `wa_auth`;
no new scan is needed. A new scan is only needed if someone logs it out from the phone
(Linked devices → Log out).

## Using it safely

This is not WhatsApp's official API. WhatsApp can block numbers that behave like spam bots.
To stay safe:

- Send only bills, to real customers, **one at a time**, when someone taps Send.
- No bulk messages, broadcasts or messages to people who never contacted the shop.
- Keep the shop phone online with WhatsApp installed; a linked device stops working if the
  phone stays offline for about 14 days.
- `markOnlineOnConnect` is off, so the phone keeps getting notifications.

If the number ever gets blocked, the app falls back to sharing from each person's own phone.
The official WhatsApp Cloud API is the long-term alternative.

## Files

```
src/server.js       HTTP routes, secret check, body limit (12 MB)
src/whatsapp.js     Baileys socket: connect / QR / pairing code / send / reconnect / ticks
src/auth-state.js   WhatsApp keys in Postgres (wa_auth)
src/db.js           pg pool, table setup, tick updates to whatsapp_messages
```
