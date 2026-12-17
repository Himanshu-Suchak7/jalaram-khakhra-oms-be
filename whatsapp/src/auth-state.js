import crypto from "node:crypto";
import {BufferJSON, initAuthCreds, proto} from "baileys";
import {pool} from "./db.js";

const SECRET_MATERIAL = process.env.WA_AUTH_ENCRYPTION_KEY || process.env.WA_GATEWAY_SECRET || "";
const ENC_KEY = SECRET_MATERIAL
    ? crypto.createHash("sha256").update(SECRET_MATERIAL).digest()
    : null;

function encryptPayload(plaintext) {
    if (!ENC_KEY) return plaintext;
    const iv = crypto.randomBytes(12);
    const cipher = crypto.createCipheriv("aes-256-gcm", ENC_KEY, iv);
    const enc = Buffer.concat([cipher.update(plaintext, "utf8"), cipher.final()]);
    const tag = cipher.getAuthTag();
    return `enc:v1:${iv.toString("base64")}:${tag.toString("base64")}:${enc.toString("base64")}`;
}

function decryptPayload(raw) {
    if (!raw || !raw.startsWith("enc:v1:")) return raw;
    if (!ENC_KEY) throw new Error("WA_AUTH_ENCRYPTION_KEY or WA_GATEWAY_SECRET required to decrypt auth state");
    const [, , ivB64, tagB64, dataB64] = raw.split(":");
    const decipher = crypto.createDecipheriv("aes-256-gcm", ENC_KEY, Buffer.from(ivB64, "base64"));
    decipher.setAuthTag(Buffer.from(tagB64, "base64"));
    return Buffer.concat([
        decipher.update(Buffer.from(dataB64, "base64")),
        decipher.final(),
    ]).toString("utf8");
}

/**
 * Tenant-isolated Baileys auth state stored in Postgres (`wa_session_auth` keyed by `(session_key, key_id)`),
 * encrypted at rest with AES-256-GCM.
 */
export async function useDbAuthState(sessionKey) {
    if (!sessionKey) throw new Error("sessionKey is required");

    const read = async (keyId) => {
        const {rows} = await pool.query(
            "select data from wa_session_auth where session_key = $1 and key_id = $2",
            [sessionKey, keyId],
        );
        if (!rows[0]) return null;
        return JSON.parse(decryptPayload(rows[0].data), BufferJSON.reviver);
    };

    const write = (keyId, value) => {
        const serialized = encryptPayload(JSON.stringify(value, BufferJSON.replacer));
        return pool.query(
            `insert into wa_session_auth (session_key, key_id, data, updated_at)
             values ($1, $2, $3, now())
             on conflict (session_key, key_id)
             do update set data = excluded.data, updated_at = now()`,
            [sessionKey, keyId, serialized],
        );
    };

    const remove = (keyId) => pool.query(
        "delete from wa_session_auth where session_key = $1 and key_id = $2",
        [sessionKey, keyId],
    );

    const creds = (await read("creds")) || initAuthCreds();

    return {
        state: {
            creds,
            keys: {
                get: async (type, ids) => {
                    const out = {};
                    if (!ids.length) return out;
                    const {rows} = await pool.query(
                        "select key_id, data from wa_session_auth where session_key = $1 and key_id = any($2)",
                        [sessionKey, ids.map((id) => `${type}-${id}`)],
                    );
                    const byId = new Map(rows.map((r) => [r.key_id, r.data]));
                    for (const id of ids) {
                        const raw = byId.get(`${type}-${id}`);
                        if (!raw) continue;
                        let value = JSON.parse(decryptPayload(raw), BufferJSON.reviver);
                        if (type === "app-state-sync-key" && value) {
                            value = proto.Message.AppStateSyncKeyData.fromObject(value);
                        }
                        out[id] = value;
                    }
                    return out;
                },
                set: async (data) => {
                    const jobs = [];
                    for (const type of Object.keys(data)) {
                        for (const id of Object.keys(data[type])) {
                            const value = data[type][id];
                            jobs.push(value ? write(`${type}-${id}`, value) : remove(`${type}-${id}`));
                        }
                    }
                    await Promise.all(jobs);
                },
                clear: () => pool.query(
                    "delete from wa_session_auth where session_key = $1 and key_id <> 'creds'",
                    [sessionKey],
                ),
            },
        },
        saveCreds: () => write("creds", creds),
        wipe: () => pool.query("delete from wa_session_auth where session_key = $1", [sessionKey]),
    };
}
