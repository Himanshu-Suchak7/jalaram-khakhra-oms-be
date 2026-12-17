"""
Supabase Storage for production.

Two buckets, routed by category:
    products/, profile-pictures/, qr-codes/, branding/ -> images bucket (SUPABASE_BUCKET, public)
    invoices/, catalogues/, orders/, ...               -> documents bucket (SUPABASE_DOCUMENTS_BUCKET, private)

Object paths are tenant-isolated: "<tenant_uuid>/<category>/<filename>".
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
    split_tenant_path,
)

logger = logging.getLogger(__name__)


def _api_status(exc: Exception) -> tuple[int | None, str]:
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
            from supabase import create_client

            client = create_client(url, key)
        self._client = client
        self.bucket = bucket
        self.documents_bucket = documents_bucket or bucket
        self.single_bucket = self.documents_bucket == self.bucket

    def bucket_for(self, path: str) -> str:
        _tenant, category, _name = split_tenant_path(path)
        return self.documents_bucket if category in PRIVATE_CATEGORIES else self.bucket

    def is_private(self, path: str) -> bool:
        _tenant, category, _name = split_tenant_path(path)
        return category in PRIVATE_CATEGORIES and not self.single_bucket

    def _api(self, path: str):
        return self._client.storage.from_(self.bucket_for(path))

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
        if isinstance(response, dict) and response.get("error"):
            raise StorageError(f"Supabase upload error: {response}")
        if getattr(response, "error", None):
            raise StorageError(f"Supabase upload error: {response.error}")
        return path if self.is_private(path) else self.url(path)

    def url(self, path: str) -> str:
        """Public URL (images). Objects in a private documents bucket have none."""
        if self.is_private(path):
            raise StorageError(f"{path} is in the private bucket '{self.documents_bucket}' and has no public URL")
        return self._api(path).get_public_url(path)

    def create_signed_url(self, path: str, expires_in: int = 300) -> str:
        split_tenant_path(path)
        try:
            res = self._api(path).create_signed_url(path, int(expires_in))
        except Exception as e:
            raise StorageError(f"Supabase signed URL error: {e}") from e
        if isinstance(res, dict):
            signed = res.get("signedURL") or res.get("signedUrl") or res.get("signed_url")
            if signed:
                return signed
        raise StorageError("Failed to generate signed URL")

    def exists(self, path: str) -> bool:
        tenant_uuid, category, name = split_tenant_path(path)
        folder = f"{tenant_uuid}/{category}" if tenant_uuid else category
        try:
            res = self._api(path).list(folder, {"search": name})
        except Exception as e:
            raise StorageError(f"Supabase list error: {e}") from e
        return bool(res) and any(f.get("name") == name for f in res)

    def download(self, path: str) -> bytes | None:
        split_tenant_path(path)
        try:
            return self._api(path).download(path)
        except Exception as e:
            not_found = _is_not_found(e)
            status, _text = _api_status(e)
            if self.single_bucket and (not_found or status in (400, 401, 403)):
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
        split_tenant_path(path)
        try:
            self._api(path).remove([path])
        except Exception as e:
            raise StorageError(f"Supabase delete error: {e}") from e
        return True

    def list_objects(self, prefix: str) -> list[str]:
        clean = str(prefix or "").strip("/").replace("\\", "/")
        parts = [p for p in clean.split("/") if p]
        if not parts:
            return []
        category = parts[1] if len(parts) >= 2 else parts[0]
        bucket = self.documents_bucket if category in PRIVATE_CATEGORIES else self.bucket
        api = self._client.storage.from_(bucket)
        out: list[str] = []
        offset = 0
        limit = 100
        while True:
            try:
                rows = api.list(clean, {"limit": limit, "offset": offset}) or []
            except Exception as e:
                if _is_not_found(e):
                    return out
                raise StorageError(f"Supabase list error: {e}") from e
            for row in rows:
                name = row.get("name")
                if not name or name.startswith(".") or row.get("id") is None:
                    continue
                out.append(f"{clean}/{name}")
            if len(rows) < limit:
                break
            offset += limit
        return out
