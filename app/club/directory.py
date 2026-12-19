from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, column, func, or_, select, table, text
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.engine import RowMapping

from app.auth.dependencies import CurrentEmployee, require_employee
from app.club.schemas import (
    Client,
    ClientAccount,
    ClientDetails,
    ClientFilters,
    Computer,
    ComputerConfig,
    ComputerConfigDetails,
    ComputerDetails,
    ComputerFilters,
    ConfigFilters,
    Employee,
    EmployeeCreate,
    EmployeeDetails,
    EmployeeFilters,
    Page,
    RecordId,
)
from app.club.service import change_row, get_row, list_page
from app.core.dependencies import DatabaseConnection
from app.core.security import hash_password


router = APIRouter(dependencies=[Depends(require_employee)])
clients = table("clients", *(column(name) for name in (
    "client_id", "user_id", "full_name", "phone", "email", "registration_date"
)))
employees = table("employees", *(column(name) for name in (
    "employee_id", "user_id", "full_name", "phone", "position", "hire_date", "termination_date"
)))
configs = table("computer_configs", *(column(name) for name in (
    "config_id", "cpu", "gpu", "ram_gb", "storage_gb", "monitor_hz"
)))
computers = table(
    "computers", column("computer_id"), column("config_id"), column("inventory_number"),
    column("computer_class", ENUM("standard", "premium", name="computer_class_enum", create_type=False)),
    column("is_active"),
)


@router.get("/clients", tags=["clients"], response_model=Page[Client])
def list_clients(filters: Annotated[ClientFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.name is not None:
        conditions.append(clients.c.full_name.icontains(filters.name, autoescape=True))
    if filters.phone is not None:
        conditions.append(clients.c.phone == filters.phone)
    if filters.has_account is not None:
        conditions.append(clients.c.user_id.is_not(None) if filters.has_account else clients.c.user_id.is_(None))
    return list_page(connection, clients, "client_id", filters, *conditions)


@router.post("/clients", tags=["clients"], response_model=Client, status_code=201)
def create_client(payload: ClientDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, clients.insert().values(**payload.model_dump()).returning(*clients.c))


@router.get("/clients/{client_id}", tags=["clients"], response_model=Client)
def get_client(client_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(clients).where(clients.c.client_id == client_id))


@router.put("/clients/{client_id}", tags=["clients"], response_model=Client)
def update_client(client_id: RecordId, payload: ClientDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, clients.update().where(clients.c.client_id == client_id)
                      .values(**payload.model_dump()).returning(*clients.c))


@router.delete("/clients/{client_id}", tags=["clients"], status_code=204)
def delete_client(client_id: RecordId, actor: CurrentEmployee, connection: DatabaseConnection) -> None:
    change_row(connection, text("""
        SELECT deleted_id FROM delete_client(:actor_id, :client_id) AS deleted(deleted_id)
        WHERE deleted_id IS NOT NULL
    """), {"actor_id": actor.user_id, "client_id": client_id}, deleting=True)


@router.post("/clients/{client_id}/account", tags=["clients"], response_model=Client, status_code=201)
def attach_account(
    client_id: RecordId, payload: ClientAccount, actor: CurrentEmployee, connection: DatabaseConnection,
) -> RowMapping:
    return change_row(connection, text("""
        SELECT * FROM attach_client_account(:actor_id, :client_id, :username, :password_hash, :email)
    """), {
        "actor_id": actor.user_id,
        "client_id": client_id,
        "username": payload.username,
        "password_hash": hash_password(payload.password.get_secret_value()),
        "email": payload.email,
    })


@router.get("/employees", tags=["employees"], response_model=Page[Employee])
def list_employees(filters: Annotated[EmployeeFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.name is not None:
        conditions.append(employees.c.full_name.icontains(filters.name, autoescape=True))
    if filters.active is not None:
        active = and_(
            employees.c.hire_date <= func.current_date(),
            or_(employees.c.termination_date.is_(None), employees.c.termination_date > func.current_date()),
        )
        conditions.append(active if filters.active else ~active)
    return list_page(connection, employees, "employee_id", filters, *conditions)


@router.post("/employees", tags=["employees"], response_model=Employee, status_code=201)
def create_employee(payload: EmployeeCreate, actor: CurrentEmployee, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, text("""
        SELECT * FROM create_employee(
            :actor_id, :username, :password_hash, :full_name, :phone, :position, :hire_date, :termination_date
        )
    """), {
        **payload.model_dump(exclude={"password"}),
        "actor_id": actor.user_id,
        "password_hash": hash_password(payload.password.get_secret_value()),
    })


@router.get("/employees/{employee_id}", tags=["employees"], response_model=Employee)
def get_employee(employee_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(employees).where(employees.c.employee_id == employee_id))


@router.put("/employees/{employee_id}", tags=["employees"], response_model=Employee)
def update_employee(employee_id: RecordId, payload: EmployeeDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, employees.update().where(employees.c.employee_id == employee_id)
                      .values(**payload.model_dump()).returning(*employees.c))


@router.delete("/employees/{employee_id}", tags=["employees"], status_code=204)
def delete_employee(employee_id: RecordId, actor: CurrentEmployee, connection: DatabaseConnection) -> None:
    change_row(connection, text("""
        SELECT deleted_id FROM delete_employee(:actor_id, :employee_id) AS deleted(deleted_id)
        WHERE deleted_id IS NOT NULL
    """), {"actor_id": actor.user_id, "employee_id": employee_id}, deleting=True)


@router.get("/computer-configs", tags=["computer configs"], response_model=Page[ComputerConfig])
def list_configs(filters: Annotated[ConfigFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.cpu is not None:
        conditions.append(configs.c.cpu.icontains(filters.cpu, autoescape=True))
    if filters.gpu is not None:
        conditions.append(configs.c.gpu.icontains(filters.gpu, autoescape=True))
    return list_page(connection, configs, "config_id", filters, *conditions)


@router.post("/computer-configs", tags=["computer configs"], response_model=ComputerConfig, status_code=201)
def create_config(payload: ComputerConfigDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, configs.insert().values(**payload.model_dump()).returning(*configs.c))


@router.get("/computer-configs/{config_id}", tags=["computer configs"], response_model=ComputerConfig)
def get_config(config_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(configs).where(configs.c.config_id == config_id))


@router.put("/computer-configs/{config_id}", tags=["computer configs"], response_model=ComputerConfig)
def update_config(config_id: RecordId, payload: ComputerConfigDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, configs.update().where(configs.c.config_id == config_id)
                      .values(**payload.model_dump()).returning(*configs.c))


@router.delete("/computer-configs/{config_id}", tags=["computer configs"], status_code=204)
def delete_config(config_id: RecordId, connection: DatabaseConnection) -> None:
    change_row(connection, configs.delete().where(configs.c.config_id == config_id).returning(configs.c.config_id),
               deleting=True)


@router.get("/computers", tags=["computers"], response_model=Page[Computer])
def list_computers(filters: Annotated[ComputerFilters, Query()], connection: DatabaseConnection) -> dict:
    conditions = []
    if filters.config_id is not None:
        conditions.append(computers.c.config_id == filters.config_id)
    if filters.computer_class is not None:
        conditions.append(computers.c.computer_class == filters.computer_class)
    if filters.is_active is not None:
        conditions.append(computers.c.is_active == filters.is_active)
    return list_page(connection, computers, "computer_id", filters, *conditions)


@router.post("/computers", tags=["computers"], response_model=Computer, status_code=201)
def create_computer(payload: ComputerDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, computers.insert().values(**payload.model_dump()).returning(*computers.c))


@router.get("/computers/{computer_id}", tags=["computers"], response_model=Computer)
def get_computer(computer_id: RecordId, connection: DatabaseConnection) -> RowMapping:
    return get_row(connection, select(computers).where(computers.c.computer_id == computer_id))


@router.put("/computers/{computer_id}", tags=["computers"], response_model=Computer)
def update_computer(computer_id: RecordId, payload: ComputerDetails, connection: DatabaseConnection) -> RowMapping:
    return change_row(connection, computers.update().where(computers.c.computer_id == computer_id)
                      .values(**payload.model_dump()).returning(*computers.c))


@router.delete("/computers/{computer_id}", tags=["computers"], status_code=204)
def delete_computer(computer_id: RecordId, connection: DatabaseConnection) -> None:
    change_row(connection, computers.delete().where(computers.c.computer_id == computer_id)
               .returning(computers.c.computer_id), deleting=True)
