"""
File storage used by the routers. The provider is chosen from APP_ENV, never guessed:

- development -> LocalStorage   (LOCAL_STORAGE_DIR, served at LOCAL_STORAGE_BASE_URL; no network)
- production  -> SupabaseStorage (SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY)

Tenant-scoped object paths follow "<tenant_uuid>/<category>/<filename>".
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
    split_tenant_path,
    validate_tenant_uuid,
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
            if not cfg.SUPABASE_SERVICE_ROLE_KEY:
                raise StorageConfigError(
                    f"SUPABASE_DOCUMENTS_BUCKET='{documents_bucket}' is private and needs SUPABASE_SERVICE_ROLE_KEY"
                )
            key = cfg.SUPABASE_SERVICE_ROLE_KEY
        else:
            key = cfg.SUPABASE_SERVICE_ROLE_KEY or cfg.SUPABASE_KEY
        return SupabaseStorage(
            cfg.SUPABASE_URL,
            key,
            cfg.SUPABASE_BUCKET,
            cfg.MAX_UPLOAD_BYTES,
            documents_bucket=documents_bucket,
        )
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


def tenant_storage_path(tenant_id: str | uuid.UUID | None, folder: str, filename: str) -> str:
    """Construct and validate a tenant-scoped (or legacy) storage path."""
    if tenant_id is not None:
        tid = validate_tenant_uuid(tenant_id)
        path = f"{tid}/{folder}/{filename}"
    else:
        path = f"{folder}/{filename}"
    split_tenant_path(path)
    return path


def assert_tenant_path(path: str, tenant_id: str | uuid.UUID) -> str:
    """Ensure a stored path belongs strictly to `tenant_id`."""
    expected = validate_tenant_uuid(tenant_id)
    path_tid, _cat, _name = split_tenant_path(path)
    if path_tid != expected:
        raise InvalidStoragePath("Storage path does not belong to the active tenant")
    return path


def upload_image(file: UploadFile, folder: str, *, tenant_id: str | uuid.UUID | None = None) -> str:
    """Validate and store an uploaded image under the tenant's directory."""
    storage = _storage_or_503()
    try:
        data = file.file.read(storage.max_image_bytes + 1)
        detected = sniff_content_type(data)
        if detected not in IMAGE_EXTENSIONS:
            raise InvalidFile("Invalid image. Allowed: png, jpg, jpeg, webp")
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in IMAGE_EXTENSIONS[detected]:
            ext = IMAGE_EXTENSIONS[detected][0]
        path = tenant_storage_path(tenant_id, folder, f"{uuid.uuid4()}{ext}")
        return storage.upload(path, data, file.content_type)
    except (InvalidFile, InvalidStoragePath) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except StorageError as e:
        logger.error("Image upload failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to upload image: {e}")
    finally:
        file.file.seek(0)


def is_valid_pdf(data: bytes | None) -> bool:
    """Non-empty, starts with the PDF signature and ends with an end-of-file marker."""
    return bool(data) and data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


def save_pdf(
    pdf_bytes: bytes,
    filename: str,
    folder: str,
    *,
    tenant_id: str | uuid.UUID | None = None,
) -> str:
    """Store a generated PDF under the tenant's directory and return its storage path."""
    if not is_valid_pdf(pdf_bytes):
        raise InvalidFile("Generated PDF is not valid; not cached")
    storage = get_storage()
    path = tenant_storage_path(tenant_id, folder, filename)
    try:
        storage.upload(path, pdf_bytes, PDF)
    except ObjectExists:
        existing = storage.download(path)
        if is_valid_pdf(existing):
            return path
        logger.warning("Replacing invalid cached PDF %s (%d bytes)", path, len(existing or b""))
        storage.upload(path, pdf_bytes, PDF, overwrite=True)
    return path


def read_cached_pdf(
    filename: str,
    folder: str,
    *,
    tenant_id: str | uuid.UUID | None = None,
) -> bytes | None:
    """The stored PDF, or None (missing, invalid, storage not configured, or storage error)."""
    try:
        path = tenant_storage_path(tenant_id, folder, filename)
        data = get_storage().download(path)
    except StorageError as e:
        logger.warning("PDF cache read skipped (%s/%s): %s", folder, filename, e)
        return None
    if data is not None and not is_valid_pdf(data):
        logger.warning("Ignoring invalid cached PDF %s (%d bytes)", path, len(data))
        return None
    return data


def create_signed_url(path: str, *, tenant_id: str | uuid.UUID, expires_in: int = 300) -> str:
    """Generate a short-lived signed URL after asserting tenant ownership."""
    assert_tenant_path(path, tenant_id)
    return get_storage().create_signed_url(path, expires_in=expires_in)


def delete_file(path: str, *, tenant_id: str | uuid.UUID | None = None) -> bool:
    """Remove a stored object; when tenant_id is given, enforces tenant path ownership."""
    if tenant_id is not None:
        assert_tenant_path(path, tenant_id)
    return get_storage().delete(path)
