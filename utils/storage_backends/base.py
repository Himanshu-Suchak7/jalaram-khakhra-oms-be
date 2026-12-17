"""
Storage interface shared by every provider, plus the validation rules both providers enforce.

Tenant-scoped object path: "<tenant_uuid>/<category>/<file name>", e.g.
"550e8400-e29b-41d4-a716-446655440000/invoices/INV-26-04-0001-ab12cd34ef.pdf".
Legacy 2-segment paths "<category>/<file name>" remain readable for migration and compatibility.
"""
from __future__ import annotations

import os
import re
import uuid
from abc import ABC, abstractmethod

# Public image categories served via public bucket / local /uploads route.
PUBLIC_CATEGORIES = frozenset({"products", "profile-pictures", "qr-codes", "branding"})
# Private business documents: only accessed through authenticated backend endpoints / signed URLs.
PRIVATE_CATEGORIES = frozenset({
    "invoices",
    "orders",
    "catalogue",
    "catalogues",
    "delivery-notes",
    "receipts",
    "customers",
    "whatsapp",
    "exports",
    "uploads",
    "other",
})
CATEGORIES = PUBLIC_CATEGORIES | PRIVATE_CATEGORIES

PDF = "application/pdf"
IMAGE_EXTENSIONS = {
    "image/png": (".png",),
    "image/jpeg": (".jpg", ".jpeg"),
    "image/webp": (".webp",),
}
CONTENT_TYPE_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}
EXTENSION_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".pdf": PDF,
}
CATEGORY_TYPES = {
    **{c: frozenset(IMAGE_EXTENSIONS) for c in PUBLIC_CATEGORIES},
    **{c: frozenset({PDF, *IMAGE_EXTENSIONS}) for c in PRIVATE_CATEGORIES},
}
# Invoices & catalogues strictly accept PDF only.
CATEGORY_TYPES["invoices"] = frozenset({PDF})
CATEGORY_TYPES["catalogue"] = frozenset({PDF})
CATEGORY_TYPES["catalogues"] = frozenset({PDF})

MAX_PDF_BYTES = 50 * 1024 * 1024

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class StorageError(Exception):
    """A storage operation failed."""


class StorageConfigError(StorageError):
    """The provider for this environment is not configured. Never answered with another provider."""


class InvalidStoragePath(StorageError):
    """Path outside the allowed categories / unsafe file name / invalid tenant UUID."""


class InvalidFile(StorageError):
    """Rejected content: wrong type, empty, too large, or bytes that don't match the type."""


class ObjectExists(StorageError):
    """Upload without overwrite to a path that already holds a file."""


def normalize_content_type(content_type: str | None) -> str:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return CONTENT_TYPE_ALIASES.get(ct, ct)


def validate_tenant_uuid(tenant_id: str | uuid.UUID) -> str:
    raw = str(tenant_id or "").strip().lower()
    if not _UUID_RE.match(raw):
        raise InvalidStoragePath("Invalid tenant UUID in storage path")
    try:
        parsed = str(uuid.UUID(raw))
    except ValueError as e:
        raise InvalidStoragePath("Invalid tenant UUID in storage path") from e
    if parsed != raw:
        raise InvalidStoragePath("Invalid tenant UUID in storage path")
    return parsed


def split_tenant_path(path: str) -> tuple[str | None, str, str]:
    """
    Validate an object path and return (tenant_uuid_or_none, category, file_name).
    Accepts:
      - "<tenant_uuid>/<category>/<file name>" (tenant-scoped)
      - "<category>/<file name>" (legacy compatibility)
    """
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path or ":" in path:
        raise InvalidStoragePath("Invalid storage path")
    parts = path.split("/")
    if len(parts) == 3:
        tenant_seg, category, name = parts
        tenant_uuid = validate_tenant_uuid(tenant_seg)
    elif len(parts) == 2:
        tenant_uuid = None
        category, name = parts
    else:
        raise InvalidStoragePath("Invalid storage path")

    if category not in CATEGORIES:
        raise InvalidStoragePath("Unknown storage category")
    if not _NAME_RE.match(name) or ".." in name or name.endswith((".", " ")):
        raise InvalidStoragePath("Invalid file name")
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise InvalidStoragePath("Invalid file name")
    ext = os.path.splitext(name)[1].lower()
    if EXTENSION_TYPES.get(ext) not in CATEGORY_TYPES[category]:
        raise InvalidStoragePath("File type not allowed in this folder")
    return tenant_uuid, category, name


def split_path(path: str) -> tuple[str, str]:
    """Validate an object path and return (category, file name)."""
    _tenant_uuid, category, name = split_tenant_path(path)
    return category, name


def sniff_content_type(data: bytes) -> str | None:
    """The real type from the first bytes (never trust the client's label)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return PDF
    return None


def validate_content(category: str, data: bytes, content_type: str | None, max_image_bytes: int) -> str:
    """Check bytes against the category's allowed types; returns the normalized content type."""
    if not data:
        raise InvalidFile("The file is empty")
    ct = normalize_content_type(content_type)
    allowed = CATEGORY_TYPES[category]
    if ct not in allowed:
        raise InvalidFile("File type not allowed")
    limit = MAX_PDF_BYTES if ct == PDF else max_image_bytes
    if len(data) > limit:
        raise InvalidFile(f"File is too large (max {limit // (1024 * 1024)} MB)")
    if sniff_content_type(data) != ct:
        raise InvalidFile("File content does not match its type")
    return ct


class StorageProvider(ABC):
    """Every provider validates the same way; subclasses only move bytes."""

    name: str = "base"

    def __init__(self, max_image_bytes: int):
        self.max_image_bytes = int(max_image_bytes)

    def upload(self, path: str, data: bytes, content_type: str, *, overwrite: bool = False) -> str:
        """Store bytes; returns the object's URL or private path. Raises ObjectExists unless overwrite."""
        category, _name = split_path(path)
        ct = validate_content(category, data, content_type, self.max_image_bytes)
        if EXTENSION_TYPES[os.path.splitext(path)[1].lower()] != ct:
            raise InvalidFile("File extension does not match its content")
        return self._put(path, data, ct, overwrite)

    @abstractmethod
    def _put(self, path: str, data: bytes, content_type: str, overwrite: bool) -> str: ...

    @abstractmethod
    def download(self, path: str) -> bytes | None:
        """The object's bytes, or None if it doesn't exist."""

    @abstractmethod
    def exists(self, path: str) -> bool: ...

    @abstractmethod
    def delete(self, path: str) -> bool:
        """True if something was deleted."""

    @abstractmethod
    def url(self, path: str) -> str: ...

    def create_signed_url(self, path: str, expires_in: int = 300) -> str:
        return self.url(path)

    def list_objects(self, prefix: str) -> list[str]:
        return []
