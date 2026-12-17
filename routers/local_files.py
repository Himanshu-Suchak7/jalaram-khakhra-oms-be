"""
Development only: serves locally stored public images at LOCAL_STORAGE_BASE_URL,
supporting both tenant-scoped (/uploads/{tenant_uuid}/{category}/{filename}) and
legacy (/uploads/{category}/{filename}) paths. Private document categories are never served here.
"""
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from utils.storage import get_storage
from utils.storage_backends import EXTENSION_TYPES, LocalStorage

router = APIRouter(include_in_schema=False)


def _serve_public_file(storage_path: str):
    storage = get_storage()
    if not isinstance(storage, LocalStorage):
        raise HTTPException(status_code=404, detail="Not found")
    target = storage.public_file(storage_path)
    if target is None:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        target,
        media_type=EXTENSION_TYPES[target.suffix.lower()],
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": "inline",
            "Cache-Control": "public, max-age=3600",
        },
    )


@router.get("/uploads/{tenant_id}/{category}/{filename}")
def serve_local_tenant_upload(tenant_id: str, category: str, filename: str):
    return _serve_public_file(f"{tenant_id}/{category}/{filename}")


@router.get("/uploads/{category}/{filename}")
def serve_local_upload(category: str, filename: str):
    return _serve_public_file(f"{category}/{filename}")
