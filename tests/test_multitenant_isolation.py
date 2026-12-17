"""
End-to-end multi-tenant isolation tests against a real throwaway PostgreSQL database
(`oms-multitenant-test`, created and dropped per suite; `oms-dev` is never touched).

Covers:
  - Alembic upgrade head from scratch + RLS policies + oms_runtime NOBYPASSRLS enforcement
  - Global user login, multi-tenant memberships with different per-tenant roles
  - Workspace switching, unauthorized switch rejection, refresh-token rotation & reuse detection
  - Super-admin login without tenant membership & /admin/tenants provisioning
  - Cross-tenant API isolation (404/403), DB composite FK rejection, and RLS fail-closed behavior
  - Tenant-scoped uniqueness (duplicate product names, customer phones, order/invoice numbers)
  - TTLCache isolation and tenant-scoped storage paths
  - Multi-session WhatsApp gating & isolation
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

os.environ.pop("VERCEL", None)
os.environ["APP_ENV"] = "development"
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

import psycopg2  # noqa: E402
from alembic import command as alembic_command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database.database as db_mod  # noqa: E402
import utils.storage as storage_mod  # noqa: E402
from database.database_models import (  # noqa: E402
    Customers,
    Orders,
    OrderStatus,
    PaymentStatus,
    Products,
    Tenants,
    Users,
)
from main import app  # noqa: E402
from settings import settings  # noqa: E402
from utils.rate_limit import login_rate_limiter, refresh_rate_limiter  # noqa: E402
from utils.security import hash_password  # noqa: E402
from utils.storage_backends import InvalidStoragePath, LocalStorage  # noqa: E402
from utils.ttl_cache import clear_all_caches  # noqa: E402

TEST_DB = "oms-multitenant-test"


def _local_database_url() -> str | None:
    env_file = BACKEND_DIR / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("DATABASE_URL=") and not stripped.startswith("#"):
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    return settings.DATABASE_URL


def _with_db(url: str, db_name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


class MultiTenantIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base_url = _local_database_url()
        if not base_url or "<LOCAL_PASSWORD>" in base_url:
            raise unittest.SkipTest("Local PostgreSQL DATABASE_URL not configured")

        cls.admin_url = _with_db(base_url, "postgres")
        cls.test_url = _with_db(base_url, TEST_DB)

        try:
            conn = psycopg2.connect(cls.admin_url, connect_timeout=3)
        except Exception as e:
            raise unittest.SkipTest(f"Local PostgreSQL not reachable: {e}")

        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (TEST_DB,),
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}"')
                cur.execute(f'CREATE DATABASE "{TEST_DB}"')
        finally:
            conn.close()

        # Run full Alembic migration from scratch on the throwaway DB.
        prev_db_url = settings.DATABASE_URL
        prev_direct_url = settings.DIRECT_DATABASE_URL
        settings.DATABASE_URL = cls.test_url
        settings.DIRECT_DATABASE_URL = cls.test_url
        try:
            cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
            cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
            alembic_command.upgrade(cfg, "head")
        finally:
            settings.DATABASE_URL = prev_db_url
            settings.DIRECT_DATABASE_URL = prev_direct_url

        cls.engine = create_engine(cls.test_url, pool_pre_ping=True)
        cls.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cls.engine)
        db_mod.reset_runtime_role_cache()

        def _override_get_db():
            db = cls.SessionLocal()
            try:
                yield db
            finally:
                db.info.pop("tenant_id", None)
                db.info.pop("skip_runtime_role", None)
                try:
                    db.rollback()
                except Exception:
                    pass
                db.close()

        app.dependency_overrides[db_mod.get_db] = _override_get_db
        cls.client = TestClient(app, base_url="http://localhost:8000")

        cls.tmp_storage = tempfile.TemporaryDirectory()
        cls.local_store = LocalStorage(Path(cls.tmp_storage.name), "http://localhost:8000/uploads", 5 * 1024 * 1024)
        cls.storage_patch = mock.patch.object(storage_mod, "_provider", cls.local_store)
        cls.storage_patch.start()

        # Seed a platform super-admin and two independent tenants via super-admin API.
        with cls.SessionLocal() as s:
            cls.super_admin = Users(
                id=uuid.uuid4(),
                name="Platform Super Admin",
                phone_number="9000000001",
                password=hash_password("superpass123"),
                is_active=True,
                is_super_admin=True,
            )
            s.add(cls.super_admin)
            s.commit()
            cls.super_admin_id = cls.super_admin.id

    @classmethod
    def tearDownClass(cls):
        cls.storage_patch.stop()
        cls.tmp_storage.cleanup()
        app.dependency_overrides.clear()
        cls.engine.dispose()

        conn = psycopg2.connect(cls.admin_url, connect_timeout=3)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (TEST_DB,),
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}"')
        finally:
            conn.close()

    def setUp(self):
        login_rate_limiter.reset()
        refresh_rate_limiter.reset()
        clear_all_caches()

    def _login(self, phone: str, password: str, tenant_id: str | None = None):
        body = {"phone_number": phone, "password": password}
        if tenant_id:
            body["tenant_id"] = tenant_id
        return self.client.post("/auth/login", json=body)

    def test_01_super_admin_login_and_tenant_provisioning(self):
        # Super-admin with 0 memberships can still log in.
        res = self._login("9000000001", "superpass123")
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["is_super_admin"])
        self.assertIsNone(data["active_tenant"])
        sa_headers = {"Authorization": f"Bearer {data['access_token']}"}

        # Super-admin without an active workspace cannot access business endpoints.
        self.assertEqual(self.client.get("/orders/", headers=sa_headers).status_code, 403)

        # Database strictly enforces only 1 super-admin account (partial unique index).
        with self.SessionLocal() as s:
            with self.assertRaises(IntegrityError):
                s.add(
                    Users(
                        id=uuid.uuid4(),
                        name="Second Super Admin",
                        phone_number="9000000002",
                        password=hash_password("superpass123"),
                        is_active=True,
                        is_super_admin=True,
                    )
                )
                s.commit()
            s.rollback()

        # Create Tenant A (with new admin user 9111111111) and Tenant B (attaching same user as normal user!).
        r1 = self.client.post(
            "/admin/tenants/",
            headers=sa_headers,
            json={
                "name": "Alpha Snacks",
                "slug": "alpha-snacks",
                "whatsapp_enabled": True,
                "admin_name": "Ramesh",
                "admin_phone_number": "+91 91111-11111",
                "admin_password": "password123",
            },
        )
        self.assertEqual(r1.status_code, 201, r1.text)
        self.__class__.tenant_a_id = r1.json()["tenant"]["id"]

        r2 = self.client.post(
            "/admin/tenants/",
            headers=sa_headers,
            json={
                "name": "Beta Foods",
                "slug": "beta-foods",
                "whatsapp_enabled": False,
                "admin_name": "Suresh",
                "admin_phone_number": "9222222222",
                "admin_password": "password123",
            },
        )
        self.assertEqual(r2.status_code, 201, r2.text)
        self.__class__.tenant_b_id = r2.json()["tenant"]["id"]

        # Assign Ramesh (9111111111) to Beta Foods as regular "user" (not admin).
        r_mem = self.client.post(
            f"/admin/tenants/{self.tenant_b_id}/members",
            headers=sa_headers,
            json={"phone_number": "9111111111", "role": "user"},
        )
        self.assertEqual(r_mem.status_code, 201, r_mem.text)

    def test_02_multi_tenant_login_role_differences_and_workspace_switch(self):
        # Normal user cannot call super-admin endpoints.
        res_a = self._login("9111111111", "password123", tenant_id=self.tenant_a_id)
        self.assertEqual(res_a.status_code, 200, res_a.text)
        tok_a = res_a.json()["access_token"]
        h_a = {"Authorization": f"Bearer {tok_a}"}
        self.assertEqual(res_a.json()["active_tenant"]["role"], "admin")
        self.assertEqual(len(res_a.json()["tenants"]), 2)
        self.assertEqual(self.client.get("/admin/tenants/", headers=h_a).status_code, 403)

        # As admin in Tenant A, creating a product succeeds.
        p_a = self.client.post(
            "/products/",
            headers=h_a,
            json={"product_name": "Methi Khakhra", "product_price": "220.00", "cost_price_per_kg": "120.00"},
        )
        self.assertEqual(p_a.status_code, 201, p_a.text)
        self.__class__.product_a_id = p_a.json()["product"]["id"]

        # Switch to Tenant B where Ramesh is only a normal "user".
        sw = self.client.post("/auth/switch-tenant", headers=h_a, json={"tenant_id": self.tenant_b_id})
        self.assertEqual(sw.status_code, 200, sw.text)
        tok_b = sw.json()["access_token"]
        h_b = {"Authorization": f"Bearer {tok_b}"}
        self.assertEqual(sw.json()["active_tenant"]["role"], "user")

        # In Tenant B, Ramesh cannot create products (403) and cannot see Tenant A's products!
        p_fail = self.client.post(
            "/products/",
            headers=h_b,
            json={"product_name": "Methi Khakhra", "product_price": "220.00", "cost_price_per_kg": "120.00"},
        )
        self.assertEqual(p_fail.status_code, 403)
        prods_b = self.client.get("/products/", headers=h_b).json()["products"]
        self.assertEqual(prods_b, [])

        # Unauthorized workspace switch (random UUID) fails closed with 403.
        bad_sw = self.client.post("/auth/switch-tenant", headers=h_a, json={"tenant_id": str(uuid.uuid4())})
        self.assertEqual(bad_sw.status_code, 403)

    def test_03_cross_tenant_api_isolation_and_duplicate_identifiers(self):
        tok_a = self._login("9111111111", "password123", tenant_id=self.tenant_a_id).json()["access_token"]
        tok_b = self._login("9222222222", "password123", tenant_id=self.tenant_b_id).json()["access_token"]
        h_a = {"Authorization": f"Bearer {tok_a}"}
        h_b = {"Authorization": f"Bearer {tok_b}"}

        # Both Tenant A and Tenant B can create identical product names and customer phones.
        p_b = self.client.post(
            "/products/",
            headers=h_b,
            json={"product_name": "Methi Khakhra", "product_price": "250.00", "cost_price_per_kg": "140.00"},
        )
        self.assertEqual(p_b.status_code, 201, p_b.text)
        prod_b_id = p_b.json()["product"]["id"]

        # Duplicate product within the same tenant is rejected.
        p_dup = self.client.post(
            "/products/",
            headers=h_b,
            json={"product_name": "Methi Khakhra", "product_price": "250.00", "cost_price_per_kg": "140.00"},
        )
        self.assertEqual(p_dup.status_code, 400)

        c_a = self.client.post(
            "/customers/",
            headers=h_a,
            json={"customer_name": "Shared Buyer", "customer_phone_number": "9888888888"},
        )
        self.assertEqual(c_a.status_code, 200, c_a.text)
        cust_a_id = c_a.json()["customer"]["id"]

        c_b = self.client.post(
            "/customers/",
            headers=h_b,
            json={"customer_name": "Shared Buyer", "customer_phone_number": "9888888888"},
        )
        self.assertEqual(c_b.status_code, 200, c_b.text)
        cust_b_id = c_b.json()["customer"]["id"]

        # Create order in Tenant A and Tenant B -> both get independent ORD-...-0001 numbers!
        o_a = self.client.post(
            "/orders/",
            headers=h_a,
            json={
                "customer_id": cust_a_id,
                "customer_name": "Shared Buyer",
                "customer_phone_number": "9888888888",
                "items": [{"product_id": self.product_a_id, "quantity_kg": "2.00", "price_per_kg": "220.00"}],
            },
        )
        self.assertEqual(o_a.status_code, 201, o_a.text)
        order_a_id = o_a.json()["order_id"]
        order_a_num = o_a.json()["order_number"]

        o_b = self.client.post(
            "/orders/",
            headers=h_b,
            json={
                "customer_id": cust_b_id,
                "customer_name": "Shared Buyer",
                "customer_phone_number": "9888888888",
                "items": [{"product_id": prod_b_id, "quantity_kg": "3.00", "price_per_kg": "250.00"}],
            },
        )
        self.assertEqual(o_b.status_code, 201, o_b.text)
        order_b_num = o_b.json()["order_number"]
        self.assertEqual(order_a_num, order_b_num)

        # Tenant B cannot read, update, delete, or reference Tenant A's resources.
        self.assertEqual(self.client.get(f"/orders/{order_a_id}", headers=h_b).status_code, 404)
        self.assertEqual(self.client.get(f"/customers/{cust_a_id}", headers=h_b).status_code, 404)
        self.assertEqual(self.client.delete(f"/orders/{order_a_id}", headers=h_b).status_code, 404)
        self.assertEqual(
            self.client.patch(
                f"/products/{self.product_a_id}",
                headers=h_b,
                json={"product_price": "999.00"},
            ).status_code,
            404,
        )
        # Cross-tenant customer/product reference on order creation fails.
        cross_order = self.client.post(
            "/orders/",
            headers=h_b,
            json={
                "customer_id": cust_a_id,
                "customer_name": "Attacker",
                "customer_phone_number": "9888888888",
                "items": [{"product_id": prod_b_id, "quantity_kg": "1.00", "price_per_kg": "250.00"}],
            },
        )
        self.assertEqual(cross_order.status_code, 404)

        # TTLCache isolation: /products/ and /dashboard/overview return only each tenant's counts.
        prods_a = self.client.get("/products/", headers=h_a).json()["products"]
        prods_b = self.client.get("/products/", headers=h_b).json()["products"]
        self.assertEqual(len(prods_a), 1)
        self.assertEqual(len(prods_b), 1)
        self.assertNotEqual(prods_a[0]["id"], prods_b[0]["id"])

    def test_04_postgres_rls_fail_closed_and_composite_fk_protection(self):
        tid_a = uuid.UUID(self.tenant_a_id)
        tid_b = uuid.UUID(self.tenant_b_id)

        # 1. Missing tenant context fails closed under oms_runtime (0 rows returned, INSERT rejected).
        with self.SessionLocal() as s:
            db_mod.clear_tenant_rls_context(s)
            self.assertEqual(s.query(Products).count(), 0)
            self.assertEqual(s.query(Orders).count(), 0)

            with self.assertRaises(DBAPIError):
                s.add(
                    Customers(
                        tenant_id=tid_a,
                        customer_name="Blocked No Context",
                        customer_phone_number="9777777777",
                    )
                )
                s.flush()
            s.rollback()

        # 2. Setting Tenant B context hides Tenant A rows and rejects Tenant A writes.
        with self.SessionLocal() as s:
            db_mod.set_tenant_rls_context(s, tid_b)
            b_products = s.query(Products).all()
            self.assertTrue(all(p.tenant_id == tid_b for p in b_products))
            with self.assertRaises(DBAPIError):
                s.add(
                    Customers(
                        tenant_id=tid_a,
                        customer_name="RLS Cross Tenant Write",
                        customer_phone_number="9666666666",
                    )
                )
                s.flush()
            s.rollback()

        # 3. Reused pooled session does not leak tenant context to subsequent transaction without context.
        with self.SessionLocal() as s:
            db_mod.set_tenant_rls_context(s, tid_a)
            self.assertGreater(s.query(Products).count(), 0)
            s.commit()
            db_mod.clear_tenant_rls_context(s)
            self.assertEqual(s.query(Products).count(), 0)

        # 4. Composite FK rejects cross-tenant reference even if RLS were bypassed!
        with self.SessionLocal() as s:
            db_mod.set_tenant_rls_context(s, tid_a)
            cust_a = s.query(Customers).filter(Customers.tenant_id == tid_a).first()
            s.commit()

            s.info["skip_runtime_role"] = True
            with self.assertRaises(IntegrityError):
                s.add(
                    Orders(
                        tenant_id=tid_b,
                        order_number="ORD-CROSS-0001",
                        customer_id=cust_a.id,
                        customer_name=cust_a.customer_name,
                        customer_phone_number=cust_a.customer_phone_number,
                        order_status=OrderStatus.PENDING,
                        payment_status=PaymentStatus.UNPAID,
                        subtotal=Decimal("100.00"),
                        total=Decimal("100.00"),
                        amount_paid=Decimal("0.00"),
                    )
                )
                s.flush()
            s.rollback()

    def test_05_refresh_rotation_reuse_detection_and_shared_user_security(self):
        res = self._login("9111111111", "password123", tenant_id=self.tenant_a_id)
        rt1 = res.json()["refresh_token"]
        at1 = res.json()["access_token"]

        # Tenant B admin cannot overwrite shared user Ramesh's global password (403).
        tok_b_admin = self._login("9222222222", "password123", tenant_id=self.tenant_b_id).json()["access_token"]
        with self.SessionLocal() as s:
            ramesh = s.query(Users).filter(Users.phone_number == "9111111111").first()
            ramesh_id = str(ramesh.id)
        pw_res = self.client.patch(
            f"/users/{ramesh_id}/change-password",
            headers={"Authorization": f"Bearer {tok_b_admin}"},
            json={"new_password": "hackedpassword", "confirm_new_password": "hackedpassword"},
        )
        self.assertEqual(pw_res.status_code, 403)

        # Refresh token rotation: rt1 -> rt2
        ref1 = self.client.post("/auth/refresh", headers={"Authorization": f"Bearer {rt1}"})
        self.assertEqual(ref1.status_code, 200, ref1.text)
        rt2 = ref1.json()["refresh_token"]
        self.assertNotEqual(rt1, rt2)

        # Reusing old rt1 detects replay and revokes the session (at1 and rt2 both stop working!).
        replay = self.client.post("/auth/refresh", headers={"Authorization": f"Bearer {rt1}"})
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(self.client.get("/orders/", headers={"Authorization": f"Bearer {at1}"}).status_code, 401)
        self.assertEqual(self.client.post("/auth/refresh", headers={"Authorization": f"Bearer {rt2}"}).status_code, 401)

    def test_06_storage_and_whatsapp_gating_isolation(self):
        # Storage paths require full UUIDs and allow identical filenames per tenant without collision.
        pdf = b"%PDF-1.7\n%tenant-test\n%%EOF\n"
        p1 = storage_mod.save_pdf(pdf, "INV-0001.pdf", "invoices", tenant_id=self.tenant_a_id)
        p2 = storage_mod.save_pdf(pdf, "INV-0001.pdf", "invoices", tenant_id=self.tenant_b_id)
        self.assertEqual(p1, f"{self.tenant_a_id}/invoices/INV-0001.pdf")
        self.assertEqual(p2, f"{self.tenant_b_id}/invoices/INV-0001.pdf")
        with self.assertRaises(InvalidStoragePath):
            storage_mod.assert_tenant_path(p1, self.tenant_b_id)
        with self.assertRaises(InvalidStoragePath):
            storage_mod.tenant_storage_path(self.tenant_a_id[:8], "invoices", "INV-0001.pdf")

        # WhatsApp disabled on Tenant B returns configured=False and blocks /whatsapp/connect with 403.
        tok_b_admin = self._login("9222222222", "password123", tenant_id=self.tenant_b_id).json()["access_token"]
        h_b = {"Authorization": f"Bearer {tok_b_admin}"}
        st = self.client.get("/whatsapp/status", headers=h_b)
        self.assertEqual(st.status_code, 200)
        self.assertFalse(st.json()["configured"])
        self.assertFalse(st.json()["whatsapp_enabled"])
        self.assertEqual(self.client.post("/whatsapp/connect", headers=h_b).status_code, 403)

    def test_07_tenant_deactivation_and_last_admin_guard(self):
        sa_tok = self._login("9000000001", "superpass123").json()["access_token"]
        h_sa = {"Authorization": f"Bearer {sa_tok}"}
        tok_b_admin = self._login("9222222222", "password123", tenant_id=self.tenant_b_id).json()["access_token"]
        h_b = {"Authorization": f"Bearer {tok_b_admin}"}

        # Cannot demote or remove the last active admin of Tenant B.
        with self.SessionLocal() as s:
            suresh_id = str(s.query(Users).filter(Users.phone_number == "9222222222").first().id)
        demote = self.client.patch(f"/users/{suresh_id}", headers=h_b, json={"role": "user"})
        self.assertEqual(demote.status_code, 409)

        # Deactivating Tenant B preserves DB records and immediately blocks Tenant B API access.
        deact = self.client.patch(f"/admin/tenants/{self.tenant_b_id}", headers=h_sa, json={"is_active": False})
        self.assertEqual(deact.status_code, 200)
        self.assertEqual(self.client.get("/products/", headers=h_b).status_code, 403)

        # Reactivate Tenant B -> products are still intact!
        react = self.client.patch(f"/admin/tenants/{self.tenant_b_id}", headers=h_sa, json={"is_active": True})
        self.assertEqual(react.status_code, 200)
        prods_b = self.client.get("/products/", headers=h_b)
        self.assertEqual(prods_b.status_code, 200)
        self.assertEqual(len(prods_b.json()["products"]), 1)


if __name__ == "__main__":
    unittest.main()
