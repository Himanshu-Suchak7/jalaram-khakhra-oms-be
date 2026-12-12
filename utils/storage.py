"""
File storage used by the routers. The provider is chosen from APP_ENV, never guessed:

- development -> LocalStorage   (LOCAL_STORAGE_DIR, served at LOCAL_STORAGE_BASE_URL; no network)
- production  -> SupabaseStorage (SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY)
                  images (products/, profile-pictures/, qr-codes/) in SUPABASE_BUCKET (public),
                  PDFs (invoices/, catalogue/) in SUPABASE_DOCUMENTS_BUCKET (private);
                  documents bucket unset = everything in SUPABASE_BUCKET (Seoul layout)

If production storage is not configured, operations fail (uploads answer 503). They never fall
back to the local disk.

Object names are unchanged: images "<folder>/<uuid4><ext>", PDFs "<folder>/<file name>".
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile

from settings import BASE_DIR, DEVELOPMENT, PRODUCTION, settings
from utils.storage_backends import (
    IMAGE_EXTENSIONS,
    PDF,
    InvalidFile,
    InvalidStoragePath,
    LocalStorage,
    ObjectExists,
    StorageConfigError,
    StorageError,
    StorageProvider,
    SupabaseStorage,
    sniff_content_type,
)

logger = logging.getLogger(__name__)

_provider: StorageProvider | None = None
_lock = threading.Lock()


def build_storage(app_env: str, cfg) -> StorageProvider:
    """The provider for an environment. Raises StorageConfigError rather than picking another one."""
    if app_env == DEVELOPMENT:
        root = Path(cfg.LOCAL_STORAGE_DIR)
        if not root.is_absolute():
            root = BASE_DIR / root
        return LocalStorage(root, cfg.LOCAL_STORAGE_BASE_URL, cfg.MAX_UPLOAD_BYTES)
    if app_env == PRODUCTION:
        documents_bucket = (cfg.SUPABASE_DOCUMENTS_BUCKET or "").strip() or cfg.SUPABASE_BUCKET
        if documents_bucket != cfg.SUPABASE_BUCKET:
            # A private bucket can only be read and written with the server-side service role key.
            if not cfg.SUPABASE_SERVICE_ROLE_KEY:
                raise StorageConfigError(
                    f"SUPABASE_DOCUMENTS_BUCKET='{documents_bucket}' is private and needs SUPABASE_SERVICE_ROLE_KEY"
                )
            key = cfg.SUPABASE_SERVICE_ROLE_KEY
        else:
            key = cfg.SUPABASE_SERVICE_ROLE_KEY or cfg.SUPABASE_KEY  # Seoul single-bucket compatibility
        return SupabaseStorage(cfg.SUPABASE_URL, key, cfg.SUPABASE_BUCKET, cfg.MAX_UPLOAD_BYTES,
                               documents_bucket=documents_bucket)
    raise StorageConfigError(f"No storage provider for APP_ENV={app_env!r}")


def get_storage() -> StorageProvider:
    """Built once per process; a configuration error is raised again on every call (not cached)."""
    global _provider
    if _provider is None:
        with _lock:
            if _provider is None:
                _provider = build_storage(settings.APP_ENV, settings)
    return _provider


def _storage_or_503() -> StorageProvider:
    try:
        return get_storage()
    except StorageConfigError as e:
        logger.error("File storage unavailable: %s", e)
        raise HTTPException(status_code=503, detail="File storage is not configured")


# ---------------------------------------------------------------------------
# Images (products, profile pictures, UPI QR codes)
# ---------------------------------------------------------------------------

def upload_image(file: UploadFile, folder: str) -> str:
    """Validate and store an uploaded image; returns its URL (saved in the database as before)."""
    storage = _storage_or_503()
    try:
        # Read at most one byte past the limit, so a huge upload can't fill memory.
        data = file.file.read(storage.max_image_bytes + 1)
        detected = sniff_content_type(data)
        if detected not in IMAGE_EXTENSIONS:
            raise InvalidFile("Invalid image. Allowed: png, jpg, jpeg, webp")
        # Keep the uploaded extension when it matches the real type; otherwise use the real one.
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in IMAGE_EXTENSIONS[detected]:
            ext = IMAGE_EXTENSIONS[detected][0]
        path = f"{folder}/{uuid.uuid4()}{ext}"
        return storage.upload(path, data, file.content_type)
    except (InvalidFile, InvalidStoragePath) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except StorageError as e:
        logger.error("Image upload failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to upload image: {e}")
    finally:
        file.file.seek(0)


# ---------------------------------------------------------------------------
# Generated PDFs (bills in invoices/, catalogue in catalogue/): a cache keyed by file name.
# The file name carries a fingerprint of the PDF's contents, so a stored file never goes stale;
# the only thing that can be wrong with one is that it is broken (empty or cut short).
# ---------------------------------------------------------------------------

def is_valid_pdf(data: bytes | None) -> bool:
    """Non-empty, starts with the PDF signature and ends with an end-of-file marker."""
    return bool(data) and data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


def save_pdf(pdf_bytes: bytes, filename: str, folder: str) -> str:
    """Store a generated PDF and return its storage path ("invoices/<file>").

    - Refuses to store an invalid PDF (raises InvalidFile).
    - A valid PDF already stored under the same name is kept (no needless overwrite).
    - A broken stored PDF (empty, cut short) is replaced.
    Raises on storage failure: callers log it and still return the PDF to the user."""
    if not is_valid_pdf(pdf_bytes):
        raise InvalidFile("Generated PDF is not valid; not cached")
    storage = get_storage()
    path = f"{folder}/{filename}"
    try:
        storage.upload(path, pdf_bytes, PDF)
    except ObjectExists:
        existing = storage.download(path)
        if is_valid_pdf(existing):
            return path
        logger.warning("Replacing invalid cached PDF %s (%d bytes)", path, len(existing or b""))
        storage.upload(path, pdf_bytes, PDF, overwrite=True)
    return path


def read_cached_pdf(filename: str, folder: str) -> bytes | None:
    """The stored PDF, or None (missing, invalid, storage not configured, or storage error)."""
    try:
        data = get_storage().download(f"{folder}/{filename}")
    except StorageError as e:
        logger.warning("PDF cache read skipped (%s/%s): %s", folder, filename, e)
        return None
    if data is not None and not is_valid_pdf(data):
        logger.warning("Ignoring invalid cached PDF %s/%s (%d bytes)", folder, filename, len(data))
        return None
    return data


def delete_file(path: str) -> bool:
    """Remove a stored object. Not used by any endpoint yet."""
    return get_storage().delete(path)
