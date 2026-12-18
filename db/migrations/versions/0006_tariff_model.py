"""Create versioned tariffs and link bookings to the applicable tariff."""

from alembic import op

revision = "0006_tariff_model"
down_revision = "0005_client_bans_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE TYPE computer_class_enum AS ENUM ('standard', 'premium')")
    op.drop_constraint("ck_computers_class", "computers", type_="check")
    op.execute("""
        ALTER TABLE computers
        ALTER COLUMN computer_class TYPE computer_class_enum
        USING computer_class::computer_class_enum
    """)

    op.execute("""
        CREATE TABLE tariffs (
            tariff_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name VARCHAR(50) NOT NULL,
            computer_class computer_class_enum NOT NULL,
            min_duration_minutes INTEGER NOT NULL,
            max_duration_minutes INTEGER,
            price_per_hour NUMERIC(8,2) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            CONSTRAINT ck_tariffs_name CHECK (btrim(name) <> ''),
            CONSTRAINT ck_tariffs_duration CHECK (
                min_duration_minutes > 0
                AND (
                    max_duration_minutes IS NULL
                    OR max_duration_minutes > min_duration_minutes
                )
            ),
            CONSTRAINT ck_tariffs_price CHECK (
                price_per_hour > 0 AND price_per_hour <> 'NaN'::numeric
            ),
            CONSTRAINT ex_tariffs_class_duration EXCLUDE USING gist (
                computer_class WITH =,
                int4range(min_duration_minutes, max_duration_minutes, '[)') WITH &&
            ) WHERE (is_active)
        )
    """)

    # Keep the new reference nullable until existing bookings have been mapped
    # to their actual historical tariff versions in the next revision.
    op.execute("ALTER TABLE bookings ADD COLUMN tariff_id INTEGER")
    op.create_foreign_key(
        "fk_bookings_tariff",
        "bookings",
        "tariffs",
        ["tariff_id"],
        ["tariff_id"],
        ondelete="RESTRICT",
        onupdate="RESTRICT",
    )

    op.execute("""
        CREATE FUNCTION prevent_tariff_terms_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF ROW(NEW.tariff_id, NEW.name, NEW.computer_class,
                   NEW.min_duration_minutes, NEW.max_duration_minutes, NEW.price_per_hour)
               IS DISTINCT FROM
               ROW(OLD.tariff_id, OLD.name, OLD.computer_class,
                   OLD.min_duration_minutes, OLD.max_duration_minutes, OLD.price_per_hour)
            THEN
                RAISE EXCEPTION 'Tariff terms are immutable; create a new tariff version'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_tariffs_immutable_terms
        BEFORE UPDATE ON tariffs
        FOR EACH ROW EXECUTE FUNCTION prevent_tariff_terms_change()
    """)

    op.execute("""
        CREATE FUNCTION calculate_booking_price(
            p_duration_minutes NUMERIC,
            p_price_per_hour NUMERIC
        )
        RETURNS NUMERIC
        LANGUAGE plpgsql
        IMMUTABLE STRICT
        AS $$
        BEGIN
            IF p_duration_minutes <= 0 OR p_duration_minutes >= 'Infinity'::numeric
                OR p_price_per_hour <= 0 OR p_price_per_hour >= 'Infinity'::numeric
            THEN
                RAISE EXCEPTION 'Duration and hourly price must be finite and positive'
                    USING ERRCODE = '22023';
            END IF;
            RETURN round(p_duration_minutes * p_price_per_hour / 60, 2);
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION find_applicable_tariff(
            p_computer_class computer_class_enum,
            p_duration_minutes NUMERIC
        )
        RETURNS TABLE (tariff_id INTEGER, price_per_hour NUMERIC, total_price NUMERIC)
        LANGUAGE sql
        STABLE STRICT
        AS $$
            SELECT t.tariff_id, t.price_per_hour,
                   public.calculate_booking_price(p_duration_minutes, t.price_per_hour)
            FROM public.tariffs AS t
            WHERE t.is_active
              AND t.computer_class = p_computer_class
              AND p_duration_minutes > 0
              AND p_duration_minutes < 'Infinity'::numeric
              AND p_duration_minutes >= t.min_duration_minutes
              AND (
                  t.max_duration_minutes IS NULL
                  OR p_duration_minutes < t.max_duration_minutes
              )
        $$
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION find_applicable_tariff(computer_class_enum, NUMERIC)")
    op.execute("DROP FUNCTION calculate_booking_price(NUMERIC, NUMERIC)")
    op.execute("DROP TRIGGER trg_tariffs_immutable_terms ON tariffs")
    op.execute("DROP FUNCTION prevent_tariff_terms_change()")
    op.drop_constraint("fk_bookings_tariff", "bookings", type_="foreignkey")
    op.drop_column("bookings", "tariff_id")
    op.drop_table("tariffs")
    op.execute("""
        ALTER TABLE computers
        ALTER COLUMN computer_class TYPE VARCHAR(10)
        USING computer_class::TEXT
    """)
    op.create_check_constraint(
        "ck_computers_class", "computers", "computer_class IN ('standard', 'premium')"
    )
    op.execute("DROP TYPE computer_class_enum")
