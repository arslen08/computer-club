from datetime import date
from typing import Annotated, Generic, Literal, TypeVar

from fastapi import Path
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, StringConstraints


EntityId = Annotated[int, Field(gt=0, le=2_147_483_647)]
RecordId = Annotated[int, Path(gt=0, le=2_147_483_647)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Phone = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Search = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ComputerClass = Literal["standard", "premium"]
MaintenanceStatus = Literal["open", "resolved"]
Item = TypeVar("Item")


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Credentials(InputModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    password: Annotated[SecretStr, Field(min_length=8, max_length=128)]


class ClientDetails(InputModel):
    full_name: Name
    phone: Phone
    email: Email | None = None


class ClientRegistration(ClientDetails, Credentials):
    email: Email


class ClientAccount(Credentials):
    email: Email


class Client(BaseModel):
    client_id: int
    user_id: int | None
    full_name: str
    email: str | None
    phone: str
    registration_date: date


class EmployeeDetails(InputModel):
    full_name: Name
    phone: Phone
    position: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    hire_date: date
    termination_date: date | None = None


class EmployeeCreate(EmployeeDetails, Credentials):
    pass


class Employee(BaseModel):
    employee_id: int
    user_id: int
    full_name: str
    phone: str
    position: str
    hire_date: date
    termination_date: date | None


class ComputerConfigDetails(InputModel):
    cpu: Name
    gpu: Name
    ram_gb: EntityId
    storage_gb: EntityId
    monitor_hz: EntityId


class ComputerConfig(BaseModel):
    config_id: int
    cpu: str
    gpu: str
    ram_gb: int
    storage_gb: int
    monitor_hz: int


class ComputerDetails(InputModel):
    config_id: EntityId
    inventory_number: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
    computer_class: ComputerClass
    is_active: bool


class Computer(BaseModel):
    computer_id: int
    config_id: int
    inventory_number: str
    computer_class: ComputerClass
    is_active: bool


class MaintenanceCreate(InputModel):
    computer_id: EntityId
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Maintenance(BaseModel):
    maintenance_id: int
    computer_id: int
    employee_id: int
    description: str
    status: MaintenanceStatus
    reported_at: AwareDatetime
    resolved_at: AwareDatetime | None


class BanCreate(InputModel):
    client_id: EntityId
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    banned_until: AwareDatetime | None = None


class ClientBan(BaseModel):
    ban_id: int
    client_id: int
    employee_id: int
    reason: str
    banned_at: AwareDatetime
    banned_until: AwareDatetime | None


class PageParams(InputModel):
    sort_by: str
    sort_order: Literal["asc", "desc"] = "asc"
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    offset: Annotated[int, Field(ge=0, le=2_147_483_647)] = 0


class ClientFilters(PageParams):
    name: Search | None = None
    phone: Phone | None = None
    has_account: bool | None = None
    sort_by: Literal["client_id", "full_name", "registration_date"] = "client_id"


class EmployeeFilters(PageParams):
    name: Search | None = None
    active: bool | None = None
    sort_by: Literal["employee_id", "full_name", "hire_date"] = "employee_id"


class ConfigFilters(PageParams):
    cpu: Search | None = None
    gpu: Search | None = None
    sort_by: Literal["config_id", "cpu", "gpu", "ram_gb", "storage_gb", "monitor_hz"] = "config_id"


class ComputerFilters(PageParams):
    config_id: EntityId | None = None
    computer_class: ComputerClass | None = None
    is_active: bool | None = None
    sort_by: Literal["computer_id", "inventory_number", "computer_class"] = "computer_id"


class MaintenanceFilters(PageParams):
    computer_id: EntityId | None = None
    employee_id: EntityId | None = None
    status: MaintenanceStatus | None = None
    sort_by: Literal["maintenance_id", "reported_at", "resolved_at"] = "reported_at"
    sort_order: Literal["asc", "desc"] = "desc"


class BanFilters(PageParams):
    client_id: EntityId | None = None
    employee_id: EntityId | None = None
    active: bool | None = None
    sort_by: Literal["ban_id", "banned_at", "banned_until"] = "banned_at"
    sort_order: Literal["asc", "desc"] = "desc"


class Page(BaseModel, Generic[Item]):
    items: list[Item]
    total: int
    limit: int
    offset: int
