"""
Storage tests: local provider (real temp folder), Supabase provider (mocked client, no network),
provider selection, the router-facing helpers, the PDF cache flow and the local file route.

Run from the backend folder:  python -m unittest discover -s tests -v
"""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# Development settings with a dummy local URL; nothing here opens a database connection.
os.environ.pop("VERCEL", None)
os.environ["APP_ENV"] = "development"
os.environ["DATABASE_URL"] = "postgresql://postgres:test@localhost:5432/oms-test-unused"
for _name in ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "WA_GATEWAY_URL"):
    os.environ[_name] = ""
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, HTTPException, UploadFile  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import utils.storage as storage_mod  # noqa: E402
from settings import DEVELOPMENT, PRODUCTION  # noqa: E402
from utils.storage_backends import (  # noqa: E402
    InvalidFile,
    InvalidStoragePath,
    LocalStorage,
    ObjectExists,
    StorageConfigError,
    StorageError,
    SupabaseStorage,
    split_path,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32
PDF_BYTES = b"%PDF-1.7\n%test\n%%EOF\n"
MAX = 1024 * 1024

BAD_PATHS = [
    "../settings.py", "products/../../settings.py", "products/..", "products/../a.png",
    "products/a/b.png", "products\\a.png", "/etc/passwd", "C:/Windows/win.ini", "products/a.png:stream",
    "products/.hidden.png", "products/CON.png", "products/nul.jpg", "products/a.png.", "products/a.exe",
    "products/a.svg", "products/a.html", "products/a.pdf", "invoices/a.png", "secrets/a.png", "a.png",
    "products/", "", "products/a\x00.png", "uploads/products/a.png",
]


def upload_file(data: bytes, filename: str, content_type: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=filename, headers={"content-type": content_type})


class PathValidationTests(unittest.TestCase):
    def test_valid_paths(self):
        for p in ["products/1f0c3f9e-aaaa-bbbb-cccc-000000000000.jpg", "profile-pictures/x.webp",
                  "qr-codes/176a0d7e_qr-code.jpeg", "invoices/INV-26-04-0005-ab12cd34ef.pdf",
                  "invoices/ORD-2604-0001-ab12cd34ef.pdf", "catalogue/catalogue-ab12cd34ef.pdf"]:
            self.assertEqual(split_path(p)[1], p.split("/")[1])

    def test_rejects_traversal_and_unsafe_names(self):
        for p in BAD_PATHS:
            with self.subTest(path=p), self.assertRaises(InvalidStoragePath):
                split_path(p)


class LocalStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "uploads"
        self.store = LocalStorage(self.root, "http://localhost:8000/uploads/", MAX)

    def tearDown(self):
        self.tmp.cleanup()

    def test_upload_retrieve_exists_url_delete(self):
        url = self.store.upload("products/a.png", PNG, "image/png")
        self.assertEqual(url, "http://localhost:8000/uploads/products/a.png")
        self.assertTrue((self.root / "products" / "a.png").is_file())
        self.assertTrue(self.store.exists("products/a.png"))
        self.assertEqual(self.store.download("products/a.png"), PNG)
        self.assertTrue(self.store.delete("products/a.png"))
        self.assertFalse(self.store.exists("products/a.png"))
        self.assertIsNone(self.store.download("products/a.png"))
        self.assertFalse(self.store.delete("products/a.png"))

    def test_overwrite_behaviour(self):
        self.store.upload("invoices/INV-1.pdf", PDF_BYTES, "application/pdf")
        with self.assertRaises(ObjectExists):
            self.store.upload("invoices/INV-1.pdf", PDF_BYTES + b"v2", "application/pdf")
        self.assertEqual(self.store.download("invoices/INV-1.pdf"), PDF_BYTES)
        self.store.upload("invoices/INV-1.pdf", PDF_BYTES + b"v2", "application/pdf", overwrite=True)
        self.assertEqual(self.store.download("invoices/INV-1.pdf"), PDF_BYTES + b"v2")
        leftovers = [p.name for p in (self.root / "invoices").iterdir() if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [])

    def test_all_categories(self):
        for path, data, ct in [("products/a.jpg", JPEG, "image/jpeg"), ("profile-pictures/a.webp", WEBP, "image/webp"),
                               ("qr-codes/a.png", PNG, "image/jpg" if False else "image/png"),
                               ("invoices/a.pdf", PDF_BYTES, "application/pdf"), ("catalogue/a.pdf", PDF_BYTES, "application/pdf")]:
            with self.subTest(path=path):
                self.store.upload(path, data, ct)
                self.assertEqual(self.store.download(path), data)

    def test_rejects_invalid_files(self):
        cases = [
            ("products/a.png", b"", "image/png"),                       # empty
            ("products/a.png", b"MZ\x90\x00" + b"\x00" * 60, "image/png"),  # executable bytes labelled png
            ("products/a.png", b"<svg onload=alert(1)>", "image/png"),  # script labelled png
            ("products/a.png", JPEG, "image/png"),                      # content/type mismatch
            ("products/a.png", PNG, "image/svg+xml"),                   # type not allowed
            ("products/a.jpg", PNG, "image/png"),                       # extension/content mismatch
            ("invoices/a.pdf", PNG, "application/pdf"),                 # not a PDF
            ("products/a.png", PNG + b"\x00" * MAX, "image/png"),       # too large
        ]
        for path, data, ct in cases:
            with self.subTest(path=path, ct=ct), self.assertRaises(InvalidFile):
                self.store.upload(path, data, ct)
        self.assertFalse(any(self.root.rglob("*.png")) if self.root.exists() else False)

    def test_path_traversal_never_touches_outside_files(self):
        secret = Path(self.tmp.name) / "secret.png"
        secret.write_bytes(PNG)
        for p in BAD_PATHS:
            with self.subTest(path=p):
                for op in (lambda: self.store.upload(p, PNG, "image/png"), lambda: self.store.download(p),
                           lambda: self.store.exists(p), lambda: self.store.delete(p), lambda: self.store.url(p)):
                    with self.assertRaises(InvalidStoragePath):
                        op()
        self.assertTrue(secret.is_file())
        self.assertIsNone(self.store.public_file("products/../secret.png"))

    def test_public_file_hides_private_categories(self):
        self.store.upload("products/a.png", PNG, "image/png")
        self.store.upload("invoices/INV-1.pdf", PDF_BYTES, "application/pdf")
        self.assertIsNotNone(self.store.public_file("products/a.png"))
        self.assertIsNone(self.store.public_file("invoices/INV-1.pdf"))
        self.assertIsNone(self.store.public_file("products/missing.png"))

    def test_never_contacts_supabase(self):
        with mock.patch("supabase.create_client", side_effect=AssertionError("Supabase used")), \
             mock.patch("utils.storage_backends.supabase_backend.requests.get", side_effect=AssertionError("network used")):
            self.store.upload("products/a.png", PNG, "image/png")
            self.store.download("products/a.png")
            self.store.exists("products/a.png")
            self.store.delete("products/a.png")


class SupabaseStorageTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.MagicMock()
        self.bucket = self.client.storage.from_.return_value
        # storage3 0.11 returns an UploadResponse (path, full_path), with no error attribute.
        self.bucket.upload.return_value = SimpleNamespace(path="x", full_path="uploads/x")
        self.bucket.get_public_url.side_effect = lambda p: f"https://ref.supabase.co/storage/v1/object/public/uploads/{p}"
        self.store = SupabaseStorage("https://ref.supabase.co", "service-key", "uploads", MAX, client=self.client)

    def test_upload_same_call_as_before(self):
        url = self.store.upload("products/a.png", PNG, "image/png")
        self.client.storage.from_.assert_called_with("uploads")
        self.bucket.upload.assert_called_once_with(path="products/a.png", file=PNG, file_options={"content-type": "image/png"})
        self.assertEqual(url, "https://ref.supabase.co/storage/v1/object/public/uploads/products/a.png")

    def test_overwrite_uses_upsert(self):
        self.store.upload("invoices/a.pdf", PDF_BYTES, "application/pdf", overwrite=True)
        _, kwargs = self.bucket.upload.call_args
        self.assertEqual(kwargs["file_options"], {"content-type": "application/pdf", "upsert": "true"})

    def test_already_exists_maps_to_object_exists(self):
        self.bucket.upload.side_effect = Exception("The resource already exists")
        with self.assertRaises(ObjectExists):
            self.store.upload("invoices/a.pdf", PDF_BYTES, "application/pdf")

    def test_error_responses(self):
        self.bucket.upload.return_value = {"error": "boom"}
        with self.assertRaises(StorageError):
            self.store.upload("products/a.png", PNG, "image/png")
        self.bucket.upload.return_value = None
        self.bucket.upload.side_effect = Exception("network down")
        with self.assertRaises(StorageError):
            self.store.upload("products/a.png", PNG, "image/png")

    def test_exists_uses_list_search(self):
        self.bucket.list.return_value = [{"name": "INV-1.pdf"}]
        self.assertTrue(self.store.exists("invoices/INV-1.pdf"))
        self.bucket.list.assert_called_with("invoices", {"search": "INV-1.pdf"})
        self.bucket.list.return_value = [{"name": "INV-10.pdf"}]
        self.assertFalse(self.store.exists("invoices/INV-1.pdf"))

    def test_download_is_authenticated(self):
        self.bucket.download.return_value = PDF_BYTES
        with mock.patch("utils.storage_backends.supabase_backend.requests.get") as get:
            self.assertEqual(self.store.download("invoices/INV-1.pdf"), PDF_BYTES)
            get.assert_not_called()
        self.bucket.download.assert_called_once_with("invoices/INV-1.pdf")

    def test_single_bucket_falls_back_to_public_url_like_before(self):
        # Seoul layout with an anon key: the authenticated endpoint refuses / hides the object.
        self.bucket.download.side_effect = FakeApiError("Object not found", "not_found", "404")
        resp = SimpleNamespace(ok=True, content=PDF_BYTES)
        with mock.patch("utils.storage_backends.supabase_backend.requests.get", return_value=resp) as get:
            self.assertEqual(self.store.download("invoices/INV-1.pdf"), PDF_BYTES)
        get.assert_called_once_with("https://ref.supabase.co/storage/v1/object/public/uploads/invoices/INV-1.pdf", timeout=20)
        with mock.patch("utils.storage_backends.supabase_backend.requests.get", return_value=SimpleNamespace(ok=False, content=b"")):
            self.assertIsNone(self.store.download("invoices/INV-2.pdf"))

    def test_delete(self):
        self.assertTrue(self.store.delete("products/a.png"))
        self.bucket.remove.assert_called_once_with(["products/a.png"])

    def test_same_validation_as_local(self):
        with self.assertRaises(InvalidFile):
            self.store.upload("products/a.png", b"MZ\x90\x00", "image/png")
        with self.assertRaises(InvalidStoragePath):
            self.store.upload("products/../a.png", PNG, "image/png")
        self.bucket.upload.assert_not_called()

    def test_missing_config_fails(self):
        for url, key, bucket in [(None, "k", "uploads"), ("https://x.supabase.co", None, "uploads"), ("https://x.supabase.co", "k", "")]:
            with self.subTest(url=url, key=key, bucket=bucket), self.assertRaises(StorageConfigError):
                SupabaseStorage(url, key, bucket, MAX, client=self.client)


class FakeApiError(Exception):
    """Shape of storage3's StorageApiError (message, code, status)."""

    def __init__(self, message, code, status):
        super().__init__(f"{{'statusCode': {status}, 'error': {code}, 'message': {message}}}")
        self.message, self.code, self.status = message, code, status


def cfg(**over):
    base = dict(LOCAL_STORAGE_DIR="uploads", LOCAL_STORAGE_BASE_URL="http://localhost:8000/uploads", MAX_UPLOAD_BYTES=MAX,
                SUPABASE_URL=None, SUPABASE_KEY=None, SUPABASE_SERVICE_ROLE_KEY=None, SUPABASE_BUCKET="uploads",
                SUPABASE_DOCUMENTS_BUCKET="")
    base.update(over)
    return SimpleNamespace(**base)


class ProviderSelectionTests(unittest.TestCase):
    def test_development_is_local(self):
        with mock.patch("supabase.create_client", side_effect=AssertionError("Supabase used")):
            store = storage_mod.build_storage(DEVELOPMENT, cfg(SUPABASE_URL="https://x.supabase.co", SUPABASE_SERVICE_ROLE_KEY="k"))
        self.assertIsInstance(store, LocalStorage)
        self.assertEqual(store.root, (storage_mod.BASE_DIR / "uploads").resolve())

    def test_production_is_supabase(self):
        with mock.patch("supabase.create_client", return_value=mock.MagicMock()) as create:
            store = storage_mod.build_storage(PRODUCTION, cfg(SUPABASE_URL="https://x.supabase.co", SUPABASE_SERVICE_ROLE_KEY="k"))
        self.assertIsInstance(store, SupabaseStorage)
        create.assert_called_once_with("https://x.supabase.co", "k")

    def test_production_without_config_never_falls_back_to_local(self):
        with self.assertRaises(StorageConfigError):
            storage_mod.build_storage(PRODUCTION, cfg())

    def test_unknown_env_rejected(self):
        with self.assertRaises(StorageConfigError):
            storage_mod.build_storage("staging", cfg())

    def test_upload_answers_503_when_production_storage_missing(self):
        with mock.patch.object(storage_mod, "_provider", None), \
             mock.patch.object(storage_mod, "settings", SimpleNamespace(APP_ENV=PRODUCTION, **vars(cfg()))):
            with self.assertRaises(HTTPException) as ctx:
                storage_mod.upload_image(upload_file(PNG, "a.png", "image/png"), "products")
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertIsNone(storage_mod.read_cached_pdf("INV-1.pdf", "invoices"))  # cache miss, no fallback
            with self.assertRaises(StorageConfigError):
                storage_mod.save_pdf(PDF_BYTES, "INV-1.pdf", "invoices")


class FacadeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LocalStorage(Path(self.tmp.name), "http://localhost:8000/uploads", MAX)
        self.patch = mock.patch.object(storage_mod, "_provider", self.store)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_upload_image_keeps_naming_convention(self):
        url = storage_mod.upload_image(upload_file(JPEG, "photo.JPEG", "image/jpg"), "products")
        name = url.rsplit("/", 1)[1]
        self.assertTrue(url.startswith("http://localhost:8000/uploads/products/"))
        self.assertRegex(name, r"^[0-9a-f-]{36}\.jpeg$")
        self.assertTrue(self.store.exists(f"products/{name}"))

    def test_upload_image_fixes_wrong_extension(self):
        url = storage_mod.upload_image(upload_file(PNG, "evil.php", "image/png"), "profile-pictures")
        self.assertTrue(url.endswith(".png"))

    def test_upload_image_rejections_are_400(self):
        for data, name, ct in [(b"MZ\x90\x00" * 10, "a.exe", "image/png"), (b"<svg/>", "a.svg", "image/png"),
                               (PNG, "a.png", "image/jpeg"), (PNG + b"\x00" * MAX, "big.png", "image/png"), (b"", "a.png", "image/png")]:
            with self.subTest(name=name), self.assertRaises(HTTPException) as ctx:
                storage_mod.upload_image(upload_file(data, name, ct), "products")
            self.assertEqual(ctx.exception.status_code, 400)
        self.assertFalse((Path(self.tmp.name) / "products").exists() and any((Path(self.tmp.name) / "products").iterdir()))

    def test_upload_image_rejects_unknown_folder(self):
        with self.assertRaises(HTTPException) as ctx:
            storage_mod.upload_image(upload_file(PNG, "a.png", "image/png"), "../outside")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_pdf_cache_save_and_read(self):
        self.assertIsNone(storage_mod.read_cached_pdf("INV-26-12-0001-abcdef1234.pdf", "invoices"))
        url = storage_mod.save_pdf(PDF_BYTES, "INV-26-12-0001-abcdef1234.pdf", "invoices")
        self.assertEqual(url, "invoices/INV-26-12-0001-abcdef1234.pdf")  # a storage path, not a public URL
        self.assertEqual(storage_mod.save_pdf(PDF_BYTES + b"x", "INV-26-12-0001-abcdef1234.pdf", "invoices"), url)  # kept
        self.assertEqual(storage_mod.read_cached_pdf("INV-26-12-0001-abcdef1234.pdf", "invoices"), PDF_BYTES)
        self.assertIsNone(storage_mod.read_cached_pdf("../../settings.py", "invoices"))

    def test_invoice_pdf_flow_generates_once_then_serves_cache(self):
        import routers.orders as orders
        invoice = {"invoice_number": "INV-26-12-0001", "items": [], "summary": {"grand_total": 10}}
        order = SimpleNamespace(order_number="ORD-2612-0001")
        with mock.patch.object(orders, "_invoice_data", return_value=invoice), \
             mock.patch.object(orders, "generate_invoice_pdf_content", return_value=PDF_BYTES) as gen:
            first, name1 = orders.invoice_pdf_bytes(None, order)
            second, name2 = orders.invoice_pdf_bytes(None, order)
        self.assertEqual((first, second, name1, name2), (PDF_BYTES, PDF_BYTES, "INV-26-12-0001.pdf", "INV-26-12-0001.pdf"))
        gen.assert_called_once()
        stored = list((Path(self.tmp.name) / "invoices").iterdir())
        self.assertEqual(len(stored), 1)
        self.assertRegex(stored[0].name, r"^INV-26-12-0001-[0-9a-f]{10}\.pdf$")

    def test_catalogue_pdf_flow_generates_once_then_serves_cache(self):
        import routers.catalogue as catalogue
        with mock.patch.object(catalogue, "catalogue_data", return_value={"v": 1, "sections": []}), \
             mock.patch.object(catalogue, "generate_catalogue_pdf_content", return_value=PDF_BYTES) as gen:
            self.assertEqual(catalogue.catalogue_pdf_bytes(None), PDF_BYTES)
            self.assertEqual(catalogue.catalogue_pdf_bytes(None), PDF_BYTES)
        gen.assert_called_once()
        self.assertRegex(next((Path(self.tmp.name) / "catalogue").iterdir()).name, r"^catalogue-[0-9a-f]{10}\.pdf$")


class LocalFileRouteTests(unittest.TestCase):
    def setUp(self):
        from routers import local_files
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LocalStorage(Path(self.tmp.name), "http://localhost:8000/uploads", MAX)
        self.store.upload("products/a.png", PNG, "image/png")
        self.store.upload("invoices/INV-1.pdf", PDF_BYTES, "application/pdf")
        (Path(self.tmp.name) / "products" / "note.txt").write_text("not an image")
        Path(self.tmp.name, "outside.png").write_bytes(PNG)
        self.patch = mock.patch.object(storage_mod, "_provider", self.store)
        self.patch.start()
        app = FastAPI()
        app.include_router(local_files.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_serves_public_image_with_safe_headers(self):
        r = self.client.get("/uploads/products/a.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, PNG)
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", r.headers["content-security-policy"])

    def test_never_serves_bills_other_files_or_traversal(self):
        for url in ["/uploads/invoices/INV-1.pdf", "/uploads/catalogue/x.pdf", "/uploads/products/note.txt",
                    "/uploads/products/missing.png", "/uploads/products/..%2Foutside.png", "/uploads/../outside.png",
                    "/uploads/products/%2e%2e%5coutside.png", "/uploads/secrets/a.png", "/uploads/products/CON.png"]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_route_is_inert_with_supabase_provider(self):
        with mock.patch.object(storage_mod, "_provider", mock.MagicMock(spec=SupabaseStorage)):
            self.assertEqual(self.client.get("/uploads/products/a.png").status_code, 404)


if __name__ == "__main__":
    unittest.main()
