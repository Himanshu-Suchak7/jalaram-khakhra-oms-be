from __future__ import annotations

import threading
import uuid

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from settings import settings

db_url = settings.DATABASE_URL
if not db_url:
    raise RuntimeError("DATABASE_URL is not set")

engine = create_engine(
    db_url,
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_recycle=settings.DB_POOL_RECYCLE,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

_role_check_lock = threading.Lock()
_switch_to_runtime_role: str | None = None
_role_checked = False


def _detect_runtime_role_switch(connection) -> str | None:
    """
    If the DB connection itself has BYPASSRLS / superuser (e.g. local postgres),
    drop privileges per transaction to the restricted `DB_RUNTIME_ROLE` (`oms_runtime`)
    so PostgreSQL Row-Level Security is strictly enforced.
    If the DB user is already restricted (NOBYPASSRLS, e.g. `oms_app`), no switch is needed.
    """
    global _switch_to_runtime_role, _role_checked
    if _role_checked:
        return _switch_to_runtime_role

    with _role_check_lock:
        if _role_checked:
            return _switch_to_runtime_role

        target_role = (settings.DB_RUNTIME_ROLE or "").strip()
        if not target_role:
            _role_checked = True
            return None

        try:
            row = connection.execute(
                text(
                    "SELECT r.rolsuper, r.rolbypassrls, "
                    "EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :target) AS target_exists "
                    "FROM pg_roles r WHERE r.rolname = current_user"
                ),
                {"target": target_role},
            ).fetchone()
            if row and (row.rolsuper or row.rolbypassrls) and row.target_exists:
                _switch_to_runtime_role = target_role
        except Exception:
            _switch_to_runtime_role = None
        finally:
            _role_checked = True
        return _switch_to_runtime_role


def reset_runtime_role_cache() -> None:
    """Reset cached role-switch detection (useful after migrations create the role)."""
    global _role_checked, _switch_to_runtime_role
    with _role_check_lock:
        _role_checked = False
        _switch_to_runtime_role = None


def _apply_tx_rls_context(connection, tenant_id: str | None, skip_runtime_role: bool = False) -> None:
    if not skip_runtime_role:
        role = _detect_runtime_role_switch(connection)
        if role:
            # Role name comes from settings/pg_roles check above; quote safely as identifier.
            safe_role = role.replace('"', '""')
            connection.execute(text(f'SET LOCAL ROLE "{safe_role}"'))
    connection.execute(
        text("SELECT set_config('app.current_tenant_id', :tid, true)"),
        {"tid": str(tenant_id) if tenant_id else ""},
    )


@event.listens_for(Session, "after_begin")
def _on_session_after_begin(session: Session, transaction, connection) -> None:
    tenant_id = session.info.get("tenant_id")
    skip_role = bool(session.info.get("skip_runtime_role"))
    _apply_tx_rls_context(connection, tenant_id, skip_runtime_role=skip_role)


def set_tenant_rls_context(db: Session, tenant_id: str | uuid.UUID) -> None:
    """Bind tenant_id to this Session and apply transaction-local Postgres RLS context."""
    tid = str(tenant_id)
    db.info["tenant_id"] = tid
    if db.in_transaction():
        conn = db.connection()
        _apply_tx_rls_context(conn, tid, skip_runtime_role=bool(db.info.get("skip_runtime_role")))


def clear_tenant_rls_context(db: Session) -> None:
    """Clear tenant context from this Session (fail closed)."""
    db.info.pop("tenant_id", None)
    if db.in_transaction():
        conn = db.connection()
        _apply_tx_rls_context(conn, None, skip_runtime_role=bool(db.info.get("skip_runtime_role")))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.info.pop("tenant_id", None)
        db.info.pop("skip_runtime_role", None)
        try:
            db.rollback()
        except Exception:
            pass
        db.close()
