import re
import uuid
from getpass import getpass

from sqlalchemy.orm import Session

from database.database import SessionLocal, set_tenant_rls_context
from database.database_models import (
    ProductUnits,
    TenantMemberships,
    Tenants,
    TenantWhatsAppSessions,
    UserRole,
    Users,
)
from utils.phone import normalize_phone
from utils.security import hash_password


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "default-tenant"


def create_admin():
    session: Session = SessionLocal()
    try:
        print("Create Tenant Admin Account")
        tenant_name = input("Enter business/tenant name (default: Jalaram Khakhra): ").strip() or "Jalaram Khakhra"
        slug = _slugify(tenant_name)

        tenant = session.query(Tenants).filter(Tenants.slug == slug).first()
        if not tenant:
            tenant = Tenants(
                id=uuid.uuid4(),
                name=tenant_name,
                slug=slug,
                is_active=True,
                whatsapp_enabled=False,
            )
            session.add(tenant)
            session.flush()
            session.add(
                TenantWhatsAppSessions(
                    tenant_id=tenant.id,
                    session_key=f"tenant-{tenant.id}",
                    status="idle",
                )
            )
            set_tenant_rls_context(session, tenant.id)
            session.add(ProductUnits(tenant_id=tenant.id, name="kg"))

        name = input("Enter full name: ").strip()
        if not name:
            print("Name is required")
            return
        email = input("Enter email (optional): ").strip() or None
        phone_number = normalize_phone(input("Enter phone number: ").strip())
        if not phone_number:
            print("Phone number is required")
            return
        password = getpass("Enter password: ")

        user = session.query(Users).filter(Users.phone_number == phone_number).first()
        if not user:
            user = Users(
                id=uuid.uuid4(),
                name=name,
                email=email,
                phone_number=phone_number,
                password=hash_password(password),
                is_active=True,
                is_super_admin=False,
                last_tenant_id=tenant.id,
            )
            session.add(user)
            session.flush()

        existing_membership = (
            session.query(TenantMemberships)
            .filter(TenantMemberships.tenant_id == tenant.id, TenantMemberships.user_id == user.id)
            .first()
        )
        if existing_membership:
            print("User already belongs to this tenant")
            return

        session.add(
            TenantMemberships(
                tenant_id=tenant.id,
                user_id=user.id,
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        session.commit()
        print(f"Admin user created/assigned successfully for tenant '{tenant.name}'")
    finally:
        session.close()


if __name__ == "__main__":
    create_admin()
