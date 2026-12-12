"""scripts/cutover/mumbai_storage_check.py against the in-memory Supabase fake (no network)."""
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.test_storage_buckets import URL, FakeSupabase, MAX
from utils import storage as facade
from utils.storage_backends.supabase_backend import SupabaseStorage

spec = importlib.util.spec_from_file_location(
    "mumbai_storage_check", Path(__file__).resolve().parents[1] / "scripts" / "cutover" / "mumbai_storage_check.py")
check_script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_script)


def anonymous_get(sb):
    """Like Supabase without credentials: public buckets by public URL only, 400 for the rest."""
    def get(url, timeout):
        if "/storage/v1/object/public/" in url:
            bucket, path = url.split("/storage/v1/object/public/", 1)[1].split("?")[0].split("/", 1)
            b = sb.buckets.get(bucket)
            if b and b["public"] and path in b["objects"]:
                return SimpleNamespace(status_code=200, ok=True, content=b["objects"][path])
        return SimpleNamespace(status_code=400, ok=False, content=b'{"error":"not found"}')
    return get


class MumbaiStorageCheckTests(unittest.TestCase):
    def run_with(self, documents_public):
        sb = FakeSupabase({"uploads": True, "documents": documents_public})
        store = SupabaseStorage(URL, "service-key", "uploads", MAX, client=sb, documents_bucket="documents")
        old = facade._provider
        facade._provider = store
        self.addCleanup(setattr, facade, "_provider", old)
        return sb, check_script.run_checks(store, anonymous_get(sb), URL, "20261212-000000")

    def test_all_checks_pass_on_correct_setup_and_clean_up(self):
        sb, results = self.run_with(documents_public=False)
        self.assertEqual([r for r in results if not r[1]], [])
        self.assertEqual(len(results), 13)
        self.assertEqual(sb.objects("uploads"), {})
        self.assertEqual(sb.objects("documents"), {})
        touched = {c[2] for c in sb.calls if c[0] in ("uploads", "documents") and c[1] in ("upload", "remove", "download")}
        self.assertTrue(all("zz-integration-check-" in p for p in touched), touched)  # writes and reads hit only the test objects

    def test_detects_a_public_documents_bucket(self):
        _, results = self.run_with(documents_public=True)
        failed = [r[0] for r in results if not r[1]]
        self.assertEqual(failed, ["private PDF refused by public URL"])

    def test_refuses_to_run_without_confirmation(self):
        import sys
        from unittest import mock
        with mock.patch.object(sys, "argv", ["x"]), self.assertRaises(SystemExit):
            check_script.main()


if __name__ == "__main__":
    unittest.main()
