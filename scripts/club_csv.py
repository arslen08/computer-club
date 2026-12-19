import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Generic, Self, TypeVar

from pydantic import AwareDatetime, BaseModel, StringConstraints, ValidationError, model_validator

from app.club.schemas import (
    ClientDetails, ComputerClass, ComputerConfigDetails, EmployeeDetails,
    InputModel, MaintenanceStatus, Name, Phone,
)
from app.tariffs.router import TariffInput


Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
InventoryNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
NonemptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Model = TypeVar("Model", bound=BaseModel)


class ImportDataError(ValueError):
    pass


class ClientRow(ClientDetails):
    registration_date: date
    username: Username | None = None

    @model_validator(mode="after")
    def check_account_email(self) -> Self:
        if self.username is not None and self.email is None:
            raise ValueError("a client with an account requires an email")
        return self


class EmployeeRow(EmployeeDetails):
    username: Username

    @model_validator(mode="after")
    def check_employment_dates(self) -> Self:
        if self.termination_date is not None and self.termination_date < self.hire_date:
            raise ValueError("termination_date cannot precede hire_date")
        return self


class ConfigRow(ComputerConfigDetails):
    config_key: Name


class ComputerRow(InputModel):
    config_key: Name
    inventory_number: InventoryNumber
    computer_class: ComputerClass
    is_active: bool


class TariffRow(TariffInput):
    computer_class: ComputerClass


class MaintenanceRow(InputModel):
    inventory_number: InventoryNumber
    employee_username: Username
    description: NonemptyText
    status: MaintenanceStatus
    reported_at: AwareDatetime
    resolved_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if self.status == "open" and self.resolved_at is not None:
            raise ValueError("an open repair cannot have resolved_at")
        if self.status == "resolved" and (self.resolved_at is None or self.resolved_at < self.reported_at):
            raise ValueError("a resolved repair requires resolved_at on or after reported_at")
        return self


class BanRow(InputModel):
    client_phone: Phone
    employee_username: Username
    reason: NonemptyText
    banned_at: AwareDatetime
    banned_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if self.banned_until is not None and self.banned_until <= self.banned_at:
            raise ValueError("banned_until must be later than banned_at")
        return self


CSV_MODELS = {
    "clients": ClientRow,
    "employees": EmployeeRow,
    "computer_configs": ConfigRow,
    "computers": ComputerRow,
    "tariffs": TariffRow,
    "maintenance": MaintenanceRow,
    "client_bans": BanRow,
}


@dataclass(frozen=True, slots=True)
class CsvRecord(Generic[Model]):
    line: int
    value: Model


@dataclass(frozen=True, slots=True)
class ClubData:
    clients: list[CsvRecord[ClientRow]]
    employees: list[CsvRecord[EmployeeRow]]
    computer_configs: list[CsvRecord[ConfigRow]]
    computers: list[CsvRecord[ComputerRow]]
    tariffs: list[CsvRecord[TariffRow]]
    maintenance: list[CsvRecord[MaintenanceRow]]
    client_bans: list[CsvRecord[BanRow]]


def read_csv(path: Path, model: type[Model]) -> list[CsvRecord[Model]]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.reader(source, strict=True)
            header = next(reader, [])
            expected = list(model.model_fields)
            if len(header) != len(expected) or set(header) != set(expected):
                raise ImportDataError(f"{path.name}:1: expected columns {', '.join(expected)}")

            records = []
            while True:
                line = reader.line_num + 1
                fields = next(reader, None)
                if fields is None:
                    return records
                if not fields:
                    continue
                if len(fields) != len(header):
                    raise ImportDataError(f"{path.name}:{line}: expected {len(header)} fields, found {len(fields)}")
                try:
                    record = model.model_validate({key: value or None for key, value in zip(header, fields)})
                except ValidationError as error:
                    issue = error.errors(include_input=False, include_url=False)[0]
                    field = ".".join(str(part) for part in issue["loc"])
                    message = f"{field}: {issue['msg']}" if field else issue["msg"]
                    raise ImportDataError(f"{path.name}:{line}: {message}") from error
                records.append(CsvRecord(line, record))
    except csv.Error as error:
        raise ImportDataError(f"{path.name}:{reader.line_num}: invalid CSV ({error})") from error
    except (OSError, UnicodeError) as error:
        raise ImportDataError(f"{path.name}: {error}") from error


def read_bundle(directory: Path) -> ClubData:
    data = ClubData(**{
        name: read_csv(directory / f"{name}.csv", model) for name, model in CSV_MODELS.items()
    })

    usernames = unique_values("clients", data.clients, "username")
    employees = unique_values("employees", data.employees, "username")
    for username, location in employees.items():
        if username in usernames:
            raise ImportDataError(f"{location}: duplicate username {username!r} ({usernames[username]})")

    clients = unique_values("clients", data.clients, "phone")
    configs = unique_values("computer_configs", data.computer_configs, "config_key")
    computers = unique_values("computers", data.computers, "inventory_number")
    for row in data.computers:
        check_reference("computers", row, "config_key", configs)
    for row in data.maintenance:
        check_reference("maintenance", row, "inventory_number", computers)
        check_reference("maintenance", row, "employee_username", employees)
    for row in data.client_bans:
        check_reference("client_bans", row, "client_phone", clients)
        check_reference("client_bans", row, "employee_username", employees)

    open_repairs = [row for row in data.maintenance if row.value.status == "open"]
    unique_values("maintenance", open_repairs, "inventory_number")
    last_ban = {}
    for row in sorted(data.client_bans, key=lambda record: record.value.banned_at):
        ban = row.value
        previous = last_ban.get(ban.client_phone)
        if previous is not None and (previous.value.banned_until is None or ban.banned_at < previous.value.banned_until):
            raise ImportDataError(f"client_bans.csv:{row.line}: ban overlaps line {previous.line}")
        last_ban[ban.client_phone] = row
    return data


def unique_values(filename, rows, field) -> dict[str, str]:
    seen = {}
    for row in rows:
        key = getattr(row.value, field)
        if key is None:
            continue
        location = f"{filename}.csv:{row.line}"
        if key in seen:
            raise ImportDataError(f"{location}: duplicate {field} {key!r} ({seen[key]})")
        seen[key] = location
    return seen


def check_reference(filename, row, field, targets) -> None:
    key = getattr(row.value, field)
    if key not in targets:
        raise ImportDataError(f"{filename}.csv:{row.line}: unknown {field} {key!r} in this bundle")
