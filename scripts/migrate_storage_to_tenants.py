"""
Idempotent, resumable migration of legacy 2-segment storage objects (<category>/<file>)
into the default tenant's directory (<tenant_uuid>/<category>/<file>), updating DB image URLs.

Usage:
  python -m scripts.migrate_storage_to_tenants --dry-run
  python -m scripts.migrate_storage_to_tenants --apply
"""
from __future__ import annotations

import argparse
import hashlib
import logging

from sqlalchemy.orm import Session

from database.database import SessionLocal, set_tenant_rls_context
from database.database_models import BusinessSettings, Products, Tenants, Users
from utils.storage import get_storage
from utils.storage_backends import PRIVATE_CATEGORIES, PUBLIC_CATEGORIES, StorageProvider
from utils.storage_backends.base import InvalidFile, InvalidStoragePath

logger = logging.getLogger("migrate_storage")
logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")

LEGACY_CATEGORIES = tuple(sorted(PUBLIC_CATEGORIES | PRIVATE_CATEGORIES))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _copy_if_needed(storage: StorageProvider, src_path: str, dst_path: str, dry_run: bool) -> tuple[bool, str]:
    src_bytes = storage.download(src_path)
    if src_bytes is None:
        return False, "source_missing"

    if storage.exists(dst_path):
        dst_bytes = storage.download(dst_path)
        if dst_bytes is not None and _sha256(dst_bytes) == _sha256(src_bytes):
            return True, "already_migrated"

    if dry_run:
        logger.info("[dry-run] Would copy %s (%d bytes) -> %s", src_path, len(src_bytes), dst_path)
        return True, "would_copy"

    # Re-upload with matching content-type inferred by extension
    ext = "." + src_path.rsplit(".", 1)[-1].lower()
    ct = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }.get(ext, "application/octet-stream")
    storage.upload(dst_path, src_bytes, ct, overwrite=True)
    verify_bytes = storage.download(dst_path)
    if verify_bytes is None or _sha256(verify_bytes) != _sha256(src_bytes):
        raise RuntimeError(f"Checksum mismatch after copying {src_path} -> {dst_path}")
    logger.info("Copied & verified %s -> %s (%d bytes)", src_path, dst_path, len(src_bytes))
    return True, "copied"


def _rewrite_url_segment(url: str | None, tenant_id: str, category: str) -> str | None:
    if not url:
        return url
    needle = f"/{category}/"
    tenant_needle = f"/{tenant_id}/{category}/"
    if tenant_needle in url or needle not in url:
        return url
    return url.replace(needle, tenant_needle, 1)


def migrate_storage(dry_run: bool = True) -> None:
    session: Session = SessionLocal()
    storage = get_storage()
    try:
        tenant = session.query(Tenants).order_by(Tenants.created_at.asc()).first()
        if not tenant:
            logger.info("No tenant found; nothing to migrate.")
            return
        tid = str(tenant.id)
        set_tenant_rls_context(session, tenant.id)
        logger.info("Target default tenant: %s (%s)", tenant.name, tid)

        # 1. Copy legacy objects found in storage
        for category in LEGACY_CATEGORIES:
            for obj_path in storage.list_objects(category):
                parts = obj_path.split("/")
                if len(parts) != 2:
                    continue
                _, name = parts
                try:
                    _copy_if_needed(storage, obj_path, f"{tid}/{category}/{name}", dry_run=dry_run)
                except (InvalidStoragePath, InvalidFile) as exc:
                    logger.warning("Skipping %s: %s", obj_path, exc)

        # 2. Update DB URLs on business_settings, products, users
        biz = session.query(BusinessSettings).filter(BusinessSettings.tenant_id == tenant.id).first()
        if biz:
            new_qr = _rewrite_url_segment(biz.upi_qr_image, tid, "qr-codes")
            new_logo = _rewrite_url_segment(biz.logo_url, tid, "branding")
            if new_qr != biz.upi_qr_image or new_logo != biz.logo_url:
                logger.info("Updating business_settings image URLs for tenant %s", tid)
                if not dry_run:
                    biz.upi_qr_image = new_qr
                    biz.logo_url = new_logo

        for prod in session.query(Products).filter(Products.tenant_id == tenant.id).all():
            new_img = _rewrite_url_segment(prod.product_image, tid, "products")
            if new_img != prod.product_image:
                logger.info("Updating product %s image URL", prod.id)
                if not dry_run:
                    prod.product_image = new_img

        for user in session.query(Users).all():
            new_pic = _rewrite_url_segment(user.profile_picture, tid, "profile-pictures")
            if new_pic != user.profile_picture:
                logger.info("Updating user %s profile picture URL", user.id)
                if not dry_run:
                    user.profile_picture = new_pic

        if not dry_run:
            session.commit()
            logger.info("Storage migration committed successfully (legacy files preserved).")
        else:
            session.rollback()
            logger.info("Dry run complete; no changes made.")
    finally:
        session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate legacy storage files into tenant UUID directory.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", default=True, help="Preview changes without modifying data")
    group.add_argument("--apply", action="store_true", help="Copy files and update DB URLs")
    args = parser.parse_args()
    migrate_storage(dry_run=not args.apply)
