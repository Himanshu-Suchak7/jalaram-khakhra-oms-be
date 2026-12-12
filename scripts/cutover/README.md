# Storage URL rewrite: Seoul → Mumbai (database)

These scripts are prepared and tested on synthetic data only. **Never run them on Seoul.** On
Mumbai, run them only during the cutover (see `cutover/MUMBAI_CUTOVER_RUNBOOK.md`).

| Script | Kind | Purpose |
|---|---|---|
| `storage_url_rewrite_01_preflight.sql` | read-only | What will change, unrelated values, Seoul host anywhere else, triggers, objects missing in Mumbai |
| `storage_url_rewrite_02_apply.sql` | **one transaction** | Rewrite, record old values, self-check; aborts with no change on any failed check |
| `storage_url_rewrite_03_verify.sql` | read-only | Nothing left on Seoul, paths preserved, every referenced object exists in Mumbai |
| `storage_url_rewrite_04_rollback.sql` | one transaction | Restore exactly the recorded old values (skips rows edited after the rewrite) |

## What changes

The scripts touch only values that **start with**:

    https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/

That prefix becomes:

    https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/

The rewrite covers exactly four locations, the only ones the app writes storage URLs to:

| Location | Written by |
|---|---|
| `products.product_image` | product photo upload |
| `users.profile_picture` | profile photo upload |
| `business_settings.upi_qr_image` | QR upload in Settings |
| `orders.invoice_snapshot → business → upi_qr_image` (JSONB) | frozen copy of the QR at billing time |

Everything else stays as it is:
- The object path and the trailing `?` that supabase-py adds.
- NULLs, JSON `null`, other sites, other buckets, signed URLs, URLs that merely *contain* the
  prefix, relative paths, and every other key of the snapshot JSON.
- `updated_at`. Plain SQL bypasses the ORM, and preflight lists any triggers.

**No other URL-bearing fields were found in the code:**
- Bill and catalogue PDFs are never stored as URLs.
- WhatsApp sends PDF bytes.
- Customer address and notes are free text.

Preflight step 4 scans **every** text and JSON column in `public` for the Seoul host anyway, to
catch anything unexpected in the real data.

The old values are recorded in `ops_backup.storage_url_rewrite`. That schema is not exposed by
the Supabase API, anon and authenticated roles have no access to it, and RLS is on. Rollback
uses this record.

## Frozen bills (`invoice_snapshot`)

A delivered bill's snapshot freezes what was printed: business details, customer, items and
totals. The rewrite changes **only the host** of the QR image URL inside it.

- **The QR image is identical.** The Mumbai object has the same path and was verified
  byte-for-byte (SHA-256) during the storage migration. A re-rendered old bill shows exactly
  the same QR, even if it is an *older* QR than today's: all of `qr-codes/` was copied.
  Preflight step 7 and verify step 6 confirm every referenced object exists in Mumbai.
- **Everything else in the bill stays frozen:** name, address, GSTIN, items, rates and totals.
  Bill numbers and amounts do not change.
- **The PDF cache name changes.** It is a fingerprint of the bill data, which includes the URL.
  So the first download of each old bill after cutover renders a fresh PDF (about 5 s), and
  later downloads come from the private `documents` bucket. The 17 PDFs copied from Seoul are an
  archive the app will not read again. That is harmless.
- **Without the rewrite,** old bills would keep pointing at Seoul. Once Seoul is retired, their
  QR would render blank.

## Rollback

`04_rollback.sql` puts back the exact recorded value wherever the row still holds the
rewritten value. A row changed after the rewrite (for example, a new photo uploaded in Mumbai)
is left alone and listed. Restored URLs point at Seoul, so keep Seoul Storage until the
migration is signed off.

`02_apply.sql` refuses to run twice unless the earlier run was rolled back.

## Tests

`tests/test_storage_url_rewrite.py` runs all four scripts against synthetic rows in a throwaway
local database (`oms-url-rewrite-test`, created and dropped by the test). It includes a minimal
stand-in for `storage.objects`.

## Review notes (readiness review, 2026-12-12)

- **Effective privileges:** `02_apply` revokes access to the `ops_backup` schema **and** to the
  table from `PUBLIC`, `anon`, `authenticated` and `service_role`. It then checks with
  `has_schema_privilege` / `has_table_privilege` (direct, PUBLIC or inherited) and aborts if
  `anon` or `authenticated` can still reach it. This holds even with Supabase-style default grants
  on new schemas and tables; that case is tested, including a real `SET ROLE anon` that is refused.
  `03_verify` step 7 lists the same privileges, and every column must be `f`.
- **Frozen bills:** `02_apply` fingerprints each snapshot without the QR value before the update
  and aborts if anything else changed. That case is tested with a trigger that alters a total.
- **Object existence and URL-encoded paths:** the object path is the part after the prefix, up to
  `?`. It is looked up in `storage.objects` (bucket `uploads`) both as stored and percent-decoded
  (UTF-8), so `old%20photo.jpg` matches the object `old photo.jpg`. `encoded_paths` reports how
  many paths contain `%XX`. Stored URLs are never re-encoded: the rewrite keeps the suffix byte for byte.
- **`mumbai_storage_check.py`:** the integration check for Storage (plan step I-4). It uses one
  `zz-integration-check-*` object per bucket and deletes them afterwards. It needs
  `--confirm-mumbai` and a hidden key prompt. Its unit test is `tests/test_mumbai_storage_check.py`.
