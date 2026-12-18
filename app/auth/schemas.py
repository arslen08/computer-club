from typing import Literal

from pydantic import BaseModel


class Account(BaseModel):
    user_id: int
    username: str
    role: Literal["client", "employee"]
    client_id: int | None = None
    employee_id: int | None = None


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
