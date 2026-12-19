from alembic import op


revision = "0008_maintenance_history"
down_revision = "0007_booking_tariff_validation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE maintenance (
            maintenance_id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            computer_id INTEGER NOT NULL,
            employee_id INTEGER NOT NULL,
            description TEXT NOT NULL,
            status VARCHAR(10) NOT NULL DEFAULT 'open',
            reported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMPTZ,
            CONSTRAINT fk_maintenance_computer FOREIGN KEY (computer_id)
                REFERENCES computers (computer_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT fk_maintenance_employee FOREIGN KEY (employee_id)
                REFERENCES employees (employee_id) ON DELETE RESTRICT ON UPDATE RESTRICT,
            CONSTRAINT ck_maintenance_description CHECK (description ~ '[^[:space:]]'),
            CONSTRAINT ck_maintenance_status CHECK (
                (status = 'open' AND resolved_at IS NULL)
                OR (status = 'resolved' AND resolved_at IS NOT NULL)
            ),
            CONSTRAINT ck_maintenance_dates CHECK (
                isfinite(reported_at)
                AND (resolved_at IS NULL OR (isfinite(resolved_at) AND resolved_at >= reported_at))
            )
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_maintenance_open_computer
        ON maintenance (computer_id) WHERE status = 'open'
    """)
    op.create_index("ix_maintenance_computer_reported_at", "maintenance", ["computer_id", "reported_at"])


def downgrade() -> None:
    op.drop_table("maintenance")
