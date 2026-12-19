import argparse
import os
from datetime import date, datetime, timezone
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.database import get_database_url
from scripts.club_csv import ImportDataError
from scripts.generate_booking_data import generate_bookings
from scripts.generate_club_data import generate_bundle
from scripts.import_club_data import import_bundle


def main() -> None:
    parser = argparse.ArgumentParser(description="Populate an empty club database with demonstration data.")
    parser.add_argument("--count", type=int, default=1000, help="Number of bookings (default: 1000)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    args = parser.parse_args()
    if args.count < 1 or args.as_of > datetime.now(timezone.utc).date():
        parser.error("count must be positive and as-of cannot be in the future")
    try:
        password = os.getenv("CLUB_DATA_PASSWORD") or getpass("Password for demo accounts (at least 8 characters): ")
        if len(password) < 8:
            raise ValueError("Demo account password must contain at least 8 characters")
        database = get_database_url()
        with TemporaryDirectory() as directory:
            bundle = Path(directory) / "club-data"
            generate_bundle(
                bundle, seed=args.seed, as_of=args.as_of, clients=1000, employees=12, computers=48,
            )
            imported = import_bundle(bundle, database, password)
        print(f"Reference data imported ({', '.join(f'{name}={value}' for name, value in imported.items())})")
        bookings = generate_bookings(database, count=args.count, seed=args.seed, as_of=args.as_of)
        print(f"Booking history generated ({', '.join(f'{name}={value}' for name, value in bookings.items())})")
    except (ImportDataError, ValueError, OSError, RuntimeError, EOFError, OverflowError) as error:
        parser.exit(1, f"Demo setup failed: {error}\n")


if __name__ == "__main__":
    main()
