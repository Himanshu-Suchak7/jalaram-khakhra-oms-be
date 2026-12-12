/**
 * Environment guard. Imported first by server.js, so it runs before anything connects.
 *
 * APP_ENV picks the mode. When it is not set: production on Render (Render sets RENDER=true),
 * development everywhere else.
 * - development: `npm run dev` loads .env.local (node --env-file=.env.local). DATABASE_URL must be
 *   this PC's PostgreSQL, so a local run can never touch the live WhatsApp login (wa_auth) or
 *   message history.
 * - production: only the variables Render injects (`npm start` loads no file). DATABASE_URL
 *   must not be localhost.
 */
const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);
const PASSWORD_PLACEHOLDER = "<LOCAL_PASSWORD>";

function hostOf(raw) {
    const value = String(raw || "").trim().replace(/^["']|["']$/g, "");
    try {
        return new URL(value).hostname.toLowerCase();
    } catch {
        return null;
    }
}

function resolveAppEnv() {
    const raw = String(process.env.APP_ENV || "").trim().toLowerCase();
    const onRender = Boolean(process.env.RENDER);
    if (raw && raw !== "development" && raw !== "production") {
        throw new Error(`APP_ENV must be 'development' or 'production', got '${raw}'`);
    }
    if (raw === "development" && onRender) throw new Error("APP_ENV=development is not allowed on Render");
    return raw || (onRender ? "production" : "development");
}

function check() {
    let appEnv;
    try {
        appEnv = resolveAppEnv();
    } catch (e) {
        console.error(`Refusing to start: ${e.message}`);
        process.exit(1);
    }
    const dbUrl = process.env.DATABASE_URL || "";
    const host = hostOf(dbUrl);
    const problems = [];

    if (appEnv === "development") {
        if (!dbUrl) problems.push("DATABASE_URL is not set (run with `npm run dev`, which loads .env.local)");
        else if (dbUrl.includes(PASSWORD_PLACEHOLDER)) problems.push(`DATABASE_URL still contains ${PASSWORD_PLACEHOLDER}: put your local postgres password in .env.local`);
        else if (!LOCAL_HOSTS.has(host)) problems.push(`DATABASE_URL must point at local PostgreSQL, not '${host}'`);
    } else if (dbUrl && LOCAL_HOSTS.has(host)) {
        problems.push("DATABASE_URL points at localhost in production");
    }

    if (problems.length) {
        console.error(`Refusing to start (APP_ENV=${appEnv}):\n  - ${problems.join("\n  - ")}`);
        process.exit(1);
    }
    return appEnv;
}

export const APP_ENV = check();
