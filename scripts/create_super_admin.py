import uuid
from getpass import getpass

from sqlalchemy.orm import Session

from database.database import SessionLocal
from database.database_models import Users
from utils.phone import normalize_phone
from utils.security import hash_password


def create_super_admin():
    session: Session = SessionLocal()
    try:
        print("Platform Super-Admin Provisioning (Single Super-Admin Only)")
        current_sa = session.query(Users).filter(Users.is_super_admin.is_(True)).first()

        raw_phone = input("Enter phone number: ").strip()
        phone_number = normalize_phone(raw_phone)
        if not phone_number:
            print("Valid phone number is required")
            return

        if current_sa and current_sa.phone_number != phone_number:
            print(
                f"Refused: a platform super-admin already exists ({current_sa.name} / {current_sa.phone_number}). "
                "Only 1 super-admin is allowed."
            )
            return

        existing = session.query(Users).filter(Users.phone_number == phone_number).first()
        if existing:
            if existing.is_super_admin:
                print(f"User {existing.name} ({phone_number}) is already the platform super-admin.")
                return
            confirm = input(f"Promote existing user '{existing.name}' to the single platform super-admin? [y/N]: ").strip().lower()
            if confirm != "y":
                print("Cancelled")
                return
            existing.is_super_admin = True
            existing.is_active = True
            session.commit()
            print(f"Promoted {existing.name} ({phone_number}) to platform super-admin.")
            return

        name = input("Enter full name: ").strip()
        if not name:
            print("Name is required")
            return
        email = input("Enter email (optional): ").strip() or None
        password = getpass("Enter password: ")
        if len(password) < 6:
            print("Password must be at least 6 characters")
            return

        user = Users(
            id=uuid.uuid4(),
            name=name,
            email=email,
            phone_number=phone_number,
            password=hash_password(password),
            is_active=True,
            is_super_admin=True,
        )
        session.add(user)
        session.commit()
        print("Single platform super-admin created successfully.")
    finally:
        session.close()


if __name__ == "__main__":
    create_super_admin()
