import makeWASocket, {Browsers, DisconnectReason, isJidBroadcast, isJidGroup, isJidNewsletter, makeCacheableSignalKeyStore} from "baileys";
import QRCode from "qrcode";
import pino from "pino";
import {useDbAuthState} from "./auth-state.js";
import {updateMessageStatus} from "./db.js";

const logger = pino({level: process.env.LOG_LEVEL || "warn"});

// state: idle (not linked) | connecting | qr (waiting for scan / code) | connected | logged_out
const wa = {sock: null, state: "idle", qr: null, qrAt: null, me: null, auth: null, error: null};
let starting = null;

const STATUS = {2: "sent", 3: "delivered", 4: "read", 5: "read"}; // WhatsApp ack levels

export function status() {
    return {
        state: wa.state,
        qr: wa.state === "qr" ? wa.qr : null,
        qr_at: wa.state === "qr" ? wa.qrAt : null,
        me: wa.me,
        error: wa.error,
    };
}

/** Open the connection. Linked: reconnects silently. Not linked: shows a QR for the admin. */
export async function connect() {
    if (wa.sock && wa.state !== "logged_out" && wa.state !== "idle") return status();
    if (starting) return starting;
    starting = (async () => {
        wa.error = null;
        wa.state = "connecting";
        wa.auth = await useDbAuthState();
        const sock = makeWASocket({
            auth: {creds: wa.auth.state.creds, keys: makeCacheableSignalKeyStore(wa.auth.state.keys, logger)},
            logger,
            browser: Browsers.macOS("Chrome"),
            markOnlineOnConnect: false,       // Papa's phone keeps getting notifications
            syncFullHistory: false,
            shouldSyncHistoryMessage: () => false,
            generateHighQualityLinkPreview: false,
            // Only sends bills: skip groups, status updates and channels (their messages cannot be
            // decrypted without history sync and only fill the log with "no sender key record").
            shouldIgnoreJid: (jid) => Boolean(isJidGroup(jid) || isJidBroadcast(jid) || isJidNewsletter(jid)),
        });
        wa.sock = sock;

        sock.ev.on("creds.update", wa.auth.saveCreds);

        sock.ev.on("connection.update", async ({connection, lastDisconnect, qr}) => {
            if (qr) {
                wa.state = "qr";
                wa.qr = await QRCode.toDataURL(qr, {margin: 1, width: 320});
                wa.qrAt = Date.now();
            }
            if (connection === "open") {
                wa.state = "connected";
                wa.qr = null;
                const id = sock.user?.id || "";
                wa.me = {phone: id.split(":")[0].split("@")[0], name: sock.user?.name || null};
                console.log(`WhatsApp connected as ${wa.me.phone}`);
            }
            if (connection === "close") {
                const code = lastDisconnect?.error?.output?.statusCode;
                const linked = !!wa.auth?.state.creds.registered;
                wa.sock = null;
                if (code === DisconnectReason.loggedOut || code === DisconnectReason.badSession) {
                    // Unlinked from the phone (Linked devices -> Log out): forget the keys.
                    await wa.auth.wipe().catch(() => {});
                    wa.state = "logged_out";
                    wa.me = null;
                    console.log("WhatsApp logged out");
                } else if (code === DisconnectReason.restartRequired || linked) {
                    // 515 comes right after a successful scan; other drops: reconnect.
                    wa.state = "connecting";
                    setTimeout(() => connect().catch((e) => console.error(e)), code === DisconnectReason.restartRequired ? 200 : 3000);
                } else {
                    // QR expired without a scan.
                    wa.state = "idle";
                    wa.qr = null;
                }
            }
        });

        sock.ev.on("messages.update", (updates) => {
            for (const {key, update} of updates) {
                const s = STATUS[update?.status];
                if (key?.fromMe && s) updateMessageStatus(key.id, s);
            }
        });
        return status();
    })();
    try {
        return await starting;
    } finally {
        starting = null;
    }
}

/** Link with an 8-letter code instead of a QR (when the QR is on the same phone). */
export async function pairingCode(phone) {
    if (wa.state === "connected") throw httpError(409, "Already connected");
    if (!wa.sock || wa.state !== "qr") {
        await connect();
        await waitFor(() => wa.state === "qr", 15000);
    }
    const code = await wa.sock.requestPairingCode(phone);
    return {code: code?.match(/.{1,4}/g)?.join("-") || code};
}

export async function logout() {
    try {
        await wa.sock?.logout();
    } catch { /* already closed */ }
    await (wa.auth || (await useDbAuthState())).wipe();
    wa.sock = null;
    wa.state = "logged_out";
    wa.me = null;
    wa.qr = null;
    return status();
}

/** Send the bill PDF (with a short caption) to an Indian mobile number. */
export async function sendDocument({phone, pdfBase64, fileName, caption}) {
    if (wa.state !== "connected" || !wa.sock) throw httpError(503, "WhatsApp is not connected");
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
    return {message_id: msg?.key?.id, to: number};
}

/** 98765 43210 / +91 98765-43210 / 09876543210 -> 919876543210 */
export function normalisePhone(raw) {
    let d = String(raw || "").replace(/\D/g, "");
    if (d.startsWith("0")) d = d.replace(/^0+/, "");
    if (d.length === 10) d = "91" + d;
    return d.length >= 11 && d.length <= 15 ? d : null;
}

export function httpError(status, message) {
    return Object.assign(new Error(message), {status});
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

/** On boot: reconnect if a phone is already linked; otherwise wait for the admin. */
export async function resumeIfLinked() {
    const auth = await useDbAuthState();
    if (auth.state.creds.registered) await connect();
}
