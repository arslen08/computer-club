import os
from datetime import datetime, timedelta, timezone

import jwt
from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError

from app.core.config import load_environment, require_environment_variable


JWT_ALGORITHM = "HS256"
JWT_ISSUER = "computer-club"
_password_hash = PasswordHash.recommended()
_dummy_hash = _password_hash.hash("dummy-authentication-password")


def hash_password(password: str) -> str:
    return _password_hash.hash(password)


def verify_password(password: str, stored_hash: str | None) -> bool:
    try:
        verified = _password_hash.verify(password, stored_hash or _dummy_hash)
    except (UnknownHashError, ValueError):
        return False
    return bool(stored_hash) and verified


def _jwt_secret() -> str:
    load_environment()
    secret = require_environment_variable("JWT_SECRET_KEY")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("JWT_SECRET_KEY must contain at least 32 bytes")
    return secret


def create_access_token(user_id: int) -> str:
    secret = _jwt_secret()
    minutes = int(os.getenv("JWT_ACCESS_TOKEN_MINUTES", "30"))
    if minutes <= 0:
        raise RuntimeError("JWT_ACCESS_TOKEN_MINUTES must be positive")
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": str(user_id),
            "iss": JWT_ISSUER,
            "iat": now,
            "exp": now + timedelta(minutes=minutes),
        },
        secret,
        algorithm=JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> int:
    payload = jwt.decode(
        token,
        _jwt_secret(),
        algorithms=[JWT_ALGORITHM],
        issuer=JWT_ISSUER,
        options={"require": ["sub", "iss", "iat", "exp"]},
    )
    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError) as error:
        raise jwt.InvalidTokenError("Invalid user identifier") from error
    if not 0 < user_id <= 2_147_483_647:
        raise jwt.InvalidTokenError("Invalid user identifier")
    return user_id
