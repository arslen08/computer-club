import argparse
import csv
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from scripts.club_csv import (
    CSV_MODELS, BanRow, ClientRow, ComputerRow, ConfigRow, EmployeeRow, MaintenanceRow, TariffRow,
)


MALE_NAMES = ("Алексей", "Артём", "Даниил", "Егор", "Илья", "Кирилл", "Максим", "Никита", "Роман")
FEMALE_NAMES = ("Алина", "Анна", "Валерия", "Дарья", "Елена", "Мария", "Полина", "София", "Юлия")
SURNAMES = ("Белов", "Волков", "Громов", "Козлов", "Крылов", "Морозов", "Орлов", "Соколов", "Фролов")
FAULTS = (
    "Пропадает изображение на мониторе",
    "Компьютер выключается при нагрузке",
    "Клавиатура не отвечает на нажатия",
    "Разъём наушников теряет контакт",
    "Диск периодически не определяется",
    "Неисправен сетевой кабель",
)
BAN_REASONS = ("Нарушение правил зала", "Порча клубного оборудования", "Повторное нарушение правил посещения")


def full_name(rng: Random) -> str:
    surname = rng.choice(SURNAMES)
    if rng.randrange(2):
        return f"{rng.choice(FEMALE_NAMES)} {surname}а"
    return f"{rng.choice(MALE_NAMES)} {surname}"


def build_data(seed: int, as_of: date, clients: int, employees: int, computers: int) -> dict:
    rng = Random(seed)
    reference = datetime.combine(as_of, time(12), tzinfo=timezone.utc)
    client_rows = [
        ClientRow(
            full_name=full_name(rng), phone=f"+7000{number:07d}",
            username=f"demo-client-{number:05d}" if number % 10 == 1 else None,
            email=f"client-{number:05d}@example.test" if number % 10 in (1, 2, 3) else None,
            registration_date=as_of - timedelta(days=rng.randint(180, 1095)),
        )
        for number in range(1, clients + 1)
    ]
    employee_rows = [
        EmployeeRow(
            full_name=full_name(rng), phone=f"+7001{number:07d}", username=f"demo-employee-{number:03d}",
            position="Администратор" if number % 3 == 1 else "Оператор зала",
            hire_date=as_of - timedelta(days=rng.randint(200, 1500)),
            termination_date=as_of - timedelta(days=20) if employees >= 4 and number == employees else None,
        )
        for number in range(1, employees + 1)
    ]
    operators = [row.username for row in employee_rows if row.termination_date is None]
    config_rows = [
        ConfigRow(config_key="standard-a", cpu="Intel Core i5-12400F", gpu="GeForce RTX 3060",
                  ram_gb=16, storage_gb=512, monitor_hz=144),
        ConfigRow(config_key="standard-b", cpu="AMD Ryzen 5 5600", gpu="Radeon RX 6600",
                  ram_gb=16, storage_gb=1000, monitor_hz=144),
        ConfigRow(config_key="premium-a", cpu="AMD Ryzen 7 7700", gpu="GeForce RTX 4070 Super",
                  ram_gb=32, storage_gb=1000, monitor_hz=165),
        ConfigRow(config_key="premium-b", cpu="Intel Core i7-14700F", gpu="GeForce RTX 4080 Super",
                  ram_gb=32, storage_gb=2000, monitor_hz=240),
    ]
    computer_rows = []
    maintenance_rows = []
    for number in range(1, computers + 1):
        computer_class = "premium" if number % 4 == 0 else "standard"
        variant = rng.choice(("a", "b"))
        inventory = f"PC-{number:04d}"
        computer_rows.append(ComputerRow(
            config_key=f"{computer_class}-{variant}", inventory_number=inventory,
            computer_class=computer_class, is_active=number % 19 != 0,
        ))
        if number % 3 == 0:
            for days_ago in (rng.randint(70, 120), rng.randint(8, 40)):
                reported = reference - timedelta(days=days_ago, hours=rng.randint(0, 10))
                maintenance_rows.append(MaintenanceRow(
                    inventory_number=inventory, employee_username=rng.choice(operators),
                    description=rng.choice(FAULTS), status="resolved", reported_at=reported,
                    resolved_at=reported + timedelta(hours=rng.randint(1, 12)),
                ))
        if number % 11 == 0:
            maintenance_rows.append(MaintenanceRow(
                inventory_number=inventory, employee_username=rng.choice(operators),
                description=rng.choice(FAULTS), status="open", reported_at=reference - timedelta(days=2),
            ))

    tariff_rows = [
        TariffRow(name=name, computer_class=computer_class, min_duration_minutes=lower,
                  max_duration_minutes=upper, price_per_hour=price * multiplier)
        for computer_class, multiplier in (("standard", 1), ("premium", 2))
        for name, lower, upper, price in (("Базовый", 60, 180, 100), ("Длительный", 180, 300, 90), ("Марафон", 300, None, 85))
    ]
    ban_rows = []
    for number, client in enumerate(client_rows, 1):
        if number % 17 == 0:
            started = reference - timedelta(days=rng.randint(40, 100))
            ban_rows.append(BanRow(
                client_phone=client.phone, employee_username=rng.choice(operators), reason=rng.choice(BAN_REASONS),
                banned_at=started, banned_until=started + timedelta(days=rng.randint(2, 8)),
            ))
        if number % 61 == 0 or number % 97 == 0:
            ban_rows.append(BanRow(
                client_phone=client.phone, employee_username=rng.choice(operators), reason=rng.choice(BAN_REASONS),
                banned_at=reference - timedelta(days=2),
                banned_until=None if number % 97 == 0 else reference + timedelta(days=rng.randint(2, 10)),
            ))

    return {
        "clients": client_rows, "employees": employee_rows, "computer_configs": config_rows,
        "computers": computer_rows, "tariffs": tariff_rows, "maintenance": maintenance_rows,
        "client_bans": ban_rows,
    }


def generate_bundle(directory: Path, *, seed: int, as_of: date, clients: int, employees: int, computers: int) -> dict[str, int]:
    if min(clients, employees, computers) < 1:
        raise ValueError("clients, employees and computers must be positive")
    if directory.exists():
        raise FileExistsError(f"output directory already exists: {directory}")
    data = build_data(seed, as_of, clients, employees, computers)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="club-data-", dir=directory.parent) as temporary:
        bundle = Path(temporary) / "bundle"
        bundle.mkdir()
        for name, model in CSV_MODELS.items():
            with (bundle / f"{name}.csv").open("w", encoding="utf-8", newline="") as destination:
                writer = csv.DictWriter(destination, fieldnames=list(model.model_fields))
                writer.writeheader()
                writer.writerows(row.model_dump(mode="json") for row in data[name])
        bundle.rename(directory)
    return {name: len(rows) for name, rows in data.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a reproducible UTF-8 CSV bundle for the computer club.")
    parser.add_argument("directory", type=Path, help="New output directory")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(timezone.utc).date(),
                        help="Reference date YYYY-MM-DD (default: current UTC date)")
    parser.add_argument("--clients", type=int, default=1000)
    parser.add_argument("--employees", type=int, default=12)
    parser.add_argument("--computers", type=int, default=48)
    args = parser.parse_args()
    try:
        counts = generate_bundle(args.directory, seed=args.seed, as_of=args.as_of, clients=args.clients,
                                 employees=args.employees, computers=args.computers)
    except (ValueError, OSError, OverflowError) as error:
        parser.exit(1, f"Generation failed: {error}\n")
    print(f"Generated {args.directory} ({', '.join(f'{name}={count}' for name, count in counts.items())})")


if __name__ == "__main__":
    main()
