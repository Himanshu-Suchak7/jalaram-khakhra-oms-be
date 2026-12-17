"""
App configuration, shared by FastAPI, Alembic and the scripts.

Where values come from:
- development (local PC): `.env.local` in this folder. Real OS environment variables still win
  over the file, and the guards below refuse anything that is not local.
- production (Vercel, or APP_ENV=production): only the environment variables the platform
  injects. No file is read.

APP_ENV picks the mode. When it is not set: production on Vercel (VERCEL is set),
development everywhere else. The mode is decided from the real environment before any
file is read, so a stray line in `.env.local` can't switch it.
"""
import ipaddress
import logging
import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent
LOCAL_ENV_FILE = BASE_DIR / ".env.local"

DEVELOPMENT = "development"
PRODUCTION = "production"

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PASSWORD_PLACEHOLDER = "<LOCAL_PASSWORD>"

logger = logging.getLogger("settings")


class ConfigError(RuntimeError):
    """Startup refused: the configuration could reach the wrong environment."""


def _resolve_app_env() -> str:
    raw = (os.environ.get("APP_ENV") or "").strip().lower()
    on_vercel = bool(os.environ.get("VERCEL"))
    if raw and raw not in (DEVELOPMENT, PRODUCTION):
        raise ConfigError(f"APP_ENV must be '{DEVELOPMENT}' or '{PRODUCTION}', got '{raw}'")
    if raw == DEVELOPMENT and on_vercel:
        raise ConfigError("APP_ENV=development is not allowed on Vercel")
    return raw or (PRODUCTION if on_vercel else DEVELOPMENT)


APP_ENV = _resolve_app_env()


def _host(url: Optional[str]) -> Optional[str]:
    """Hostname only (never the password), lower-case. None if the URL has no host."""
    if not url:
        return None
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _is_local_host(host: Optional[str]) -> bool:
    return host in LOCAL_HOSTS


def _is_private_host(host: Optional[str]) -> bool:
    """This PC or the home network (phones testing over Wi-Fi)."""
    if _is_local_host(host):
        return True
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=LOCAL_ENV_FILE if APP_ENV == DEVELOPMENT else None,
        env_file_encoding="utf-8",
        extra="forbid",
    )

    APP_ENV: str = APP_ENV

    DATABASE_URL: str = None
    DIRECT_DATABASE_URL: Optional[str] = None
    SECRET_KEY: Optional[str] = None
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    SUPABASE_URL: Optional[str] = None
    SUPABASE_KEY: Optional[str] = None
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None
    SUPABASE_BUCKET: str = "uploads"
    # Private bucket for bills and the catalogue (invoices/, catalogue/). Empty = keep them in
    # SUPABASE_BUCKET (the Seoul single-bucket layout). When set, SUPABASE_SERVICE_ROLE_KEY is required.
    SUPABASE_DOCUMENTS_BUCKET: str = ""

    # Write freeze for migrations: every request except GET / answers 503 (reads too, because
    # opening a bill can freeze it and cache its PDF). Set in Vercel, redeploy, wait for
    # in-flight requests to finish. Remove it to reopen.
    MAINTENANCE_MODE: bool = False
    # File storage. development: local folder (relative paths are inside this backend folder),
    # served at LOCAL_STORAGE_BASE_URL. production: Supabase (above); these two are ignored.
    LOCAL_STORAGE_DIR: str = "uploads"
    LOCAL_STORAGE_BASE_URL: str = "http://localhost:8000/uploads"
    # Largest image accepted (bytes). Vercel itself caps request bodies at about 4.5 MB.
    MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_POOL_PRE_PING: bool = True
    DB_RUNTIME_ROLE: Optional[str] = "oms_runtime"
    CANONICAL_HOST: Optional[str] = None
    CANONICAL_PORT: Optional[int] = None
    CANONICAL_SCHEME: str = "http"

    # PDF rendering (Playwright -> frontend invoice HTML)
    FRONTEND_BASE_URL: str = "http://localhost:3000"
    CORS_ORIGINS: str = ""
    OMS_PDF_TOKEN_SECRET: Optional[str] = None
    PDF_RENDER_TIMEOUT_MS: int = 30000
    PDF_TEMPLATE_VERSION: int = 2
    # Where to render bill PDFs. Empty: on Vercel use FRONTEND_BASE_URL/api/render-pdf,
    # elsewhere use local Playwright.
    PDF_RENDER_URL: Optional[str] = None

    # WhatsApp service (whatsapp/ folder, runs on Render): sends bills from the shop's own number
    WA_GATEWAY_URL: Optional[str] = None
    WA_GATEWAY_SECRET: Optional[str] = None

    @model_validator(mode="after")
    def _guard_environment(self):
        if (self.APP_ENV or "").strip().lower() != APP_ENV:
            raise ConfigError(
                f"APP_ENV in the config file ({self.APP_ENV}) does not match the real environment "
                f"({APP_ENV}). Set APP_ENV as a real environment variable instead."
            )
        if APP_ENV == DEVELOPMENT:
            self._guard_development()
        else:
            self._guard_production()
        return self

    def _guard_development(self) -> None:
        """Local PC: refuse anything that could reach production."""
        problems = []
        if not self.DATABASE_URL:
            problems.append(f"DATABASE_URL is not set (expected in {LOCAL_ENV_FILE.name})")
        elif PASSWORD_PLACEHOLDER in self.DATABASE_URL:
            problems.append(f"DATABASE_URL still contains {PASSWORD_PLACEHOLDER}: put your local postgres password in {LOCAL_ENV_FILE.name}")
        elif not _is_local_host(_host(self.DATABASE_URL)):
            problems.append(f"DATABASE_URL must point at local PostgreSQL, not '{_host(self.DATABASE_URL)}'")
        if self.DIRECT_DATABASE_URL and not _is_local_host(_host(self.DIRECT_DATABASE_URL)):
            problems.append(f"DIRECT_DATABASE_URL must be empty or local, not '{_host(self.DIRECT_DATABASE_URL)}'")
        # Storage stays off until the local storage adapter exists.
        for name in ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY"):
            if getattr(self, name):
                problems.append(f"{name} must be empty in development (no Supabase storage locally)")
        if not _is_private_host(_host(self.FRONTEND_BASE_URL)):
            problems.append(f"FRONTEND_BASE_URL must be this PC or the home network, not '{_host(self.FRONTEND_BASE_URL)}'")
        if self.PDF_RENDER_URL and not _is_private_host(_host(self.PDF_RENDER_URL)):
            problems.append(f"PDF_RENDER_URL must be empty or local, not '{_host(self.PDF_RENDER_URL)}'")
        if self.WA_GATEWAY_URL and not _is_private_host(_host(self.WA_GATEWAY_URL)):
            problems.append(f"WA_GATEWAY_URL must be empty or local, not '{_host(self.WA_GATEWAY_URL)}'")
        if not _is_private_host(_host(self.LOCAL_STORAGE_BASE_URL)):
            problems.append(f"LOCAL_STORAGE_BASE_URL must be this PC or the home network, not '{_host(self.LOCAL_STORAGE_BASE_URL)}'")
        storage_dir = Path(self.LOCAL_STORAGE_DIR)
        storage_dir = (storage_dir if storage_dir.is_absolute() else BASE_DIR / storage_dir).resolve()
        if storage_dir == BASE_DIR or storage_dir in BASE_DIR.parents or storage_dir.parent == storage_dir:
            problems.append("LOCAL_STORAGE_DIR must be its own folder (not the backend folder, a parent of it, or a drive root)")
        if self.MAX_UPLOAD_BYTES <= 0:
            problems.append("MAX_UPLOAD_BYTES must be positive")
        if problems:
            raise ConfigError("Refusing to start in development:\n  - " + "\n  - ".join(problems))

    def _guard_production(self) -> None:
        """Vercel / production: never a local database."""
        problems = []
        if not self.DATABASE_URL:
            problems.append("DATABASE_URL is not set")
        elif _is_local_host(_host(self.DATABASE_URL)):
            problems.append("DATABASE_URL points at localhost")
        if self.DIRECT_DATABASE_URL and _is_local_host(_host(self.DIRECT_DATABASE_URL)):
            problems.append("DIRECT_DATABASE_URL points at localhost")
        if problems:
            raise ConfigError("Refusing to start in production:\n  - " + "\n  - ".join(problems))
        # Not fatal (the API can still serve data), but uploads answer 503 and PDFs aren't cached.
        # Production never falls back to local files.
        if not self.SUPABASE_URL or not (self.SUPABASE_SERVICE_ROLE_KEY or self.SUPABASE_KEY):
            logger.error("Supabase storage is not configured: uploads will fail in production")
        documents_bucket = (self.SUPABASE_DOCUMENTS_BUCKET or "").strip()
        if documents_bucket and documents_bucket != self.SUPABASE_BUCKET and not self.SUPABASE_SERVICE_ROLE_KEY:
            logger.error("SUPABASE_DOCUMENTS_BUCKET is set but SUPABASE_SERVICE_ROLE_KEY is not: "
                         "file storage will answer 503 (the anon key cannot use a private bucket)")
        # Not fatal (the API can still serve data), but PDFs / WhatsApp would fail.
        for name in ("FRONTEND_BASE_URL", "PDF_RENDER_URL", "WA_GATEWAY_URL"):
            value = getattr(self, name)
            if value and _is_private_host(_host(value)):
                logger.warning("%s points at a local address in production", name)


settings = Settings()
