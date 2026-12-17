import makeWASocket, {
    Browsers,
    DisconnectReason,
    isJidBroadcast,
    isJidGroup,
    isJidNewsletter,
    makeCacheableSignalKeyStore,
} from "baileys";
import QRCode from "qrcode";
import pino from "pino";
import {useDbAuthState} from "./auth-state.js";
import {
    isPhoneClaimedByOtherSession,
    listActiveRegisteredSessions,
    syncSessionRow,
    tenantIdFromSessionKey,
    updateMessageStatus,
} from "./db.js";

const logger = pino({level: process.env.LOG_LEVEL || "warn"});
const STATUS = {2: "sent", 3: "delivered", 4: "read", 5: "read"};

// Map<sessionKey, SessionState>
const sessions = new Map();

export function validateSessionKey(sessionKey) {
    const key = String(sessionKey || "").trim();
    if (!tenantIdFromSessionKey(key)) {
        throw httpError(400, "Valid tenant session_key is required");
    }
    return key;
}

function getOrCreateSession(sessionKey) {
    const key = validateSessionKey(sessionKey);
    let wa = sessions.get(key);
    if (!wa) {
        wa = {
            sessionKey: key,
            sock: null,
            state: "idle",
            qr: null,
            qrAt: null,
            me: null,
            auth: null,
            error: null,
            starting: null,
            reconnectTimer: null,
            sendQueue: Promise.resolve(),
        };
        sessions.set(key, wa);
    }
    return wa;
}

export function status(sessionKey) {
    const wa = getOrCreateSession(sessionKey);
    return {
        session_key: wa.sessionKey,
        state: wa.state,
        qr: wa.state === "qr" ? wa.qr : null,
        qr_at: wa.state === "qr" ? wa.qrAt : null,
        me: wa.me,
        error: wa.error,
    };
}

export function summaryCounts() {
    let connected = 0;
    for (const wa of sessions.values()) {
        if (wa.state === "connected") connected += 1;
    }
    return {active_sessions: sessions.size, connected_sessions: connected};
}

export async function connect(sessionKey) {
    const wa = getOrCreateSession(sessionKey);
    if (wa.sock && wa.state !== "logged_out" && wa.state !== "idle") return status(wa.sessionKey);
    if (wa.starting) return wa.starting;

    if (wa.reconnectTimer) {
        clearTimeout(wa.reconnectTimer);
        wa.reconnectTimer = null;
    }

    wa.starting = (async () => {
        wa.error = null;
        wa.state = "connecting";
        await syncSessionRow(wa.sessionKey, {status: "connecting", error: null});
        wa.auth = await useDbAuthState(wa.sessionKey);

        const sock = makeWASocket({
            auth: {creds: wa.auth.state.creds, keys: makeCacheableSignalKeyStore(wa.auth.state.keys, logger)},
            logger,
            browser: Browsers.macOS("Chrome"),
            markOnlineOnConnect: false,
            syncFullHistory: false,
            shouldSyncHistoryMessage: () => false,
            generateHighQualityLinkPreview: false,
            shouldIgnoreJid: (jid) => Boolean(isJidGroup(jid) || isJidBroadcast(jid) || isJidNewsletter(jid)),
        });
        wa.sock = sock;

        sock.ev.on("creds.update", wa.auth.saveCreds);

        sock.ev.on("connection.update", async ({connection, lastDisconnect, qr}) => {
            if (qr) {
                wa.state = "qr";
                wa.qr = await QRCode.toDataURL(qr, {margin: 1, width: 320});
                wa.qrAt = Date.now();
                await syncSessionRow(wa.sessionKey, {status: "qr"});
            }
            if (connection === "open") {
                const id = sock.user?.id || "";
                const phone = id.split(":")[0].split("@")[0];
                const conflictInMemory = Array.from(sessions.values()).some(
                    (other) => other.sessionKey !== wa.sessionKey && other.state === "connected" && other.me?.phone === phone,
                );
                const conflictInDb = await isPhoneClaimedByOtherSession(wa.sessionKey, phone);
                if (conflictInMemory || conflictInDb) {
                    wa.error = "This WhatsApp number is already linked to another workspace";
                    wa.state = "logged_out";
                    wa.me = null;
                    wa.qr = null;
                    try { await sock.logout(); } catch {}
                    await wa.auth.wipe().catch(() => {});
                    await syncSessionRow(wa.sessionKey, {
                        status: "logged_out",
                        phoneNumber: "",
                        error: wa.error,
                        disconnectedAt: new Date(),
                    });
                    return;
                }

                wa.state = "connected";
                wa.qr = null;
                wa.error = null;
                wa.me = {phone, name: sock.user?.name || null};
                await syncSessionRow(wa.sessionKey, {
                    status: "connected",
                    phoneNumber: phone,
                    error: null,
                    connectedAt: new Date(),
                });
                console.log(`[${wa.sessionKey}] WhatsApp connected as ${phone}`);
            }
            if (connection === "close") {
                const code = lastDisconnect?.error?.output?.statusCode;
                const linked = !!wa.auth?.state.creds.registered;
                wa.sock = null;
                if (code === DisconnectReason.loggedOut || code === DisconnectReason.badSession) {
                    await wa.auth.wipe().catch(() => {});
                    wa.state = "logged_out";
                    wa.me = null;
                    wa.qr = null;
                    await syncSessionRow(wa.sessionKey, {
                        status: "logged_out",
                        phoneNumber: "",
                        disconnectedAt: new Date(),
                    });
                } else if (code === DisconnectReason.restartRequired || linked) {
                    wa.state = "connecting";
                    await syncSessionRow(wa.sessionKey, {status: "connecting", disconnectedAt: new Date()});
                    wa.reconnectTimer = setTimeout(
                        () => connect(wa.sessionKey).catch((e) => console.error(`[${wa.sessionKey}]`, e)),
                        code === DisconnectReason.restartRequired ? 200 : 3000,
                    );
                } else {
                    wa.state = "idle";
                    wa.qr = null;
                    await syncSessionRow(wa.sessionKey, {status: "idle", disconnectedAt: new Date()});
                }
            }
        });

        sock.ev.on("messages.update", (updates) => {
            for (const {key, update} of updates) {
                const s = STATUS[update?.status];
                if (key?.fromMe && s) updateMessageStatus(wa.sessionKey, key.id, s);
            }
        });

        return status(wa.sessionKey);
    })();

    try {
        return await wa.starting;
    } finally {
        wa.starting = null;
    }
}

export async function pairingCode(sessionKey, phone) {
    const wa = getOrCreateSession(sessionKey);
    if (wa.state === "connected") throw httpError(409, "Already connected");
    if (!wa.sock || wa.state !== "qr") {
        await connect(wa.sessionKey);
        await waitFor(() => wa.state === "qr", 15000);
    }
    const code = await wa.sock.requestPairingCode(phone);
    return {code: code?.match(/.{1,4}/g)?.join("-") || code};
}

export async function logout(sessionKey) {
    const wa = getOrCreateSession(sessionKey);
    if (wa.reconnectTimer) {
        clearTimeout(wa.reconnectTimer);
        wa.reconnectTimer = null;
    }
    try {
        await wa.sock?.logout();
    } catch {}
    await (wa.auth || (await useDbAuthState(wa.sessionKey))).wipe();
    wa.sock = null;
    wa.state = "logged_out";
    wa.me = null;
    wa.qr = null;
    wa.error = null;
    await syncSessionRow(wa.sessionKey, {
        status: "logged_out",
        phoneNumber: "",
        error: null,
        disconnectedAt: new Date(),
    });
    return status(wa.sessionKey);
}

export async function sendDocument(sessionKey, {phone, pdfBase64, fileName, caption}) {
    const wa = getOrCreateSession(sessionKey);

    // Per-session serialized queue so concurrent sends for one tenant don't collide,
    // while other tenants remain completely unaffected.
    const run = async () => {
        if (wa.state !== "connected" || !wa.sock) throw httpError(503, "WhatsApp is not connected for this workspace");
        const number = normalisePhone(phone);
        if (!number) throw httpError(422, "Phone number is not valid");

        const [found] = await wa.sock.onWhatsApp(number);
        if (!found?.exists) throw httpError(404, "This number is not on WhatsApp");

        const msg = await wa.sock.sendMessage(found.jid, {
            document: Buffer.from(pdfBase64, "base64"),
            mimetype: "application/pdf",
            fileName,
            caption,
        });
        return {message_id: msg?.key?.id, to: number, session_key: wa.sessionKey};
    };

    const task = wa.sendQueue.then(run, run);
    wa.sendQueue = task.catch(() => {});
    return task;
}

export function normalisePhone(raw) {
    let d = String(raw || "").replace(/\D/g, "");
    if (d.startsWith("0")) d = d.replace(/^0+/, "");
    if (d.length === 10) d = "91" + d;
    return d.length >= 11 && d.length <= 15 ? d : null;
}

export function httpError(statusCode, message) {
    return Object.assign(new Error(message), {status: statusCode});
}

function waitFor(check, ms) {
    return new Promise((resolve, reject) => {
        const t0 = Date.now();
        const tick = () => {
            if (check()) return resolve();
            if (Date.now() - t0 > ms) return reject(httpError(504, "WhatsApp did not respond, try again"));
            setTimeout(tick, 250);
        };
        tick();
    });
}

export async function resumeIfLinked() {
    const keys = await listActiveRegisteredSessions();
    for (const sessionKey of keys) {
        if (!tenantIdFromSessionKey(sessionKey)) continue;
        await connect(sessionKey).catch((e) => console.error(`[${sessionKey}] resume failed:`, e.message));
    }
}
