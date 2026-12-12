-- =====================================================================================
-- Storage URL rewrite, step 2 of 4: APPLY. One transaction. Run ONLY on the MUMBAI database,
-- after the Mumbai Storage copy is verified and 01_preflight looks right.
--
-- Replaces ONLY the leading prefix
--     https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/
-- with
--     https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/
-- in exactly four places. Everything after the prefix (object path, trailing "?") is kept
-- byte for byte. NULLs, other URLs and every other JSON value are untouched. updated_at is not
-- changed (no ORM, and preflight step 5 lists any triggers).
--
-- Every old value is recorded in ops_backup.storage_url_rewrite (a schema the Supabase API does
-- not expose) so 04_rollback can restore exactly these values.
--
-- Self-checking: if any check fails, an exception aborts the transaction and nothing changes.
-- Refuses to run twice (an un-rolled-back run already recorded).
-- =====================================================================================

BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';

-- Helpers for this session only.
CREATE OR REPLACE FUNCTION pg_temp.seoul_prefix() RETURNS text LANGUAGE sql IMMUTABLE AS
$$ SELECT 'https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/'::text $$;
CREATE OR REPLACE FUNCTION pg_temp.mumbai_prefix() RETURNS text LANGUAGE sql IMMUTABLE AS
$$ SELECT 'https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/'::text $$;
CREATE OR REPLACE FUNCTION pg_temp.rewrite(v text) RETURNS text LANGUAGE sql IMMUTABLE AS
$$ SELECT pg_temp.mumbai_prefix() || substr(v, length(pg_temp.seoul_prefix()) + 1) $$;

-- Rollback record, in a schema PostgREST does not expose; no access for API roles.
CREATE SCHEMA IF NOT EXISTS ops_backup;
CREATE TABLE IF NOT EXISTS ops_backup.storage_url_rewrite (
    run_id         uuid        NOT NULL,
    table_name     text        NOT NULL,
    row_id         uuid        NOT NULL,
    location       text        NOT NULL,   -- column, or JSON path for invoice_snapshot
    old_value      text        NOT NULL,
    new_value      text        NOT NULL,
    rewritten_at   timestamptz NOT NULL DEFAULT now(),
    rolled_back_at timestamptz,
    PRIMARY KEY (run_id, table_name, row_id, location)
);
ALTER TABLE ops_backup.storage_url_rewrite ENABLE ROW LEVEL SECURITY;
-- Revoke on the schema AND the table: Supabase default privileges can grant new tables to the API
-- roles automatically. Only the owner (the role running this script) keeps access.
REVOKE ALL ON SCHEMA ops_backup FROM PUBLIC;
REVOKE ALL ON TABLE ops_backup.storage_url_rewrite FROM PUBLIC;
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON SCHEMA ops_backup FROM %I', r);
            EXECUTE format('REVOKE ALL ON TABLE ops_backup.storage_url_rewrite FROM %I', r);
        END IF;
    END LOOP;
END $$;

-- Stop all writes to these tables until COMMIT (reads continue).
LOCK TABLE products, users, business_settings, orders IN SHARE ROW EXCLUSIVE MODE;

-- Preconditions.
DO $$
DECLARE n bigint;
BEGIN
    IF EXISTS (SELECT 1 FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL) THEN
        RAISE EXCEPTION 'A previous rewrite is recorded and not rolled back. Run 03_verify, or 04_rollback first.';
    END IF;
    SELECT (SELECT count(*) FROM products WHERE starts_with(product_image, pg_temp.mumbai_prefix()))
         + (SELECT count(*) FROM users WHERE starts_with(profile_picture, pg_temp.mumbai_prefix()))
         + (SELECT count(*) FROM business_settings WHERE starts_with(upi_qr_image, pg_temp.mumbai_prefix()))
         + (SELECT count(*) FROM orders WHERE starts_with(invoice_snapshot #>> '{business,upi_qr_image}', pg_temp.mumbai_prefix()))
      INTO n;
    IF n > 0 THEN
        RAISE EXCEPTION '% value(s) already use the Mumbai prefix. Review with 01_preflight before applying.', n;
    END IF;
    SELECT count(*) INTO n FROM orders
     WHERE invoice_snapshot IS NOT NULL
       AND (invoice_snapshot #- '{business,upi_qr_image}')::text LIKE '%zjipfxvmbyasmizxmmqx.supabase.co%';
    IF n > 0 THEN
        RAISE EXCEPTION '% invoice snapshot(s) contain the Seoul host outside business.upi_qr_image. Review before applying.', n;
    END IF;
END $$;

-- Record old -> new for every value that will change (one run id for this run).
CREATE TEMP TABLE run ON COMMIT DROP AS SELECT gen_random_uuid() AS id;

INSERT INTO ops_backup.storage_url_rewrite (run_id, table_name, row_id, location, old_value, new_value)
SELECT r.id, 'products', p.id, 'product_image', p.product_image, pg_temp.rewrite(p.product_image)
FROM products p CROSS JOIN run r WHERE starts_with(p.product_image, pg_temp.seoul_prefix())
UNION ALL
SELECT r.id, 'users', u.id, 'profile_picture', u.profile_picture, pg_temp.rewrite(u.profile_picture)
FROM users u CROSS JOIN run r WHERE starts_with(u.profile_picture, pg_temp.seoul_prefix())
UNION ALL
SELECT r.id, 'business_settings', b.id, 'upi_qr_image', b.upi_qr_image, pg_temp.rewrite(b.upi_qr_image)
FROM business_settings b CROSS JOIN run r WHERE starts_with(b.upi_qr_image, pg_temp.seoul_prefix())
UNION ALL
SELECT r.id, 'orders', o.id, 'invoice_snapshot.business.upi_qr_image',
       o.invoice_snapshot #>> '{business,upi_qr_image}', pg_temp.rewrite(o.invoice_snapshot #>> '{business,upi_qr_image}')
FROM orders o CROSS JOIN run r
WHERE jsonb_typeof(o.invoice_snapshot #> '{business,upi_qr_image}') = 'string'
  AND starts_with(o.invoice_snapshot #>> '{business,upi_qr_image}', pg_temp.seoul_prefix());

-- Fingerprint of every snapshot that will change, without the QR value: must be identical afterwards.
CREATE TEMP TABLE snapshot_rest ON COMMIT DROP AS
SELECT o.id, md5((o.invoice_snapshot #- '{business,upi_qr_image}')::text) AS rest_md5
FROM orders o JOIN ops_backup.storage_url_rewrite b ON b.row_id = o.id AND b.table_name = 'orders'
JOIN run r ON b.run_id = r.id;

-- Apply exactly the recorded changes.
UPDATE products t SET product_image = b.new_value
FROM ops_backup.storage_url_rewrite b, run r
WHERE b.run_id = r.id AND b.table_name = 'products' AND b.location = 'product_image' AND b.row_id = t.id;

UPDATE users t SET profile_picture = b.new_value
FROM ops_backup.storage_url_rewrite b, run r
WHERE b.run_id = r.id AND b.table_name = 'users' AND b.location = 'profile_picture' AND b.row_id = t.id;

UPDATE business_settings t SET upi_qr_image = b.new_value
FROM ops_backup.storage_url_rewrite b, run r
WHERE b.run_id = r.id AND b.table_name = 'business_settings' AND b.location = 'upi_qr_image' AND b.row_id = t.id;

-- jsonb_set changes only business.upi_qr_image; every other key of the snapshot is kept as is.
UPDATE orders t SET invoice_snapshot = jsonb_set(t.invoice_snapshot, '{business,upi_qr_image}', to_jsonb(b.new_value), false)
FROM ops_backup.storage_url_rewrite b, run r
WHERE b.run_id = r.id AND b.table_name = 'orders' AND b.location = 'invoice_snapshot.business.upi_qr_image' AND b.row_id = t.id;

-- Postconditions: abort (nothing changes) unless all hold.
DO $$
DECLARE n bigint; rid uuid := (SELECT id FROM run);
BEGIN
    SELECT (SELECT count(*) FROM products WHERE starts_with(product_image, pg_temp.seoul_prefix()))
         + (SELECT count(*) FROM users WHERE starts_with(profile_picture, pg_temp.seoul_prefix()))
         + (SELECT count(*) FROM business_settings WHERE starts_with(upi_qr_image, pg_temp.seoul_prefix()))
         + (SELECT count(*) FROM orders WHERE starts_with(invoice_snapshot #>> '{business,upi_qr_image}', pg_temp.seoul_prefix()))
      INTO n;
    IF n > 0 THEN RAISE EXCEPTION 'Check failed: % Seoul value(s) remain', n; END IF;

    -- Every recorded row now holds exactly its new value.
    SELECT count(*) INTO n FROM ops_backup.storage_url_rewrite b
     WHERE b.run_id = rid AND NOT EXISTS (
        SELECT 1 FROM products t WHERE b.table_name = 'products' AND t.id = b.row_id AND t.product_image = b.new_value
        UNION ALL SELECT 1 FROM users t WHERE b.table_name = 'users' AND t.id = b.row_id AND t.profile_picture = b.new_value
        UNION ALL SELECT 1 FROM business_settings t WHERE b.table_name = 'business_settings' AND t.id = b.row_id AND t.upi_qr_image = b.new_value
        UNION ALL SELECT 1 FROM orders t WHERE b.table_name = 'orders' AND t.id = b.row_id
                                           AND t.invoice_snapshot #>> '{business,upi_qr_image}' = b.new_value);
    IF n > 0 THEN RAISE EXCEPTION 'Check failed: % recorded row(s) do not hold the new value', n; END IF;

    -- Object path (everything after the prefix) unchanged, byte for byte.
    SELECT count(*) INTO n FROM ops_backup.storage_url_rewrite
     WHERE run_id = rid
       AND substr(old_value, length(pg_temp.seoul_prefix()) + 1) IS DISTINCT FROM substr(new_value, length(pg_temp.mumbai_prefix()) + 1);
    IF n > 0 THEN RAISE EXCEPTION 'Check failed: % object path(s) changed', n; END IF;

    -- Frozen bills: nothing but business.upi_qr_image changed.
    SELECT count(*) INTO n FROM snapshot_rest s JOIN orders o ON o.id = s.id
     WHERE md5((o.invoice_snapshot #- '{business,upi_qr_image}')::text) <> s.rest_md5;
    IF n > 0 THEN RAISE EXCEPTION 'Check failed: % invoice snapshot(s) changed outside the QR URL', n; END IF;

    -- Effective privileges: no API role can reach the rollback record (direct, PUBLIC or inherited).
    SELECT count(*) INTO n FROM pg_roles
     WHERE rolname IN ('anon', 'authenticated')
       AND (has_schema_privilege(oid, 'ops_backup', 'USAGE') OR has_schema_privilege(oid, 'ops_backup', 'CREATE')
            OR has_table_privilege(oid, 'ops_backup.storage_url_rewrite', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'));
    IF n > 0 THEN RAISE EXCEPTION 'Check failed: % API role(s) can still reach ops_backup', n; END IF;

    RAISE NOTICE 'Storage URL rewrite OK: % value(s) changed, run_id %',
        (SELECT count(*) FROM ops_backup.storage_url_rewrite WHERE run_id = rid), rid;
END $$;

COMMIT;
