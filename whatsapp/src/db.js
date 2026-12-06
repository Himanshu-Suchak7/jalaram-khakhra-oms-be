import pg from "pg";

// Same Supabase Postgres as the backend. The WhatsApp login lives in table wa_auth, so the
// service can restart (or move to another host) without scanning the QR again.
/**
 * Cleans the URL people paste from .env: surrounding quotes/spaces, and "sslmode=..."
 * (newer pg treats sslmode=require as strict certificate checks, which Supabase's
 * pooler certificate fails). SSL stays on, set below.
 */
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
    max: 3,
    ssl: isLocal ? false : {rejectUnauthorized: false},
});

/** Host only (never the password), for clear startup errors. */
export function databaseHost() {
    try { return new URL(DATABASE_URL).host; } catch { return "(not a valid URL)"; }
}

export async function initDb() {
    await pool.query(`
        create table if not exists wa_auth (
            id text primary key,
            data text not null,
            updated_at timestamptz not null default now()
        )`);
    // Supabase exposes "public" tables over its REST API; with RLS on and no policies,
    // only the database owner (this service, the backend) can read the WhatsApp keys.
    await pool.query("alter table wa_auth enable row level security");
}

/** Delivery ticks from WhatsApp -> the backend's whatsapp_messages table (if it exists). */
export async function updateMessageStatus(waMessageId, status) {
    try {
        await pool.query(
            `update whatsapp_messages set status = $1, updated_at = now()
             where wa_message_id = $2 and status <> 'read'`,
            [status, waMessageId],
        );
    } catch (e) {
        if (e.code !== "42P01") console.warn("status update failed:", e.message); // 42P01 = table not made yet
    }
}
