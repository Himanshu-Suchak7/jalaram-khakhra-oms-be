-- =====================================================================================
-- Storage URL rewrite, step 4 of 4 (only if needed): ROLLBACK. One transaction.
-- Restores the exact old values recorded by 02_apply, for rows that still hold the rewritten
-- value. A row edited after the rewrite (e.g. a new product photo uploaded in Mumbai) is NOT
-- touched and is reported, so newer data is never overwritten.
-- Seoul objects must still exist for restored URLs to work (keep Seoul Storage until signed off).
-- =====================================================================================

BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';
LOCK TABLE products, users, business_settings, orders IN SHARE ROW EXCLUSIVE MODE;

DO $$ BEGIN
    IF to_regclass('ops_backup.storage_url_rewrite') IS NULL
       OR NOT EXISTS (SELECT 1 FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL) THEN
        RAISE EXCEPTION 'Nothing to roll back: no un-rolled-back rewrite is recorded.';
    END IF;
END $$;

CREATE TEMP TABLE restored (table_name text, row_id uuid, location text) ON COMMIT DROP;

WITH u AS (
    UPDATE products t SET product_image = b.old_value
    FROM ops_backup.storage_url_rewrite b
    WHERE b.rolled_back_at IS NULL AND b.table_name = 'products' AND b.location = 'product_image'
      AND b.row_id = t.id AND t.product_image = b.new_value
    RETURNING b.table_name, b.row_id, b.location)
INSERT INTO restored SELECT * FROM u;

WITH u AS (
    UPDATE users t SET profile_picture = b.old_value
    FROM ops_backup.storage_url_rewrite b
    WHERE b.rolled_back_at IS NULL AND b.table_name = 'users' AND b.location = 'profile_picture'
      AND b.row_id = t.id AND t.profile_picture = b.new_value
    RETURNING b.table_name, b.row_id, b.location)
INSERT INTO restored SELECT * FROM u;

WITH u AS (
    UPDATE business_settings t SET upi_qr_image = b.old_value
    FROM ops_backup.storage_url_rewrite b
    WHERE b.rolled_back_at IS NULL AND b.table_name = 'business_settings' AND b.location = 'upi_qr_image'
      AND b.row_id = t.id AND t.upi_qr_image = b.new_value
    RETURNING b.table_name, b.row_id, b.location)
INSERT INTO restored SELECT * FROM u;

WITH u AS (
    UPDATE orders t SET invoice_snapshot = jsonb_set(t.invoice_snapshot, '{business,upi_qr_image}', to_jsonb(b.old_value), false)
    FROM ops_backup.storage_url_rewrite b
    WHERE b.rolled_back_at IS NULL AND b.table_name = 'orders' AND b.location = 'invoice_snapshot.business.upi_qr_image'
      AND b.row_id = t.id AND t.invoice_snapshot #>> '{business,upi_qr_image}' = b.new_value
    RETURNING b.table_name, b.row_id, b.location)
INSERT INTO restored SELECT * FROM u;

UPDATE ops_backup.storage_url_rewrite b SET rolled_back_at = now()
FROM restored r
WHERE b.rolled_back_at IS NULL AND b.table_name = r.table_name AND b.row_id = r.row_id AND b.location = r.location;

DO $$ BEGIN
    RAISE NOTICE 'Rolled back % value(s). Left untouched because they changed after the rewrite: %',
        (SELECT count(*) FROM restored),
        (SELECT count(*) FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL);
END $$;

COMMIT;

-- Rows NOT rolled back (edited after the rewrite). Review by hand.
SELECT table_name, location, row_id, new_value AS value_written_by_rewrite
FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL ORDER BY 1, 2;
