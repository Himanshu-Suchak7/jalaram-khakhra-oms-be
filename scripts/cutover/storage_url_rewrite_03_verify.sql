-- =====================================================================================
-- Storage URL rewrite, step 3 of 4: VERIFY (read-only). Run after 02_apply.
-- =====================================================================================

-- 1. No Seoul storage prefix left in the four locations; Mumbai counts = what was recorded.
WITH p AS (SELECT 'https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/'::text AS seoul,
                  'https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/'::text AS mumbai),
v AS (
    SELECT 'products' AS table_name, product_image AS val FROM products
    UNION ALL SELECT 'users', profile_picture FROM users
    UNION ALL SELECT 'business_settings', upi_qr_image FROM business_settings
    UNION ALL SELECT 'orders', invoice_snapshot #>> '{business,upi_qr_image}' FROM orders
),
rec AS (
    SELECT table_name, count(*) AS recorded
    FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL GROUP BY table_name
)
SELECT v.table_name,
       count(*) FILTER (WHERE starts_with(val, p.seoul))  AS seoul_remaining,       -- expect 0
       count(*) FILTER (WHERE starts_with(val, p.mumbai)) AS mumbai_now,
       coalesce(max(rec.recorded), 0)                     AS rewritten_by_script   -- expect = mumbai_now
FROM v CROSS JOIN p LEFT JOIN rec ON rec.table_name = v.table_name
GROUP BY v.table_name ORDER BY v.table_name;

-- 2. Recorded rows whose current value is no longer the rewritten one (edited since): expect 0.
SELECT b.table_name, b.location, count(*) AS changed_since_rewrite
FROM ops_backup.storage_url_rewrite b
LEFT JOIN products t1 ON b.table_name = 'products' AND t1.id = b.row_id
LEFT JOIN users t2 ON b.table_name = 'users' AND t2.id = b.row_id
LEFT JOIN business_settings t3 ON b.table_name = 'business_settings' AND t3.id = b.row_id
LEFT JOIN orders t4 ON b.table_name = 'orders' AND t4.id = b.row_id
WHERE b.rolled_back_at IS NULL
  AND coalesce(t1.product_image, t2.profile_picture, t3.upi_qr_image, t4.invoice_snapshot #>> '{business,upi_qr_image}')
      IS DISTINCT FROM b.new_value
GROUP BY 1, 2;

-- 3. Object paths preserved (expect 0).
SELECT count(*) AS paths_changed
FROM ops_backup.storage_url_rewrite
WHERE rolled_back_at IS NULL
  AND substr(old_value, length('https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/') + 1)
      IS DISTINCT FROM substr(new_value, length('https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/') + 1);

-- 4. Seoul host anywhere in the public schema (expect only intentional leftovers, normally none).
SELECT c.table_name, c.column_name,
       (xpath('/row/n/text()', query_to_xml(format(
            'SELECT count(*) AS n FROM public.%I WHERE %I::text LIKE %L',
            c.table_name, c.column_name, '%zjipfxvmbyasmizxmmqx.supabase.co%'), false, true, '')))[1]::text::int
         AS rows_with_seoul_host
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
WHERE c.table_schema = 'public' AND c.data_type IN ('text', 'character varying', 'character', 'json', 'jsonb')
ORDER BY 3 DESC, 1, 2;

-- 5. Spot check: five rewritten values (object paths only, no customer data).
SELECT table_name, location, substr(new_value, length('https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/') + 1) AS object_path
FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL ORDER BY table_name, location LIMIT 5;

-- 6. (Supabase only.) Every rewritten URL points to an object in the Mumbai "uploads" bucket
--    (path matched as stored and percent-decoded, as in preflight step 7). Expect missing = 0.
WITH r AS (
    SELECT DISTINCT split_part(substr(new_value, length('https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/') + 1), '?', 1) AS raw_path
    FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL
),
refs AS (SELECT r.raw_path, (SELECT convert_from(string_agg(CASE WHEN m[1] IS NOT NULL THEN decode(m[1], 'hex') ELSE convert_to(m[2], 'UTF8') END,
                                    ''::bytea ORDER BY k), 'UTF8')
             FROM regexp_matches(r.raw_path, '%([0-9A-Fa-f]{2})|([^%]+|%)', 'g') WITH ORDINALITY AS x(m, k)) AS decoded_path FROM r)
SELECT count(*) AS referenced_objects,
       count(*) FILTER (WHERE refs.raw_path ~ '%[0-9A-Fa-f]{2}') AS encoded_paths,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM storage.objects o WHERE o.bucket_id = 'uploads'
                                          AND o.name IN (refs.raw_path, refs.decoded_path))) AS missing_in_mumbai_uploads
FROM refs;

-- 7. Effective privileges on the rollback record: every column must be false.
SELECT rolname,
       has_schema_privilege(oid, 'ops_backup', 'USAGE') AS schema_usage,
       has_schema_privilege(oid, 'ops_backup', 'CREATE') AS schema_create,
       has_table_privilege(oid, 'ops_backup.storage_url_rewrite', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') AS table_any
FROM pg_roles WHERE rolname IN ('anon', 'authenticated') ORDER BY rolname;
