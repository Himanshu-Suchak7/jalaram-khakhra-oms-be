from typing import Optional
from pathlib import Path

from pydantic_settings import BaseSettings

BASE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    DATABASE_URL: str = None
    DIRECT_DATABASE_URL: Optional[str] = None
    SECRET_KEY: Optional[str] = None
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    SUPABASE_URL: Optional[str] = None
    SUPABASE_KEY: Optional[str] = None
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None
    SUPABASE_BUCKET: str = "uploads"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_POOL_PRE_PING: bool = True
    CANONICAL_HOST: Optional[str] = None
    CANONICAL_PORT: Optional[int] = None
    CANONICAL_SCHEME: str = "http"

    # PDF rendering (Playwright -> frontend invoice HTML)
    FRONTEND_BASE_URL: str = "http://localhost:3000"
    OMS_PDF_TOKEN_SECRET: Optional[str] = None
    PDF_RENDER_TIMEOUT_MS: int = 30000
    PDF_TEMPLATE_VERSION: int = 2
    # Where to render bill PDFs. Empty: on Vercel use FRONTEND_BASE_URL/api/render-pdf,
    # elsewhere use local Playwright.
    PDF_RENDER_URL: Optional[str] = None

    # WhatsApp service (whatsapp/ folder, runs on Render): sends bills from the shop's own number
    WA_GATEWAY_URL: Optional[str] = None
    WA_GATEWAY_SECRET: Optional[str] = None

    class Config:
        env_file = BASE_DIR / ".env"
        extra = "forbid"


settings = Settings()
