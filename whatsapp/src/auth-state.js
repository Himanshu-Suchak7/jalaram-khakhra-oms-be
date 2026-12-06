import {BufferJSON, initAuthCreds, proto} from "baileys";
import {pool} from "./db.js";

/**
 * Baileys auth state stored in Postgres (one row per key), instead of files on disk.
 * Works on hosts with no permanent disk (Render, Koyeb, ...).
 */
export async function useDbAuthState() {
    const read = async (id) => {
        const {rows} = await pool.query("select data from wa_auth where id = $1", [id]);
        return rows[0] ? JSON.parse(rows[0].data, BufferJSON.reviver) : null;
    };
    const write = (id, value) => pool.query(
        `insert into wa_auth (id, data, updated_at) values ($1, $2, now())
         on conflict (id) do update set data = excluded.data, updated_at = now()`,
        [id, JSON.stringify(value, BufferJSON.replacer)],
    );
    const remove = (id) => pool.query("delete from wa_auth where id = $1", [id]);

    const creds = (await read("creds")) || initAuthCreds();

    return {
        state: {
            creds,
            keys: {
                get: async (type, ids) => {
                    const out = {};
                    if (!ids.length) return out;
                    const {rows} = await pool.query(
                        "select id, data from wa_auth where id = any($1)",
                        [ids.map((id) => `${type}-${id}`)],
                    );
                    const byId = new Map(rows.map((r) => [r.id, r.data]));
                    for (const id of ids) {
                        const raw = byId.get(`${type}-${id}`);
                        if (!raw) continue;
                        let value = JSON.parse(raw, BufferJSON.reviver);
                        if (type === "app-state-sync-key" && value) value = proto.Message.AppStateSyncKeyData.fromObject(value);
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
                clear: () => pool.query("delete from wa_auth where id <> 'creds'"),
            },
        },
        saveCreds: () => write("creds", creds),
        wipe: () => pool.query("delete from wa_auth"),
    };
}
