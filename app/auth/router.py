from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from app.auth.dependencies import CurrentAccount, invalid_credentials, load_active_account
from app.auth.registration import register_client
from app.auth.schemas import Account, Token
from app.club.schemas import Client, ClientRegistration
from app.club.service import write_transaction
from app.core.dependencies import DatabaseConnection
from app.core.security import create_access_token, verify_password


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=Client, status_code=201)
def register(payload: ClientRegistration, connection: DatabaseConnection) -> RowMapping:
    with write_transaction(connection):
        return register_client(
            connection,
            **payload.model_dump(exclude={"password"}),
            password=payload.password.get_secret_value(),
        )


@router.post("/login", response_model=Token)
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()], connection: DatabaseConnection
) -> Token:
    user = connection.execute(
        text("SELECT user_id, password_hash FROM users WHERE username = :username"),
        {"username": form.username},
    ).mappings().one_or_none()
    stored_hash = user["password_hash"] if user is not None else None
    if not verify_password(form.password, stored_hash) or user is None:
        raise invalid_credentials()
    if load_active_account(connection, user["user_id"]) is None:
        raise invalid_credentials()
    return Token(access_token=create_access_token(user["user_id"]))


@router.get("/me", response_model=Account)
def me(account: CurrentAccount) -> Account:
    return account
