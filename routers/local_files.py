"""
Development only: serves locally stored public images (products, profile pictures, UPI QR
codes) at LOCAL_STORAGE_BASE_URL, like the public Supabase bucket does in production.

Bills (invoices/) and the catalogue (catalogue/) are never served here: the app reads them
through its logged-in endpoints (/orders/{id}/invoice.pdf, /catalogue/pdf). main.py only
mounts this router in development.
"""
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from utils.storage import get_storage
from utils.storage_backends import EXTENSION_TYPES, LocalStorage

router = APIRouter(include_in_schema=False)


@router.get("/uploads/{category}/{filename}")
def serve_local_upload(category: str, filename: str):
    storage = get_storage()
    if not isinstance(storage, LocalStorage):
        raise HTTPException(status_code=404, detail="Not found")
    target = storage.public_file(f"{category}/{filename}")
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
