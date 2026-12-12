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
    split_path,
)


class LocalStorage(StorageProvider):
    name = "local"

    def __init__(self, root: Path | str, base_url: str, max_image_bytes: int):
        super().__init__(max_image_bytes)
        self.root = Path(root).resolve()
        self.base_url = base_url.rstrip("/")

    def _file(self, path: str) -> Path:
        category, name = split_path(path)
        folder = (self.root / category).resolve()
        target = (folder / name).resolve()
        # Belt and braces after split_path: the resolved file must sit directly in its folder
        # (no symlink or junction leading elsewhere).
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
                os.replace(tmp, target)  # atomic swap
            else:
                try:
                    os.link(tmp, target)  # atomic "create only if absent"
                except FileExistsError:
                    raise ObjectExists(f"{path} already exists") from None
                except OSError:
                    # Filesystem without hard links: exclusive create instead.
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
        category, name = split_path(path)
        return f"{self.base_url}/{category}/{name}"

    def public_file(self, path: str) -> Path | None:
        """The file to serve over HTTP, or None. Bills and the catalogue are never served."""
        try:
            category, _name = split_path(path)
            if category not in PUBLIC_CATEGORIES:
                return None
            target = self._file(path)
        except InvalidStoragePath:
            return None
        return target if target.is_file() else None
