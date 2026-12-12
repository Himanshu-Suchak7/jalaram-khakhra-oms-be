"""
Runs scripts/cutover/storage_url_rewrite_0[1-4]_*.sql against SYNTHETIC data in a throwaway local
PostgreSQL database (created and dropped here; oms-dev is never touched). Skipped if the local
server is not reachable.

Run from the backend folder:  python -m unittest tests.test_storage_url_rewrite -v
"""
import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

os.environ.pop("VERCEL", None)
os.environ["APP_ENV"] = "development"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg2  # noqa: E402

from settings import settings  # noqa: E402

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "cutover"
TEST_DB = "oms-url-rewrite-test"
SEOUL = "https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/uploads/"
MUMBAI = "https://dharwtusxeribxiblvlo.supabase.co/storage/v1/object/public/uploads/"


def local_database_url():
    """The local dev DATABASE_URL straight from .env.local: other test modules replace the
    environment variable with a dummy before this module runs."""
    env_file = Path(__file__).resolve().parents[1] / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    return settings.DATABASE_URL


def url_for(dbname):
    parts = urlsplit(local_database_url())
    if parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise unittest.SkipTest("DATABASE_URL is not local")
    return urlunsplit(parts._replace(path="/" + dbname))


def sql(name):
    return (SCRIPTS / name).read_text(encoding="utf-8")


SCHEMA = """
CREATE TABLE products (id uuid PRIMARY KEY, product_name text, product_image varchar(512), updated_at timestamptz NOT NULL);
CREATE TABLE users (id uuid PRIMARY KEY, name text, profile_picture varchar(512), updated_at timestamptz NOT NULL);
CREATE TABLE business_settings (id uuid PRIMARY KEY, upi_qr_image varchar(512) NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE orders (id uuid PRIMARY KEY, notes text, invoice_snapshot jsonb, updated_at timestamptz NOT NULL);
CREATE TABLE customers (id uuid PRIMARY KEY, customer_address varchar(512));
CREATE SCHEMA storage;
CREATE TABLE storage.objects (bucket_id text, name text);  -- minimal stand-in for Supabase's table
INSERT INTO storage.objects VALUES ('uploads', 'products/aaa.jpeg'), ('uploads', 'products/bbb.webp'),
    ('uploads', 'products/5f12aa35.jfif'), ('uploads', 'profile-pictures/u1.jpeg'), ('uploads', 'qr-codes/q1.png'),
    ('uploads', 'qr-codes/q-old.jpeg'), ('documents', 'invoices/INV-1.pdf');
"""

T0 = "2026-12-01T10:00:00+05:30"


def snapshot(qr):
    return {"business": {"name": "Jalaram ખાખરા", "upi_id": "shop@upi", "upi_qr_image": qr, "tax_rate": 5.0},
            "bill_to": {"name": "Synthetic Customer", "phone": "9000000000"},
            "items": [{"product_name": "Methi", "quantity_kg": 1.5, "line_total": 330.0}],
            "summary": {"grand_total": 330.0}}


class UrlRewriteSqlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.admin = psycopg2.connect(url_for("postgres"), connect_timeout=3)
        except psycopg2.OperationalError as e:
            raise unittest.SkipTest(f"local PostgreSQL not reachable: {e.__class__.__name__}")
        cls.admin.autocommit = True
        with cls.admin.cursor() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}"')
            c.execute(f'CREATE DATABASE "{TEST_DB}"')

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
        cls.admin.close()

    def setUp(self):
        self.db = psycopg2.connect(url_for(TEST_DB))
        self.db.autocommit = True
        self.notices = self.db.notices
        with self.db.cursor() as c:
            c.execute("DROP SCHEMA IF EXISTS ops_backup CASCADE; DROP SCHEMA IF EXISTS storage CASCADE; "
                      "DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            c.execute(SCHEMA)
        self.ids = {}
        self.seed()

    def tearDown(self):
        self.db.close()

    # -- data --------------------------------------------------------------------------------

    def add(self, table, key, **cols):
        rid = uuid.uuid4()
        self.ids[key] = rid
        cols = {"id": rid, **cols}
        if table != "customers":
            cols.setdefault("updated_at", T0)
        names = ", ".join(cols)
        marks = ", ".join(["%s"] * len(cols))
        vals = [json.dumps(v) if isinstance(v, dict) else (str(v) if isinstance(v, uuid.UUID) else v) for v in cols.values()]
        with self.db.cursor() as c:
            c.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", vals)

    def seed(self):
        self.add("products", "p_seoul_q", product_name="a", product_image=SEOUL + "products/aaa.jpeg?")
        self.add("products", "p_seoul", product_name="b", product_image=SEOUL + "products/bbb.webp")
        self.add("products", "p_jfif", product_name="c", product_image=SEOUL + "products/5f12aa35.jfif?")
        self.add("products", "p_null", product_name="d", product_image=None)
        self.add("products", "p_other_site", product_name="e", product_image="https://example.com/x.jpg")
        self.add("products", "p_other_bucket", product_name="f",
                 product_image="https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/public/other/x.jpg")
        self.add("products", "p_signed", product_name="g",
                 product_image="https://zjipfxvmbyasmizxmmqx.supabase.co/storage/v1/object/sign/uploads/products/x.jpg?token=t")
        self.add("products", "p_embedded", product_name="h",
                 product_image="https://cdn.example.com/fetch?u=" + SEOUL + "products/x.jpg")
        self.add("products", "p_relative", product_name="i", product_image="/uploads/products/x.png")
        self.add("products", "p_upper", product_name="j", product_image=SEOUL.upper() + "PRODUCTS/X.JPG")
        self.add("users", "u_seoul", name="Owner", profile_picture=SEOUL + "profile-pictures/u1.jpeg?")
        self.add("users", "u_null", name="Staff", profile_picture=None)
        self.add("business_settings", "b", upi_qr_image=SEOUL + "qr-codes/q1.png?")
        self.add("orders", "o_seoul", notes="n", invoice_snapshot=snapshot(SEOUL + "qr-codes/q-old.jpeg?"))
        self.add("orders", "o_null_snapshot", notes=None, invoice_snapshot=None)
        self.add("orders", "o_no_business", notes=None, invoice_snapshot={"items": [], "summary": {}})
        self.add("orders", "o_json_null_qr", notes=None, invoice_snapshot=snapshot(None))
        self.add("orders", "o_other_qr", notes=None, invoice_snapshot=snapshot("https://example.com/qr.png"))
        self.add("customers", "c1", customer_address="12 Market Road")

    def dump(self):
        out = {}
        with self.db.cursor() as c:
            for t, col in (("products", "product_image"), ("users", "profile_picture"),
                           ("business_settings", "upi_qr_image"), ("orders", "invoice_snapshot")):
                c.execute(f"SELECT id::text, {col}, updated_at FROM {t}")
                out.update({(t, r[0]): (r[1], r[2]) for r in c.fetchall()})
        return out

    def val(self, key):
        return next(v for (t, i), v in self.dump().items() if i == str(self.ids[key]))[0]

    def run_script(self, name):
        with self.db.cursor() as c:
            try:
                c.execute(sql(name))
            except psycopg2.Error:
                c.connection.rollback() if not c.connection.autocommit else c.execute("ROLLBACK")
                raise

    def statements(self, name):
        """Results of each statement of a read-only script (no dollar quoting in these files)."""
        results = []
        text = "\n".join(line for line in sql(name).splitlines() if not line.strip().startswith("--"))
        with self.db.cursor() as c:
            for stmt in [s.strip() for s in text.split(";") if s.strip()]:
                c.execute(stmt)
                results.append([d[0] for d in c.description] and c.fetchall())
        return results

    # -- tests -------------------------------------------------------------------------------

    def test_preflight_is_read_only_and_counts(self):
        before = self.dump()
        res = self.statements("storage_url_rewrite_01_preflight.sql")
        self.assertEqual(self.dump(), before)
        counts = {r[0]: r[1:] for r in res[0]}
        # (total, null, seoul_will_change, mumbai_already, other, seoul_with_?)
        self.assertEqual(counts["products.product_image"], (10, 1, 3, 0, 6, 2))
        self.assertEqual(counts["users.profile_picture"], (2, 1, 1, 0, 0, 1))
        self.assertEqual(counts["business_settings.upi_qr_image"], (1, 0, 1, 0, 0, 1))
        self.assertEqual(counts["orders.invoice_snapshot.business.upi_qr_image"], (5, 3, 1, 0, 1, 1))
        self.assertEqual(res[2], [(0,)])  # Seoul host nowhere else in snapshots
        scan = {(r[0], r[1]): r[3] for r in res[3]}
        self.assertEqual(scan[("products", "product_image")], 6)  # includes other bucket / signed / embedded
        self.assertEqual(scan[("customers", "customer_address")], 0)
        self.assertEqual(res[5], [(False,)])
        self.assertEqual(res[6], [(6, 0, 0)])  # every referenced object exists in Mumbai uploads

    def test_preflight_reports_object_missing_in_mumbai(self):
        with self.db.cursor() as c:
            c.execute("DELETE FROM storage.objects WHERE name = 'qr-codes/q-old.jpeg'")  # old QR of a frozen bill
        self.assertEqual(self.statements("storage_url_rewrite_01_preflight.sql")[6], [(6, 0, 1)])

    def test_apply_changes_exactly_the_prefix(self):
        before = self.dump()
        self.run_script("storage_url_rewrite_02_apply.sql")
        after = self.dump()
        self.assertEqual(self.val("p_seoul_q"), MUMBAI + "products/aaa.jpeg?")   # trailing ? kept
        self.assertEqual(self.val("p_seoul"), MUMBAI + "products/bbb.webp")
        self.assertEqual(self.val("p_jfif"), MUMBAI + "products/5f12aa35.jfif?")
        self.assertEqual(self.val("u_seoul"), MUMBAI + "profile-pictures/u1.jpeg?")
        self.assertEqual(self.val("b"), MUMBAI + "qr-codes/q1.png?")
        snap = self.val("o_seoul")
        self.assertEqual(snap, snapshot(MUMBAI + "qr-codes/q-old.jpeg?"))       # every other JSON value identical
        unchanged = ["p_null", "p_other_site", "p_other_bucket", "p_signed", "p_embedded", "p_relative", "p_upper",
                     "u_null", "o_null_snapshot", "o_no_business", "o_json_null_qr", "o_other_qr"]
        for key in unchanged:
            k = next(k for k in before if k[1] == str(self.ids[key]))
            self.assertEqual(after[k], before[k], key)
        self.assertEqual({k: v[1] for k, v in after.items()}, {k: v[1] for k, v in before.items()})  # updated_at untouched
        with self.db.cursor() as c:
            c.execute("SELECT count(*), count(*) FILTER (WHERE rolled_back_at IS NULL) FROM ops_backup.storage_url_rewrite")
            self.assertEqual(c.fetchone(), (6, 6))
        self.assertTrue(any("Storage URL rewrite OK: 6 value(s)" in n for n in self.db.notices))

    def test_verify_after_apply(self):
        self.run_script("storage_url_rewrite_02_apply.sql")
        res = self.statements("storage_url_rewrite_03_verify.sql")
        per_table = {r[0]: r[1:] for r in res[0]}
        self.assertEqual(per_table["products"], (0, 3, 3))
        self.assertEqual(per_table["orders"], (0, 1, 1))
        self.assertEqual(res[1], [])        # nothing edited since
        self.assertEqual(res[2], [(0,)])    # paths preserved
        self.assertEqual(len(res[4]), 5)
        self.assertEqual(res[5], [(6, 0, 0)])
        self.assertEqual(res[6], [])  # no API roles in this cluster

    def test_second_apply_refused_without_changes(self):
        self.run_script("storage_url_rewrite_02_apply.sql")
        snapshot_after_first = self.dump()
        with self.assertRaises(psycopg2.Error) as ctx:
            self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertIn("previous rewrite is recorded", str(ctx.exception))
        self.assertEqual(self.dump(), snapshot_after_first)

    def test_rollback_restores_exactly_and_spares_newer_edits(self):
        before = self.dump()
        self.run_script("storage_url_rewrite_02_apply.sql")
        with self.db.cursor() as c:  # a new product photo uploaded in Mumbai after cutover
            c.execute("UPDATE products SET product_image = %s WHERE id = %s", (MUMBAI + "products/new.jpg", str(self.ids["p_seoul"])))
        self.run_script("storage_url_rewrite_04_rollback.sql")
        after = self.dump()
        for k in before:
            if k[1] == str(self.ids["p_seoul"]):
                self.assertEqual(after[k][0], MUMBAI + "products/new.jpg")  # newer edit kept
            else:
                self.assertEqual(after[k], before[k])
        with self.db.cursor() as c:
            c.execute("SELECT count(*) FROM ops_backup.storage_url_rewrite WHERE rolled_back_at IS NULL")
            self.assertEqual(c.fetchone(), (1,))

    def test_apply_again_after_full_rollback(self):
        self.run_script("storage_url_rewrite_02_apply.sql")
        self.run_script("storage_url_rewrite_04_rollback.sql")
        self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertEqual(self.val("b"), MUMBAI + "qr-codes/q1.png?")
        self.run_script("storage_url_rewrite_04_rollback.sql")
        with self.assertRaises(psycopg2.Error) as ctx:
            self.run_script("storage_url_rewrite_04_rollback.sql")  # second rollback: nothing left
        self.assertIn("Nothing to roll back", str(ctx.exception))

    def test_apply_aborts_on_seoul_host_elsewhere_in_snapshot(self):
        snap = snapshot(SEOUL + "qr-codes/q.png?")
        snap["items"][0]["image"] = SEOUL + "products/aaa.jpeg?"
        self.add("orders", "o_extra", notes=None, invoice_snapshot=snap)
        before = self.dump()
        with self.assertRaises(psycopg2.Error) as ctx:
            self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertIn("outside business.upi_qr_image", str(ctx.exception))
        self.assertEqual(self.dump(), before)
        with self.db.cursor() as c:
            c.execute("SELECT to_regclass('ops_backup.storage_url_rewrite')")
            self.assertIsNone(c.fetchone()[0])  # the whole transaction rolled back, schema included

    def test_apply_aborts_if_mumbai_prefix_already_present(self):
        self.add("products", "p_mumbai", product_name="z", product_image=MUMBAI + "products/z.jpg")
        before = self.dump()
        with self.assertRaises(psycopg2.Error) as ctx:
            self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertIn("already use the Mumbai prefix", str(ctx.exception))
        self.assertEqual(self.dump(), before)

    def test_encoded_object_paths_are_matched_decoded(self):
        self.add("products", "p_encoded", product_name="k", product_image=SEOUL + "products/old%20photo%E0%AA%96.jpeg?")
        with self.db.cursor() as c:
            c.execute("INSERT INTO storage.objects VALUES ('uploads', 'products/old photoખ.jpeg')")
        self.assertEqual(self.statements("storage_url_rewrite_01_preflight.sql")[6], [(7, 1, 0)])
        self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertEqual(self.val("p_encoded"), MUMBAI + "products/old%20photo%E0%AA%96.jpeg?")  # stored form kept
        self.assertEqual(self.statements("storage_url_rewrite_03_verify.sql")[5], [(7, 1, 0)])
        with self.db.cursor() as c:
            c.execute("DELETE FROM storage.objects WHERE name LIKE 'products/old photo%'")
        self.assertEqual(self.statements("storage_url_rewrite_03_verify.sql")[5], [(7, 1, 1)])

    def test_apply_aborts_if_snapshot_changes_outside_qr(self):
        with self.db.cursor() as c:  # e.g. an unexpected trigger touching the frozen bill
            c.execute("""CREATE FUNCTION tamper() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                         NEW.invoice_snapshot := jsonb_set(NEW.invoice_snapshot, '{summary,grand_total}', '0'); RETURN NEW; END $$;
                         CREATE TRIGGER t BEFORE UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION tamper();""")
        before = self.dump()
        with self.assertRaises(psycopg2.Error) as ctx:
            self.run_script("storage_url_rewrite_02_apply.sql")
        self.assertIn("changed outside the QR URL", str(ctx.exception))
        self.assertEqual(self.dump(), before)

    def test_api_roles_have_no_effective_access_even_with_default_grants(self):
        created = []
        with self.admin.cursor() as c:
            for role in ("anon", "authenticated"):
                c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
                if not c.fetchone():
                    c.execute(f"CREATE ROLE {role} NOLOGIN")
                    created.append(role)
        try:
            with self.db.cursor() as c:  # like Supabase: new schemas and tables granted to the API roles
                c.execute("ALTER DEFAULT PRIVILEGES GRANT ALL ON SCHEMAS TO PUBLIC, anon, authenticated;"
                          "ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO PUBLIC, anon, authenticated;")
            self.run_script("storage_url_rewrite_02_apply.sql")
            rows = self.statements("storage_url_rewrite_03_verify.sql")[6]
            self.assertEqual([r[0] for r in rows], ["anon", "authenticated"])
            self.assertTrue(all(r[1:] == (False, False, False) for r in rows), rows)
            with self.db.cursor() as c:  # the role check uses real privileges: try as anon
                c.execute("SET ROLE anon")
                with self.assertRaises(psycopg2.Error):
                    c.execute("SELECT * FROM ops_backup.storage_url_rewrite")
                c.execute("RESET ROLE")
        finally:
            with self.db.cursor() as c:
                c.execute("RESET ROLE; ALTER DEFAULT PRIVILEGES REVOKE ALL ON SCHEMAS FROM PUBLIC, anon, authenticated;"
                          "ALTER DEFAULT PRIVILEGES REVOKE ALL ON TABLES FROM PUBLIC, anon, authenticated;"
                          "DROP OWNED BY anon, authenticated;")
            with self.admin.cursor() as c:
                for role in created:
                    c.execute(f"DROP ROLE {role}")


if __name__ == "__main__":
    unittest.main()
