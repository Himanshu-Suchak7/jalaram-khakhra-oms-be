"""
Supabase Storage for production.

Two buckets, routed by folder:
    products/, profile-pictures/, qr-codes/  -> images bucket (SUPABASE_BUCKET, public)
    invoices/, catalogue/                    -> documents bucket (SUPABASE_DOCUMENTS_BUCKET, private)

When no documents bucket is configured, both use the images bucket: the Seoul single-bucket
layout, unchanged.

Reads are authenticated downloads with the server-side key (GET /object/<bucket>/<path>), which
work for private buckets. Public URLs exist only for images. The one exception keeps the old
Seoul path working: in single-bucket mode, if the key can't read through the authenticated
endpoint (an anon key), the file is fetched from its public URL as before. A separate private
documents bucket is never read through a public URL.
"""
from __future__ import annotations

import logging

import requests

from .base import (
    PRIVATE_CATEGORIES,
    ObjectExists,
    StorageConfigError,
    StorageError,
    StorageProvider,
    split_path,
)

logger = logging.getLogger(__name__)


def _api_status(exc: Exception) -> tuple[int | None, str]:
    """(HTTP status, lower-case text) from a storage3 StorageApiError or any exception."""
    status = getattr(exc, "status", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    text = " ".join(str(x) for x in (getattr(exc, "code", ""), getattr(exc, "message", ""), exc)).lower()
    return status, text


def _is_not_found(exc: Exception) -> bool:
    status, text = _api_status(exc)
    return status == 404 or "not_found" in text or "not found" in text


class SupabaseStorage(StorageProvider):
    name = "supabase"

    def __init__(
        self,
        url: str | None,
        key: str | None,
        bucket: str | None,
        max_image_bytes: int,
        client=None,
        *,
        documents_bucket: str | None = None,
    ):
        super().__init__(max_image_bytes)
        if not url or not key or not bucket:
            raise StorageConfigError(
                "Supabase storage is not configured (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SUPABASE_BUCKET)"
            )
        if client is None:
            from supabase import create_client  # imported only when production storage is used

            client = create_client(url, key)
        self._client = client
        self.bucket = bucket
        self.documents_bucket = documents_bucket or bucket
        # Single public bucket (Seoul layout): documents share the public images bucket.
        self.single_bucket = self.documents_bucket == self.bucket

    # -- routing ---------------------------------------------------------------------------

    def bucket_for(self, path: str) -> str:
        category, _name = split_path(path)
        return self.documents_bucket if category in PRIVATE_CATEGORIES else self.bucket

    def is_private(self, path: str) -> bool:
        category, _name = split_path(path)
        return category in PRIVATE_CATEGORIES and not self.single_bucket

    def _api(self, path: str):
        return self._client.storage.from_(self.bucket_for(path))

    # -- operations ------------------------------------------------------------------------

    def _put(self, path: str, data: bytes, content_type: str, overwrite: bool) -> str:
        options = {"content-type": content_type}
        if overwrite:
            options["upsert"] = "true"
        try:
            response = self._api(path).upload(path=path, file=data, file_options=options)
        except Exception as e:
            text = str(e).lower()
            if "already exists" in text or "duplicate" in text:
                raise ObjectExists(f"{path} already exists") from e
            raise StorageError(f"Supabase upload error: {e}") from e
        # supabase-py may return a dict-like error response
        if isinstance(response, dict) and response.get("error"):
            raise StorageError(f"Supabase upload error: {response}")
        if getattr(response, "error", None):
            raise StorageError(f"Supabase upload error: {response.error}")
        # Images: their public URL (stored in the database, as before). Private PDFs: the path.
        return path if self.is_private(path) else self.url(path)

    def url(self, path: str) -> str:
        """Public URL (images). Objects in a private documents bucket have none."""
        if self.is_private(path):
            raise StorageError(f"{path} is in the private bucket '{self.documents_bucket}' and has no public URL")
        return self._api(path).get_public_url(path)

    def exists(self, path: str) -> bool:
        category, name = split_path(path)
        try:
            res = self._api(path).list(category, {"search": name})
        except Exception as e:
            raise StorageError(f"Supabase list error: {e}") from e
        return bool(res) and any(f.get("name") == name for f in res)

    def download(self, path: str) -> bytes | None:
        """Authenticated download with the server-side key. None if the object doesn't exist."""
        try:
            return self._api(path).download(path)
        except Exception as e:
            not_found = _is_not_found(e)
            status, _text = _api_status(e)
            if self.single_bucket and (not_found or status in (400, 401, 403)):
                # Seoul compatibility: the single bucket is public. An anon key can't read through
                # the authenticated endpoint (and may get "not found" for objects it may not see),
                # so read it the way the app always has. Never used for a private documents bucket.
                return self._download_public(path)
            if not_found:
                return None
            raise StorageError(f"Supabase download error: {e}") from e

    def _download_public(self, path: str) -> bytes | None:
        try:
            resp = requests.get(self.url(path), timeout=20)
        except requests.RequestException as e:
            raise StorageError(f"Supabase download error: {e}") from e
        return resp.content if resp.ok else None

    def delete(self, path: str) -> bool:
        split_path(path)
        try:
            self._api(path).remove([path])
        except Exception as e:
            raise StorageError(f"Supabase delete error: {e}") from e
        return True
