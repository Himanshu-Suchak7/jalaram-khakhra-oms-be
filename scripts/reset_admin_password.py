from getpass import getpass

from sqlalchemy.orm import Session

from database.database import SessionLocal
from database.database_models import Users
from utils.phone import normalize_phone
from utils.security import hash_password


def reset_admin_password():
    session: Session = SessionLocal()
    try:
        print("Reset User Password")
        phone_number = normalize_phone(input("Enter user phone number: ").strip())
        user = session.query(Users).filter(Users.phone_number == phone_number).first()
        if not user:
            print("User not found")
            return

        new_password = getpass("Enter new password: ")
        confirm_password = getpass("Confirm new password: ")
        if new_password != confirm_password:
            print("Passwords do not match")
            return

        user.password = hash_password(new_password)
        session.commit()
        print("Password reset successfully")
    finally:
        session.close()


if __name__ == "__main__":
    reset_admin_password()
