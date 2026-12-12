"""
Mumbai Storage integration check. MANUAL: run only with explicit approval (integration plan step I-4).

Uses the real backend storage code (SupabaseStorage + the PDF cache) against Mumbai with ONE
isolated test object per bucket, named "zz-integration-check-<timestamp>", and deletes both at
the end. It never touches existing objects, never prints the key, and needs no database.

    cd "D:\\data\\order management system\\oms backend"
    .venv\\Scripts\\python.exe scripts\\cutover\\mumbai_storage_check.py --confirm-mumbai

Checks: public image upload/URL/anonymous read; authenticated download; PDF cache miss -> store ->
hit in the private bucket; private PDF refused by public URL and without credentials; no public
URL for private objects; clean-up; cache miss after delete.
"""
import argparse
import getpass
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

MUMBAI_URL = "https://dharwtusxeribxiblvlo.supabase.co"
IMAGES_BUCKET, DOCUMENTS_BUCKET = "uploads", "documents"
# 1x1 transparent PNG and a minimal valid PDF.
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def run_checks(store, http_get, base_url, stamp):
    """Returns [(check, passed, detail)]. `store` is a SupabaseStorage already installed as the
    backend's provider; `http_get` is requests.get (no credentials)."""
    from utils import storage as facade
    from utils.storage_backends.base import StorageError

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))

    def refused(response):
        return getattr(response, "status_code", 0) != 200 and PDF not in (getattr(response, "content", b"") or b"")

    img = f"qr-codes/zz-integration-check-{stamp}.png"
    pdf_name = f"zz-integration-check-{stamp}.pdf"
    pdf = f"catalogue/{pdf_name}"
    created = []
    try:
        check("routing: images -> uploads, PDFs -> documents",
              store.bucket_for(img) == IMAGES_BUCKET and store.bucket_for(pdf) == DOCUMENTS_BUCKET)

        url = store.upload(img, PNG, "image/png")
        created.append(img)
        expected = f"{base_url}/storage/v1/object/public/{IMAGES_BUCKET}/{img}"
        check("image upload returns the public uploads URL", url.split("?")[0] == expected, img)
        r = http_get(url, timeout=20)
        check("image readable by public URL without credentials", getattr(r, "status_code", 0) == 200 and r.content == PNG)
        check("image download with server key", store.download(img) == PNG)

        check("PDF cache miss before the object exists", facade.read_cached_pdf(pdf_name, "catalogue") is None)
        stored = facade.save_pdf(PDF, pdf_name, "catalogue")
        created.append(pdf)
        check("PDF stored privately; a path is returned, not a URL", stored == pdf, stored)
        check("PDF cache hit with server key", facade.read_cached_pdf(pdf_name, "catalogue") == PDF)
        check("valid cached PDF is not overwritten", facade.save_pdf(PDF, pdf_name, "catalogue") == pdf)

        check("private PDF refused by public URL",
              refused(http_get(f"{base_url}/storage/v1/object/public/{DOCUMENTS_BUCKET}/{pdf}", timeout=20)))
        check("private PDF refused without credentials",
              refused(http_get(f"{base_url}/storage/v1/object/{DOCUMENTS_BUCKET}/{pdf}", timeout=20)))
        try:
            store.url(pdf)
            check("private object has no public URL", False)
        except StorageError:
            check("private object has no public URL", True)
    finally:
        for path in created:
            try:
                store.delete(path)
            except Exception as e:  # report, keep cleaning
                check(f"delete {path}", False, type(e).__name__)
    check("test objects deleted", not any(store.exists(p) for p in created))
    check("PDF cache miss after delete", facade.read_cached_pdf(pdf_name, "catalogue") is None)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--confirm-mumbai", action="store_true", help="required: confirms this touches Mumbai Storage")
    args = parser.parse_args()
    if not args.confirm_mumbai:
        parser.error("refusing to run without --confirm-mumbai")
    if not sys.stdin.isatty():
        parser.error("run in an interactive terminal (the key is typed into a hidden prompt)")

    import requests
    from utils import storage as facade
    from utils.storage_backends.supabase_backend import SupabaseStorage

    key = getpass.getpass("Mumbai service role key (hidden): ").strip()
    if not key:
        parser.error("no key entered")
    store = SupabaseStorage(MUMBAI_URL, key, IMAGES_BUCKET, 5 * 1024 * 1024, documents_bucket=DOCUMENTS_BUCKET)
    del key
    facade._provider = store  # the PDF cache functions use this provider
    results = run_checks(store, requests.get, MUMBAI_URL, time.strftime("%Y%m%d-%H%M%S"))
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    failed = sum(not ok for _, ok, _ in results)
    print(f"{len(results) - failed}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
