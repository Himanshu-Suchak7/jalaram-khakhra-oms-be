-- =====================================================================================
-- Storage URL rewrite, step 1 of 4: PREFLIGHT (read-only). Safe to run any number of times.
-- Run against the MUMBAI database before 02_apply. Changes nothing.
--
-- Seoul prefix : https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/
-- Mumbai prefix: https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/
-- =====================================================================================

-- 1. The four known locations: how many values will change.
WITH p AS (SELECT 'https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/'::text AS seoul,
                  'https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/'::text AS mumbai),
v AS (
    SELECT 'products.product_image' AS location, product_image AS val FROM products
    UNION ALL SELECT 'users.profile_picture', profile_picture FROM users
    UNION ALL SELECT 'business_settings.upi_qr_image', upi_qr_image FROM business_settings
    UNION ALL SELECT 'orders.invoice_snapshot.business.upi_qr_image', invoice_snapshot #>> '{business,upi_qr_image}' FROM orders
)
SELECT v.location,
       count(*)                                                     AS rows_total,
       count(*) FILTER (WHERE val IS NULL)                          AS null_values,
       count(*) FILTER (WHERE starts_with(val, p.seoul))            AS seoul_prefix_will_change,
       count(*) FILTER (WHERE starts_with(val, p.mumbai))           AS mumbai_prefix_already,
       count(*) FILTER (WHERE val IS NOT NULL AND NOT starts_with(val, p.seoul)
                              AND NOT starts_with(val, p.mumbai))   AS other_values_unchanged,
       count(*) FILTER (WHERE starts_with(val, p.seoul) AND val LIKE '%?') AS seoul_with_trailing_question_mark
FROM v CROSS JOIN p
GROUP BY v.location
ORDER BY v.location;
-- Expect mumbai_prefix_already = 0 everywhere (02_apply refuses otherwise).

-- 2. Hosts of the values that will NOT change (unrelated URLs, other buckets, relative paths).
WITH p AS (SELECT 'https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/'::text AS seoul),
v AS (
    SELECT 'products.product_image' AS location, product_image AS val FROM products
    UNION ALL SELECT 'users.profile_picture', profile_picture FROM users
    UNION ALL SELECT 'business_settings.upi_qr_image', upi_qr_image FROM business_settings
    UNION ALL SELECT 'orders.invoice_snapshot.business.upi_qr_image', invoice_snapshot #>> '{business,upi_qr_image}' FROM orders
)
SELECT location, coalesce(substring(val from '^[a-z]+://[^/]+'), '(no host: ' || left(val, 20) || '…)') AS value_start, count(*)
FROM v CROSS JOIN p
WHERE val IS NOT NULL AND NOT starts_with(val, p.seoul)
GROUP BY 1, 2 ORDER BY 1, 2;

-- 3. Seoul host anywhere else inside invoice snapshots (02_apply refuses if this is not 0).
SELECT count(*) AS snapshots_with_seoul_host_outside_business_upi_qr_image
FROM orders
WHERE invoice_snapshot IS NOT NULL
  AND (invoice_snapshot #- '{business,upi_qr_image}')::text LIKE '%zjipfxvmbyasmizxmmqx.supabase.co%';

-- 4. Every text / JSON column in the public schema that mentions the Seoul host at all
--    (finds URL-bearing fields not in the list above). Read-only count per column.
SELECT c.table_name, c.column_name, c.data_type,
       (xpath('/row/n/text()', query_to_xml(format(
            'SELECT count(*) AS n FROM public.%I WHERE %I::text LIKE %L',
            c.table_name, c.column_name, '%zjipfxvmbyasmizxmmqx.supabase.co%'), false, true, '')))[1]::text::int
         AS rows_with_seoul_host
FROM information_schema.columns c
JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
WHERE c.table_schema = 'public'
  AND c.data_type IN ('text', 'character varying', 'character', 'json', 'jsonb')
ORDER BY rows_with_seoul_host DESC, c.table_name, c.column_name;
-- Expected non-zero rows only for the four known locations.

-- 5. Triggers on the four tables (a trigger could change updated_at or other data on UPDATE).
SELECT event_object_table AS table_name, trigger_name, action_timing, event_manipulation
FROM information_schema.triggers
WHERE event_object_schema = 'public' AND event_object_table IN ('products', 'users', 'business_settings', 'orders')
ORDER BY 1, 2;

-- 6. A previous run of 02_apply that was not rolled back (must be empty before applying).
SELECT to_regclass('ops_backup.storage_url_rewrite') IS NOT NULL AS backup_table_exists;

-- 7. (Supabase only; needs the storage schema.) Every object the Seoul URLs point to must exist in
--    the Mumbai "uploads" bucket, including OLD QR codes still referenced by frozen bills.
--    The object path is everything after the prefix up to "?". A path is matched as stored AND
--    percent-decoded ("old%20photo.jpg" -> object "old photo.jpg"); encoded_paths says how many
--    contain %XX. Read-only lookup in storage.objects. Expect missing_in_mumbai_uploads = 0.
WITH p AS (SELECT 'https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/'::text AS seoul),
v AS (
    SELECT product_image AS val FROM products
    UNION ALL SELECT profile_picture FROM users
    UNION ALL SELECT upi_qr_image FROM business_settings
    UNION ALL SELECT invoice_snapshot #>> '{business,upi_qr_image}' FROM orders
),
r AS (
    SELECT DISTINCT split_part(substr(val, length(p.seoul) + 1), '?', 1) AS raw_path
    FROM v CROSS JOIN p WHERE starts_with(val, p.seoul)
),
refs AS (SELECT r.raw_path, (SELECT convert_from(string_agg(CASE WHEN m[1] IS NOT NULL THEN decode(m[1], 'hex') ELSE convert_to(m[2], 'UTF8') END,
                                    ''::bytea ORDER BY k), 'UTF8')
             FROM regexp_matches(r.raw_path, '%([0-9A-Fa-f]{2})|([^%]+|%)', 'g') WITH ORDINALITY AS x(m, k)) AS decoded_path FROM r)
SELECT count(*) AS referenced_objects,
       count(*) FILTER (WHERE refs.raw_path ~ '%[0-9A-Fa-f]{2}') AS encoded_paths,
       count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM storage.objects o WHERE o.bucket_id = 'uploads'
                                          AND o.name IN (refs.raw_path, refs.decoded_path))) AS missing_in_mumbai_uploads
FROM refs;
