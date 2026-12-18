from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.auth.schemas import Account
from app.core.dependencies import DatabaseConnection
from app.core.security import decode_access_token


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login")


def invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials or inactive account",
        headers={"WWW-Authenticate": "Bearer"},
    )


def load_active_account(connection: Connection, user_id: int) -> Account | None:
    row = connection.execute(
        text("""
            SELECT u.user_id, u.username, u.role, c.client_id, e.employee_id
            FROM users AS u
            LEFT JOIN clients AS c ON c.user_id = u.user_id
            LEFT JOIN employees AS e ON e.user_id = u.user_id
            WHERE u.user_id = :user_id
              AND (
                (u.role = 'client' AND c.client_id IS NOT NULL)
                OR (
                    u.role = 'employee' AND e.employee_id IS NOT NULL
                    AND e.hire_date <= CURRENT_DATE
                    AND (e.termination_date IS NULL OR e.termination_date > CURRENT_DATE)
                )
              )
        """),
        {"user_id": user_id},
    ).mappings().one_or_none()
    return Account.model_validate(dict(row)) if row is not None else None


def get_current_account(
    token: Annotated[str, Depends(oauth2_scheme)], connection: DatabaseConnection
) -> Account:
    try:
        user_id = decode_access_token(token)
    except jwt.InvalidTokenError as error:
        raise invalid_credentials() from error
    account = load_active_account(connection, user_id)
    if account is None:
        raise invalid_credentials()
    return account


CurrentAccount = Annotated[Account, Depends(get_current_account)]


def require_employee(account: CurrentAccount) -> Account:
    if account.role != "employee":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Employee access required")
    return account


def require_client(account: CurrentAccount) -> Account:
    if account.role != "client":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Client access required")
    return account


CurrentEmployee = Annotated[Account, Depends(require_employee)]
CurrentClient = Annotated[Account, Depends(require_client)]
