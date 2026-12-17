"""Local filesystem storage for development. Never contacts Supabase or any network service."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

from .base import (
    PUBLIC_CATEGORIES,
    InvalidStoragePath,
    ObjectExists,
    StorageProvider,
    split_tenant_path,
)


class LocalStorage(StorageProvider):
    name = "local"

    def __init__(self, root: Path | str, base_url: str, max_image_bytes: int):
        super().__init__(max_image_bytes)
        self.root = Path(root).resolve()
        self.base_url = base_url.rstrip("/")

    def _file(self, path: str) -> Path:
        tenant_uuid, category, name = split_tenant_path(path)
        folder = (self.root / tenant_uuid / category).resolve() if tenant_uuid else (self.root / category).resolve()
        target = (folder / name).resolve()
        if target.parent != folder or not folder.is_relative_to(self.root):
            raise InvalidStoragePath("Invalid storage path")
        return target

    def _put(self, path: str, data: bytes, content_type: str, overwrite: bool) -> str:
        target = self._file(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".tmp-{uuid.uuid4().hex}")
        tmp.write_bytes(data)
        try:
            if overwrite:
                os.replace(tmp, target)
            else:
                try:
                    os.link(tmp, target)
                except FileExistsError:
                    raise ObjectExists(f"{path} already exists") from None
                except OSError:
                    try:
                        with open(target, "xb") as fh:
                            fh.write(data)
                    except FileExistsError:
                        raise ObjectExists(f"{path} already exists") from None
        finally:
            tmp.unlink(missing_ok=True)
        return self.url(path)

    def download(self, path: str) -> bytes | None:
        target = self._file(path)
        return target.read_bytes() if target.is_file() else None

    def exists(self, path: str) -> bool:
        return self._file(path).is_file()

    def delete(self, path: str) -> bool:
        try:
            self._file(path).unlink()
            return True
        except FileNotFoundError:
            return False

    def url(self, path: str) -> str:
        tenant_uuid, category, name = split_tenant_path(path)
        if tenant_uuid:
            return f"{self.base_url}/{tenant_uuid}/{category}/{name}"
        return f"{self.base_url}/{category}/{name}"

    def public_file(self, path: str) -> Path | None:
        """The file to serve over HTTP, or None. Private categories are never served here."""
        try:
            _tenant_uuid, category, _name = split_tenant_path(path)
            if category not in PUBLIC_CATEGORIES:
                return None
            target = self._file(path)
        except InvalidStoragePath:
            return None
        return target if target.is_file() else None

    def list_objects(self, prefix: str) -> list[str]:
        clean = str(prefix or "").strip("/").replace("\\", "/")
        base = (self.root / clean).resolve() if clean else self.root
        if not base.is_relative_to(self.root) or not base.exists():
            return []
        out = []
        for p in base.rglob("*"):
            if p.is_file() and not p.name.startswith(".tmp-"):
                out.append(p.relative_to(self.root).as_posix())
        return sorted(out)
