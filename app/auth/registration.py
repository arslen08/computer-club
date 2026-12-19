from sqlalchemy import text
from sqlalchemy.engine import Connection, RowMapping

from app.core.security import hash_password


def register_client(
    connection: Connection,
    *,
    username: str,
    password: str,
    full_name: str,
    email: str,
    phone: str,
) -> RowMapping:
    return connection.execute(
        text("SELECT * FROM register_client(:username, :password_hash, :full_name, :email, :phone)"),
        {
            "username": username,
            "password_hash": hash_password(password),
            "full_name": full_name,
            "email": email,
            "phone": phone,
        },
    ).mappings().one()
