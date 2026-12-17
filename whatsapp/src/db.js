import pg from "pg";

function cleanDatabaseUrl(raw) {
    const value = String(raw || "").trim().replace(/^DATABASE_URL=/, "").replace(/^["']|["']$/g, "");
    try {
        const url = new URL(value);
        url.searchParams.delete("sslmode");
        return url.toString();
    } catch {
        return value;
    }
}

const DATABASE_URL = cleanDatabaseUrl(process.env.DATABASE_URL);
const isLocal = /@(localhost|127\.0\.0\.1)[:/]/.test(DATABASE_URL);

export const pool = new pg.Pool({
    connectionString: DATABASE_URL,
    max: 5,
    ssl: isLocal ? false : {rejectUnauthorized: false},
});

export function databaseHost() {
    try { return new URL(DATABASE_URL).host; } catch { return "(not a valid URL)"; }
}

export async function initDb() {
    await pool.query(`
        create table if not exists wa_session_auth (
            session_key text not null,
            key_id text not null,
            data text not null,
            updated_at timestamptz not null default now(),
            primary key (session_key, key_id)
        )`);
    await pool.query("alter table wa_session_auth enable row level security");
}

export function tenantIdFromSessionKey(sessionKey) {
    const match = /^tenant-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/.exec(String(sessionKey || ""));
    return match ? match[1] : null;
}

export async function listActiveRegisteredSessions() {
    try {
        const {rows} = await pool.query(`
            select distinct a.session_key
            from wa_session_auth a
            join tenant_whatsapp_sessions s on s.session_key = a.session_key
            join tenants t on t.id = s.tenant_id
            where a.key_id = 'creds'
              and t.is_active = true
              and t.whatsapp_enabled = true
        `);
        return rows.map((r) => r.session_key);
    } catch (e) {
        if (e.code === "42P01") {
            const {rows} = await pool.query("select distinct session_key from wa_session_auth where key_id = 'creds'");
            return rows.map((r) => r.session_key);
        }
        throw e;
    }
}

export async function syncSessionRow(sessionKey, {status, phoneNumber, error, connectedAt, disconnectedAt} = {}) {
    try {
        await pool.query(
            `update tenant_whatsapp_sessions
             set status = coalesce($2, status),
                 phone_number = case when $3::text is not null then nullif($3::text, '') else phone_number end,
                 last_error = $4,
                 last_connected_at = coalesce($5, last_connected_at),
                 last_disconnected_at = coalesce($6, last_disconnected_at),
                 updated_at = now()
             where session_key = $1`,
            [
                sessionKey,
                status ?? null,
                phoneNumber === undefined ? null : (phoneNumber || ""),
                error ?? null,
                connectedAt ?? null,
                disconnectedAt ?? null,
            ],
        );
    } catch (e) {
        if (e.code !== "42P01") console.warn("syncSessionRow failed:", e.message);
    }
}

export async function isPhoneClaimedByOtherSession(sessionKey, phone) {
    if (!phone) return false;
    try {
        const {rows} = await pool.query(
            `select session_key from tenant_whatsapp_sessions
             where phone_number = $1 and session_key <> $2 and status = 'connected' limit 1`,
            [phone, sessionKey],
        );
        return rows.length > 0;
    } catch (e) {
        if (e.code === "42P01") return false;
        return false;
    }
}

export async function updateMessageStatus(sessionKey, waMessageId, status) {
    const tenantId = tenantIdFromSessionKey(sessionKey);
    if (!tenantId || !waMessageId) return;
    try {
        await pool.query(
            `update whatsapp_messages set status = $1, updated_at = now()
             where tenant_id = $2::uuid and wa_message_id = $3 and status <> 'read'`,
            [status, tenantId, waMessageId],
        );
    } catch (e) {
        if (e.code !== "42P01") console.warn("status update failed:", e.message);
    }
}
