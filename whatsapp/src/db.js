import pg from "pg";

// Same Supabase Postgres as the backend. The WhatsApp login lives in table wa_auth, so the
// service can restart (or move to another host) without scanning the QR again.
export const pool = new pg.Pool({
    connectionString: process.env.DATABASE_URL,
    max: 3,
    ssl: process.env.DATABASE_URL?.includes("localhost") ? false : {rejectUnauthorized: false},
});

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
