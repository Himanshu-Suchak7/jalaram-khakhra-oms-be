// Must stay the first import: refuses to start if the environment could reach the wrong database.
import {APP_ENV} from "./env.js";
import http from "node:http";
import crypto from "node:crypto";
import {databaseHost, initDb} from "./db.js";
import {
    connect,
    logout,
    normalisePhone,
    pairingCode,
    resumeIfLinked,
    sendDocument,
    status,
    summaryCounts,
    validateSessionKey,
} from "./whatsapp.js";

/**
 * Private multi-session WhatsApp gateway API used only by the OMS backend:
 *   GET  /health
 *   GET  /sessions/:key/status   (or GET  /status  with x-session-key)
 *   GET  /sessions/:key/qr
 *   POST /sessions/:key/connect  (or POST /connect with x-session-key)
 *   POST /sessions/:key/pair     (or POST /pair    with x-session-key)
 *   POST /sessions/:key/logout   (or POST /logout  with x-session-key)
 *   POST /sessions/:key/send     (or POST /send    with x-session-key)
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
        if (size > MAX_BODY) {
            reject(Object.assign(new Error("Too large"), {status: 413}));
            req.destroy();
            return;
        }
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

function resolveSessionAction(method, path) {
    const sessionMatch = /^\/sessions\/([^/]+)\/(status|qr|connect|pair|logout|send)$/.exec(path);
    if (sessionMatch) {
        return {sessionKeyFromPath: decodeURIComponent(sessionMatch[1]), action: `${method} /${sessionMatch[2]}`};
    }
    return {sessionKeyFromPath: null, action: `${method} ${path}`};
}

const handlers = {
    "GET /status": async (sessionKey) => status(sessionKey),
    "GET /qr": async (sessionKey) => {
        const s = status(sessionKey);
        return {session_key: s.session_key, state: s.state, qr: s.qr, qr_at: s.qr_at};
    },
    "POST /connect": async (sessionKey) => connect(sessionKey),
    "POST /pair": async (sessionKey, body) => {
        const phone = normalisePhone(body.phone);
        if (!phone) throw Object.assign(new Error("Phone number is not valid"), {status: 422});
        return pairingCode(sessionKey, phone);
    },
    "POST /logout": async (sessionKey) => logout(sessionKey),
    "POST /send": async (sessionKey, body) => {
        if (!body.pdf_base64 || !body.phone) {
            throw Object.assign(new Error("phone and pdf_base64 are required"), {status: 422});
        }
        return sendDocument(sessionKey, {
            phone: body.phone,
            pdfBase64: body.pdf_base64,
            fileName: String(body.file_name || "bill.pdf").slice(0, 120),
            caption: body.caption ? String(body.caption).slice(0, 1000) : undefined,
        });
    },
};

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
    const schedule = () => setTimeout(async () => { await ping(); schedule(); }, (9 + Math.random() * 2) * 60 * 1000);
    schedule();
}

http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://x");
    const path = url.pathname;
    if (path === "/health") return send(res, 200, {ok: true, ...summaryCounts()});
    if (!secretOk(req.headers["x-gateway-secret"])) return send(res, 401, {detail: "Unauthorized"});

    const {sessionKeyFromPath, action} = resolveSessionAction(req.method, path);
    const handler = handlers[action];
    if (!handler) return send(res, 404, {detail: "Not found"});

    try {
        const body = req.method === "POST" ? await readJson(req) : {};
        const rawKey = sessionKeyFromPath || req.headers["x-session-key"] || body.session_key || url.searchParams.get("session_key");
        const sessionKey = validateSessionKey(rawKey);
        send(res, 200, await handler(sessionKey, body));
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
        process.exit(1);
    }
    console.log(`Database OK (${databaseHost()})`);
    startKeepAlive();
    await resumeIfLinked().catch((e) => console.error("resume failed:", e.message));
});
