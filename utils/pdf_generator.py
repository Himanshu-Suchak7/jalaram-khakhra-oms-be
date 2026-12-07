import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse

import httpx

from core.logger import get_logger
from settings import settings

logger = get_logger(__name__)

PDF_TEMPLATE_VERSION = 2


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _build_pdf_token(kind: str, data: dict, *, secret: str, ttl_seconds: int = 300) -> str:
    """kind is "invoice" or "catalogue"; the renderer opens the matching print page."""
    payload = {
        "v": 1,
        "exp": int(time.time()) + int(ttl_seconds),
        kind: data,
    }
    payload_raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    payload_b64 = _b64url_encode(payload_raw)
    sig_raw = hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(sig_raw)
    return f"{payload_b64}.{sig_b64}"


def generate_invoice_pdf_content(invoice_data: dict) -> bytes:
    """
    Generates PDF bytes from invoice data by rendering the frontend invoice HTML
    (so PDF output matches the web invoice UI).

    Requires:
    - Backend env: FRONTEND_BASE_URL, OMS_PDF_TOKEN_SECRET
    - Python deps: playwright (and chromium installed via `playwright install chromium`)
    """
    if not settings.OMS_PDF_TOKEN_SECRET:
        return None

    frontend_base = (settings.FRONTEND_BASE_URL or "").strip().rstrip("/")
    if not frontend_base:
        return None

    token = _build_pdf_token("invoice", invoice_data, secret=settings.OMS_PDF_TOKEN_SECRET)

    # On Vercel, Python can't start a browser (missing system libraries), so the frontend
    # renders the PDF (app/api/render-pdf, Chromium built for serverless).
    render_url = settings.PDF_RENDER_URL or (f"{frontend_base}/api/render-pdf" if os.environ.get("VERCEL") else None)
    if render_url:
        return _render_remote(render_url, token)

    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        logger.error("Playwright is not installed; set PDF_RENDER_URL to render PDFs remotely")
        return None

    url = f"{frontend_base}/invoice-pdf?token={urllib.parse.quote(token, safe='')}"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox", "--disable-setuid-sandbox"])
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.goto(url, wait_until="load", timeout=getattr(settings, "PDF_RENDER_TIMEOUT_MS", 30000))
            page.wait_for_selector("#invoice-root", timeout=getattr(settings, "PDF_RENDER_TIMEOUT_MS", 30000))
            # Ensure external assets (QR image, fonts) are loaded before printing.
            page.wait_for_load_state("networkidle", timeout=getattr(settings, "PDF_RENDER_TIMEOUT_MS", 30000))
            page.evaluate(
                """async () => {
                    const imgs = Array.from(document.images || []);
                    await Promise.all(imgs.map(img => {
                        if (img.complete) return Promise.resolve();
                        return new Promise(resolve => {
                            const done = () => resolve();
                            img.addEventListener('load', done, { once: true });
                            img.addEventListener('error', done, { once: true });
                        });
                    }));
                }"""
            )
            page.wait_for_timeout(150)
            pdf_bytes = page.pdf(
                format="A4",
                print_background=True,
                margin={"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"},
            )
            browser.close()
            return pdf_bytes
    except Exception as e:
        logger.error(f"Local PDF render failed: {e}")
        return None


def _render_remote(render_url: str, token: str):
    try:
        resp = httpx.post(render_url, json={"token": token}, timeout=60)
    except httpx.HTTPError as e:
        logger.error(f"PDF renderer unreachable ({render_url}): {e}")
        return None
    if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
        logger.error(f"PDF renderer failed: HTTP {resp.status_code} {resp.text[:200]}")
        return None
    return resp.content


def generate_catalogue_pdf_content(catalogue_data: dict):
    """
    Catalogue PDF bytes, always made by the frontend renderer (app/api/render-pdf), which
    hands the data to the /catalogue-pdf print page. Locally, run the frontend with
    CHROME_PATH set (FRONTEND_BASE_URL points at it).
    """
    if not settings.OMS_PDF_TOKEN_SECRET:
        logger.error("OMS_PDF_TOKEN_SECRET is not set")
        return None
    frontend_base = (settings.FRONTEND_BASE_URL or "").strip().rstrip("/")
    render_url = settings.PDF_RENDER_URL or (f"{frontend_base}/api/render-pdf" if frontend_base else None)
    if not render_url:
        logger.error("FRONTEND_BASE_URL is not set")
        return None
    token = _build_pdf_token("catalogue", catalogue_data, secret=settings.OMS_PDF_TOKEN_SECRET, ttl_seconds=120)
    return _render_remote(render_url, token)
