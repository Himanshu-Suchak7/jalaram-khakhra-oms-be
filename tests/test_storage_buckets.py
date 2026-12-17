"""
Production storage routing (Mumbai two-bucket layout vs. Seoul single bucket), private PDF
retrieval, PDF cache robustness, provider selection and the WhatsApp payload. Supabase is an
in-memory fake that behaves like storage3 (public vs private buckets, anon vs service role key);
no network.

Run from the backend folder:  python -m unittest discover -s tests -t . -v
"""
import base64
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.pop("VERCEL", None)
os.environ["APP_ENV"] = "development"
os.environ["DATABASE_URL"] = "postgresql://postgres:test@localhost:5432/oms-test-unused"
for _name in ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "WA_GATEWAY_URL"):
    os.environ[_name] = ""
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402

import utils.storage as storage_mod  # noqa: E402
from settings import PRODUCTION  # noqa: E402
from utils.storage_backends import InvalidFile, StorageConfigError, StorageError, SupabaseStorage  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.7\n" + b"x" * 200 + b"\n%%EOF\n"
MAX = 1024 * 1024
URL = "https://dharwtusxeribxiblvlo.supabase.co"


class ApiError(Exception):
    def __init__(self, message, code, status):
        super().__init__(f"{{'statusCode': {status}, 'error': {code}, 'message': {message}}}")
        self.message, self.code, self.status = message, code, status


class FakeSupabase:
    """storage3-like client. Buckets: name -> {"public": bool, "objects": {path: bytes}}.
    key_role "service_role" can do anything; "anon" can't read through the authenticated
    endpoint (gets 'not found', like RLS hides rows) and can't write anywhere."""

    def __init__(self, buckets, key_role="service_role"):
        self.buckets = {n: {"public": pub, "objects": {}} for n, pub in buckets.items()}
        self.key_role = key_role
        self.calls = []  # (bucket, op, path)
        self.storage = SimpleNamespace(from_=self._from)

    def _from(self, name):
        if name not in self.buckets:
            raise AssertionError(f"unknown bucket {name}")
        return _Bucket(self, name)

    def objects(self, bucket):
        return self.buckets[bucket]["objects"]


class _Bucket:
    def __init__(self, sb, name):
        self.sb, self.name, self.b = sb, name, sb.buckets[name]

    def upload(self, path, file, file_options):
        self.sb.calls.append((self.name, "upload", path))
        if self.sb.key_role != "service_role":
            raise ApiError("new row violates row-level security policy", "Unauthorized", 403)
        if path in self.b["objects"] and file_options.get("upsert") != "true":
            raise ApiError("The resource already exists", "Duplicate", 409)
        self.b["objects"][path] = bytes(file)
        return SimpleNamespace(path=path)

    def download(self, path):
        self.sb.calls.append((self.name, "download", path))
        if self.sb.key_role != "service_role" or path not in self.b["objects"]:
            raise ApiError("Object not found", "not_found", "404")
        return self.b["objects"][path]

    def get_public_url(self, path):
        return f"{URL}/storage/v1/object/public/{self.name}/{path}?"

    def list(self, folder, options):
        self.sb.calls.append((self.name, "list", folder))
        return [{"name": p.split("/", 1)[1]} for p in self.b["objects"] if p.startswith(folder + "/") and options["search"] in p]

    def remove(self, paths):
        self.sb.calls.append((self.name, "remove", paths[0]))
        for p in paths:
            self.b["objects"].pop(p, None)


def public_get_for(sb):
    """requests.get replacement: serves only PUBLIC buckets by public URL (like Supabase)."""
    def get(url, timeout):
        sb.calls.append(("<public-url>", "GET", url))
        rest = url.split("/storage/v1/object/public/", 1)[1].rstrip("?")
        bucket, path = rest.split("/", 1)
        b = sb.buckets.get(bucket)
        if b and b["public"] and path in b["objects"]:
            return SimpleNamespace(ok=True, content=b["objects"][path])
        return SimpleNamespace(ok=False, content=b'{"error":"not found"}')
    return get


def mumbai(key_role="service_role"):
    sb = FakeSupabase({"uploads": True, "documents": False}, key_role)
    store = SupabaseStorage(URL, "service-key", "uploads", MAX, client=sb, documents_bucket="documents")
    return sb, store


def seoul(key_role="service_role"):
    sb = FakeSupabase({"uploads": True}, key_role)
    store = SupabaseStorage("https://zjipfxvmbyasmizxmmqx.supabase.co", "key", "uploads", MAX, client=sb)
    return sb, store


class RoutingTests(unittest.TestCase):
    def test_images_go_to_public_uploads_bucket(self):
        sb, store = mumbai()
        for folder in ("products", "profile-pictures", "qr-codes"):
            url = store.upload(f"{folder}/a.png", PNG, "image/png")
            self.assertEqual(url, f"{URL}/storage/v1/object/public/uploads/{folder}/a.png?")
            self.assertIn(f"{folder}/a.png", sb.objects("uploads"))
            self.assertTrue(store.exists(f"{folder}/a.png"))
            self.assertEqual(store.download(f"{folder}/a.png"), PNG)
            self.assertTrue(store.delete(f"{folder}/a.png"))
            self.assertNotIn(f"{folder}/a.png", sb.objects("uploads"))
        self.assertEqual(sb.objects("documents"), {})

    def test_pdfs_go_to_private_documents_bucket(self):
        sb, store = mumbai()
        for folder in ("invoices", "catalogue"):
            path = f"{folder}/x-0123456789.pdf"
            store.upload(path, PDF, "application/pdf")
            self.assertIn(path, sb.objects("documents"))
            self.assertNotIn(path, sb.objects("uploads"))
            self.assertTrue(store.exists(path))
            self.assertEqual(store.download(path), PDF)
            with self.assertRaises(StorageError):
                store.url(path)  # no public URL for a private object
            store.delete(path)
            self.assertNotIn(path, sb.objects("documents"))
        self.assertTrue(all(b == "documents" for b, op, p in sb.calls if p.startswith(("invoices", "catalogue"))))

    def test_private_pdf_never_read_by_public_url(self):
        sb, store = mumbai()
        with mock.patch("utils.storage_backends.supabase_backend.requests.get", side_effect=public_get_for(sb)) as get:
            store.upload("invoices/a.pdf", PDF, "application/pdf")
            self.assertEqual(store.download("invoices/a.pdf"), PDF)
            self.assertIsNone(store.download("invoices/missing.pdf"))
            get.assert_not_called()

    def test_private_bucket_with_anon_key_fails_closed(self):
        sb, store = mumbai(key_role="anon")
        sb.objects("documents")["invoices/a.pdf"] = PDF
        with mock.patch("utils.storage_backends.supabase_backend.requests.get", side_effect=public_get_for(sb)) as get:
            self.assertIsNone(store.download("invoices/a.pdf"))  # hidden: a cache miss, never a public read
            get.assert_not_called()

    def test_seoul_single_bucket_unchanged(self):
        sb, store = seoul()
        store.upload("invoices/a.pdf", PDF, "application/pdf")
        store.upload("products/a.png", PNG, "image/png")
        self.assertEqual(set(sb.objects("uploads")), {"invoices/a.pdf", "products/a.png"})
        self.assertTrue(store.url("invoices/a.pdf").endswith("/public/uploads/invoices/a.pdf?"))  # as before
        self.assertEqual(store.download("invoices/a.pdf"), PDF)

    def test_seoul_single_bucket_with_anon_key_reads_public_url_like_before(self):
        sb, store = seoul(key_role="anon")
        sb.objects("uploads")["invoices/a.pdf"] = PDF
        with mock.patch("utils.storage_backends.supabase_backend.requests.get", side_effect=public_get_for(sb)):
            self.assertEqual(store.download("invoices/a.pdf"), PDF)
            self.assertIsNone(store.download("invoices/missing.pdf"))

    def test_other_download_errors_are_raised(self):
        sb, store = mumbai()
        with mock.patch.object(_Bucket, "download", side_effect=ApiError("boom", "InternalError", 500)):
            with self.assertRaises(StorageError):
                store.download("invoices/a.pdf")


def prod_cfg(**over):
    base = dict(LOCAL_STORAGE_DIR="uploads", LOCAL_STORAGE_BASE_URL="http://localhost:8000/uploads", MAX_UPLOAD_BYTES=MAX,
                SUPABASE_URL=URL, SUPABASE_KEY=None, SUPABASE_SERVICE_ROLE_KEY="service", SUPABASE_BUCKET="uploads",
                SUPABASE_DOCUMENTS_BUCKET="documents")
    base.update(over)
    return SimpleNamespace(**base)


class ProviderConfigTests(unittest.TestCase):
    def build(self, **over):
        with mock.patch("supabase.create_client", return_value=FakeSupabase({"uploads": True, "documents": False})) as create:
            store = storage_mod.build_storage(PRODUCTION, prod_cfg(**over))
        return store, create

    def test_mumbai_two_buckets(self):
        store, create = self.build()
        self.assertEqual((store.bucket, store.documents_bucket, store.single_bucket), ("uploads", "documents", False))
        create.assert_called_once_with(URL, "service")

    def test_documents_bucket_unset_is_seoul_layout(self):
        for value in ("", "   ", None, "uploads"):
            with self.subTest(value=value):
                store, _ = self.build(SUPABASE_DOCUMENTS_BUCKET=value)
                self.assertEqual(store.documents_bucket, "uploads")
                self.assertTrue(store.single_bucket)

    def test_seoul_layout_keeps_anon_key_fallback(self):
        store, create = self.build(SUPABASE_DOCUMENTS_BUCKET="", SUPABASE_SERVICE_ROLE_KEY=None, SUPABASE_KEY="anon")
        create.assert_called_once_with(URL, "anon")

    def test_private_bucket_requires_service_role_key(self):
        with self.assertRaises(StorageConfigError) as ctx:
            self.build(SUPABASE_SERVICE_ROLE_KEY=None, SUPABASE_KEY="anon")
        self.assertIn("SUPABASE_SERVICE_ROLE_KEY", str(ctx.exception))
        self.assertNotIn("anon", str(ctx.exception).replace("anon key", ""))

    def test_missing_production_credentials(self):
        for over in (dict(SUPABASE_URL=None), dict(SUPABASE_SERVICE_ROLE_KEY=None, SUPABASE_DOCUMENTS_BUCKET=""),
                     dict(SUPABASE_BUCKET="")):
            with self.subTest(**over), self.assertRaises(StorageConfigError):
                self.build(**over)

    def test_missing_credentials_answer_503_and_never_use_local_disk(self):
        settings = SimpleNamespace(APP_ENV=PRODUCTION, **vars(prod_cfg(SUPABASE_SERVICE_ROLE_KEY=None)))
        with mock.patch.object(storage_mod, "_provider", None), mock.patch.object(storage_mod, "settings", settings), \
             mock.patch("utils.storage.LocalStorage", side_effect=AssertionError("local fallback")):
            with self.assertRaises(HTTPException) as ctx:
                storage_mod.upload_image(SimpleNamespace(file=__import__("io").BytesIO(PNG), filename="a.png",
                                                         content_type="image/png"), "products")
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertNotIn("service", ctx.exception.detail.lower().replace("service_role", ""))
            self.assertIsNone(storage_mod.read_cached_pdf("INV-1.pdf", "invoices"))

    def test_service_key_never_in_errors(self):
        sb, store = mumbai()
        with mock.patch.object(_Bucket, "download", side_effect=ApiError("boom", "InternalError", 500)):
            try:
                store.download("invoices/a.pdf")
            except StorageError as e:
                self.assertNotIn("service-key", str(e))


class PdfCacheTests(unittest.TestCase):
    def setUp(self):
        self.sb, self.store = mumbai()
        self.patch = mock.patch.object(storage_mod, "_provider", self.store)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def docs(self):
        return self.sb.objects("documents")

    def test_miss_then_hit(self):
        self.assertIsNone(storage_mod.read_cached_pdf("INV-1-aaaaaaaaaa.pdf", "invoices"))
        self.assertEqual(storage_mod.save_pdf(PDF, "INV-1-aaaaaaaaaa.pdf", "invoices"), "invoices/INV-1-aaaaaaaaaa.pdf")
        self.assertEqual(storage_mod.read_cached_pdf("INV-1-aaaaaaaaaa.pdf", "invoices"), PDF)

    def test_invalid_cached_pdfs_are_misses(self):
        for bad in (b"", b"%PDF-1.7\ncut short", b"<html>error</html>", b"\x00" * 50):
            with self.subTest(bad=bad[:12]):
                self.docs()["invoices/INV-2-bbbbbbbbbb.pdf"] = bad
                self.assertIsNone(storage_mod.read_cached_pdf("INV-2-bbbbbbbbbb.pdf", "invoices"))

    def test_invalid_cached_pdf_is_replaced(self):
        self.docs()["invoices/INV-3-cccccccccc.pdf"] = b""
        storage_mod.save_pdf(PDF, "INV-3-cccccccccc.pdf", "invoices")
        self.assertEqual(self.docs()["invoices/INV-3-cccccccccc.pdf"], PDF)

    def test_valid_cached_pdf_is_not_overwritten(self):
        other = PDF.replace(b"x", b"y")
        self.docs()["invoices/INV-4-dddddddddd.pdf"] = other
        storage_mod.save_pdf(PDF, "INV-4-dddddddddd.pdf", "invoices")
        self.assertEqual(self.docs()["invoices/INV-4-dddddddddd.pdf"], other)
        uploads = [c for c in self.sb.calls if c[1] == "upload"]
        self.assertEqual(len(uploads), 1)  # the first (refused) attempt only, no upsert

    def test_invalid_generated_pdf_never_stored(self):
        self.docs()["invoices/INV-5-eeeeeeeeee.pdf"] = b""
        for bad in (b"", b"not a pdf", b"%PDF-1.7 truncated"):
            with self.subTest(bad=bad), self.assertRaises(InvalidFile):
                storage_mod.save_pdf(bad, "INV-5-eeeeeeeeee.pdf", "invoices")
        self.assertEqual(self.docs()["invoices/INV-5-eeeeeeeeee.pdf"], b"")  # untouched

    def test_invoice_endpoint_flow_private_bucket(self):
        import routers.orders as orders
        invoice = {"invoice_number": "INV-26-12-0007", "items": [], "summary": {"grand_total": 10}}
        order = SimpleNamespace(order_number="ORD-2612-0007")
        with mock.patch.object(orders, "_invoice_data", return_value=invoice), \
             mock.patch.object(orders, "generate_invoice_pdf_content", return_value=PDF) as gen, \
             mock.patch("utils.storage_backends.supabase_backend.requests.get", side_effect=AssertionError("public URL")):
            first = orders.invoice_pdf_bytes(None, order)
            second = orders.invoice_pdf_bytes(None, order)
        self.assertEqual(first, second)
        self.assertEqual(first, (PDF, "INV-26-12-0007.pdf"))
        gen.assert_called_once()
        self.assertEqual([p.split("-")[0] for p in self.docs()], ["invoices/INV"])

    def test_invoice_endpoint_regenerates_over_broken_cache_entry(self):
        import routers.orders as orders
        invoice = {"invoice_number": "INV-26-12-0008", "items": []}
        order = SimpleNamespace(order_number="ORD-2612-0008")
        with mock.patch.object(orders, "_invoice_data", return_value=invoice), \
             mock.patch.object(orders, "generate_invoice_pdf_content", return_value=PDF):
            orders.invoice_pdf_bytes(None, order)
            path = next(iter(self.docs()))
            self.docs()[path] = b""  # broken entry
            self.assertEqual(orders.invoice_pdf_bytes(None, order)[0], PDF)
        self.assertEqual(self.docs()[path], PDF)

    def test_invalid_generated_invoice_is_an_error_not_served(self):
        import routers.orders as orders
        with mock.patch.object(orders, "_invoice_data", return_value={"invoice_number": "INV-9", "items": []}), \
             mock.patch.object(orders, "generate_invoice_pdf_content", return_value=b"<html>"):
            with self.assertRaises(HTTPException) as ctx:
                orders.invoice_pdf_bytes(None, SimpleNamespace(order_number="ORD-9"))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(self.docs(), {})

    def test_catalogue_flow_private_bucket(self):
        import routers.catalogue as catalogue
        with mock.patch.object(catalogue, "catalogue_data", return_value={"v": 2}), \
             mock.patch.object(catalogue, "generate_catalogue_pdf_content", return_value=PDF) as gen:
            self.assertEqual(catalogue.catalogue_pdf_bytes(None), PDF)
            self.assertEqual(catalogue.catalogue_pdf_bytes(None), PDF)
        gen.assert_called_once()
        self.assertTrue(next(iter(self.docs())).startswith("catalogue/catalogue-"))


class WhatsAppPayloadTests(unittest.TestCase):
    """The Node gateway contract: POST /send {phone, pdf_base64, file_name, caption}. Bytes, never a URL."""

    def setUp(self):
        self.sb, self.store = mumbai()
        self.patch = mock.patch.object(storage_mod, "_provider", self.store)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_bill_payload_from_private_bucket(self):
        import uuid
        import routers.whatsapp as wa
        from dependencies.auth import TenantContext
        tid = uuid.uuid4()
        ctx = TenantContext(
            user_id=uuid.uuid4(),
            tenant_id=tid,
            role="admin",
            is_super_admin=False,
            tenant_name="Test Shop",
            tenant_slug="test-shop",
            whatsapp_enabled=True,
            session_id=None,
        )
        db = mock.MagicMock()
        db.add.side_effect = lambda row: setattr(row, "created_at", __import__("datetime").datetime(2026, 12, 12))
        order = SimpleNamespace(id="o1", tenant_id=tid, customer_phone_number="9800000000", order_number="ORD-2612-0011")
        db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(
            id="u1", name="Owner", session_key=f"tenant-{tid}"
        )
        sent = {}

        def gateway(method, session_key, action_path, json=None, timeout=20):
            sent.update(method=method, session_key=session_key, path=action_path, json=json)
            return {"message_id": "m1"}

        obj_path = f"{tid}/invoices/INV-26-12-0011-0123456789.pdf"
        self.store.upload(obj_path, PDF, "application/pdf")
        with mock.patch.object(wa, "_get_order_or_404", return_value=order), \
             mock.patch.object(wa, "_gateway", side_effect=gateway), \
             mock.patch.object(wa, "invoice_pdf_bytes", wraps=lambda d, o: (self.store.download(obj_path), "INV-26-12-0011.pdf")):
            fn = getattr(wa.send_bill, "__wrapped__", wa.send_bill)
            fn(order_id="o1", payload=SimpleNamespace(caption="Bill"), db=db, current_user=ctx)
        self.assertEqual((sent["method"], sent["path"], sent["session_key"]), ("POST", "/send", f"tenant-{tid}"))
        self.assertEqual(set(sent["json"]), {"phone", "pdf_base64", "file_name", "caption"})
        self.assertEqual(base64.b64decode(sent["json"]["pdf_base64"]), PDF)
        self.assertEqual(sent["json"]["file_name"], "INV-26-12-0011.pdf")
        self.assertNotIn("http", str(sent["json"]))


if __name__ == "__main__":
    unittest.main()
