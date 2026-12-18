"""Create bookings, payments and the audit log."""

from alembic import op

revision = "0003_bookings_payments_audit"
down_revision = "0002_core_entities"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE bookings (
            booking_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            client_id INTEGER NOT NULL,
            computer_id INTEGER NOT NULL,
            employee_id INTEGER,
            booking_type VARCHAR(10) NOT NULL,
            start_time TIMESTAMPTZ NOT NULL,
            end_time TIMESTAMPTZ NOT NULL,
            total_price NUMERIC(8,2) NOT NULL,
            status VARCHAR(15) NOT NULL DEFAULT 'confirmed',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_bookings_client FOREIGN KEY (client_id)
                REFERENCES clients (client_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_bookings_computer FOREIGN KEY (computer_id)
                REFERENCES computers (computer_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_bookings_employee FOREIGN KEY (employee_id)
                REFERENCES employees (employee_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_bookings_type CHECK (booking_type IN ('online', 'walk_in')),
            CONSTRAINT ck_bookings_employee CHECK (
                (booking_type = 'online' AND employee_id IS NULL)
                OR (booking_type = 'walk_in' AND employee_id IS NOT NULL)
            ),
            CONSTRAINT ck_bookings_interval CHECK (start_time < end_time),
            CONSTRAINT ck_bookings_price CHECK (total_price > 0 AND total_price <> 'NaN'::numeric),
            CONSTRAINT ck_bookings_status CHECK (
                status IN ('confirmed', 'cancelled', 'no_show')
            ),
            CONSTRAINT ex_bookings_computer_period EXCLUDE USING gist (
                computer_id WITH =,
                tstzrange(start_time, end_time, '[)') WITH &&
            ) WHERE (status = 'confirmed')
        )
    """)

    op.execute("""
        CREATE TABLE payments (
            payment_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            booking_id INTEGER NOT NULL,
            operation_type VARCHAR(10) NOT NULL,
            amount NUMERIC(8,2) NOT NULL,
            payment_method VARCHAR(10) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT fk_payments_booking FOREIGN KEY (booking_id)
                REFERENCES bookings (booking_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT uq_payments_booking_operation UNIQUE (booking_id, operation_type),
            CONSTRAINT ck_payments_type CHECK (operation_type IN ('payment', 'refund')),
            CONSTRAINT ck_payments_amount CHECK (amount > 0 AND amount <> 'NaN'::numeric),
            CONSTRAINT ck_payments_method CHECK (payment_method IN ('cash', 'card', 'sbp'))
        )
    """)

    op.execute("""
        CREATE TABLE audit_log (
            audit_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            table_name VARCHAR(50) NOT NULL,
            record_id INTEGER NOT NULL,
            action VARCHAR(10) NOT NULL,
            old_data JSONB,
            new_data JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_audit_log_action CHECK (action IN ('INSERT', 'UPDATE', 'DELETE')),
            CONSTRAINT ck_audit_log_data CHECK (
                (action = 'INSERT' AND old_data IS NULL AND new_data IS NOT NULL)
                OR (action = 'UPDATE' AND old_data IS NOT NULL AND new_data IS NOT NULL)
                OR (action = 'DELETE' AND old_data IS NOT NULL AND new_data IS NULL)
            )
        )
    """)


def downgrade() -> None:
    op.drop_table("audit_log")
    op.drop_table("payments")
    op.drop_table("bookings")
