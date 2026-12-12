// Must stay the first import: refuses to start if the environment could reach the wrong database.
import {APP_ENV} from "./env.js";
import http from "node:http";
import crypto from "node:crypto";
import {databaseHost, initDb} from "./db.js";
import {connect, logout, pairingCode, resumeIfLinked, sendDocument, status, normalisePhone} from "./whatsapp.js";

/**
 * Small private API used only by the OMS backend (never by the phone app directly):
 *   GET  /health                 no secret: for keep-alive pings
 *   GET  /status                 {state, qr, me}
 *   POST /connect                start linking (QR appears in /status)
 *   POST /pair    {phone}        8-letter code instead of QR
 *   POST /logout
 *   POST /send    {phone, pdf_base64, file_name, caption}
 * Every route except /health needs header  x-gateway-secret: <WA_GATEWAY_SECRET>
 */
const PORT = Number(process.env.PORT || 8100);
const SECRET = process.env.WA_GATEWAY_SECRET || "";
const MAX_BODY = 12 * 1024 * 1024;

if (!process.env.DATABASE_URL || SECRET.length < 24) {
    console.error("Set DATABASE_URL and WA_GATEWAY_SECRET (at least 24 characters) in the environment.");
    process.exit(1);
}

const secretOk = (given) => {
    const a = Buffer.from(String(given || ""));
    const b = Buffer.from(SECRET);
    return a.length === b.length && crypto.timingSafeEqual(a, b);
};

const readJson = (req) => new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
        size += c.length;
        if (size > MAX_BODY) { reject(Object.assign(new Error("Too large"), {status: 413})); req.destroy(); return; }
        chunks.push(c);
    });
    req.on("end", () => {
        try { resolve(chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {}); }
        catch { reject(Object.assign(new Error("Bad JSON"), {status: 400})); }
    });
    req.on("error", reject);
});

const send = (res, code, body) => {
    res.writeHead(code, {"content-type": "application/json", "cache-control": "no-store"});
    res.end(JSON.stringify(body));
};

const routes = {
    "GET /status": async () => status(),
    "POST /connect": async () => connect(),
    "POST /pair": async (body) => {
        const phone = normalisePhone(body.phone);
        if (!phone) throw Object.assign(new Error("Phone number is not valid"), {status: 422});
        return pairingCode(phone);
    },
    "POST /logout": async () => logout(),
    "POST /send": async (body) => {
        if (!body.pdf_base64 || !body.phone) throw Object.assign(new Error("phone and pdf_base64 are required"), {status: 422});
        return sendDocument({
            phone: body.phone,
            pdfBase64: body.pdf_base64,
            fileName: String(body.file_name || "bill.pdf").slice(0, 120),
            caption: body.caption ? String(body.caption).slice(0, 1000) : undefined,
        });
    },
};

/**
 * Render's free plan sleeps a service after 15 minutes without outside traffic, which would
 * drop the WhatsApp connection. The service calls its own public /health every ~10 minutes
 * (through Render's front door, so it counts as traffic). Render sets RENDER_EXTERNAL_URL;
 * elsewhere set KEEP_ALIVE_URL, or leave both empty to turn this off.
 */
function startKeepAlive() {
    const base = (process.env.KEEP_ALIVE_URL || process.env.RENDER_EXTERNAL_URL || "").replace(/\/$/, "");
    if (!base) return;
    const ping = async () => {
        try {
            const r = await fetch(`${base}/health`, {signal: AbortSignal.timeout(20000)});
            if (!r.ok) console.warn(`keep-alive: /health answered ${r.status}`);
        } catch (e) {
            console.warn(`keep-alive failed: ${e.message}`);
        }
    };
    // 9-11 minutes, a little random so it never lines up exactly with Render's 15-minute timer.
    const schedule = () => setTimeout(async () => { await ping(); schedule(); }, (9 + Math.random() * 2) * 60 * 1000);
    schedule();
    console.log(`keep-alive on: ${base}/health every ~10 min`);
}

http.createServer(async (req, res) => {
    const path = new URL(req.url, "http://x").pathname;
    if (path === "/health") return send(res, 200, {ok: true, state: status().state});
    if (!secretOk(req.headers["x-gateway-secret"])) return send(res, 401, {detail: "Unauthorized"});

    const handler = routes[`${req.method} ${path}`];
    if (!handler) return send(res, 404, {detail: "Not found"});
    try {
        const body = req.method === "POST" ? await readJson(req) : {};
        send(res, 200, await handler(body));
    } catch (e) {
        if (!e.status) console.error(e);
        send(res, e.status || 500, {detail: e.status ? e.message : "WhatsApp service error"});
    }
}).listen(PORT, async () => {
    console.log(`oms-whatsapp listening on :${PORT} (APP_ENV=${APP_ENV})`);
    try {
        await initDb();
    } catch (e) {
        console.error(`Cannot reach the database at ${databaseHost()}: ${e.message}`);
        console.error("Check DATABASE_URL: paste it without quotes, use the Supabase pooler URL.");
        process.exit(1);
    }
    console.log(`Database OK (${databaseHost()})`);
    startKeepAlive();
    await resumeIfLinked().catch((e) => console.error("resume failed:", e.message));
});
