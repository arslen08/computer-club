from alembic import op


revision = "0018_booking_history_index"
down_revision = "0017_operational_reports"
branch_labels = None
depends_on = None


VIEW_QUERY = """
    CREATE OR REPLACE VIEW v_booking_details AS
    SELECT b.booking_id, b.client_id, c.full_name AS client_name,
           b.computer_id, pc.inventory_number, b.employee_id,
           b.tariff_id, t.name AS tariff_name, t.computer_class,
           t.price_per_hour, b.booking_type, b.start_time, b.end_time,
           b.total_price, b.status, b.created_at,
           p.payment_id, p.payment_method, p.created_at AS paid_at,
           COALESCE(p.amount, 0) AS paid_amount,
           r.payment_id AS refund_id, r.created_at AS refunded_at,
           COALESCE(r.amount, 0) AS refunded_amount,
           COALESCE(p.amount, 0) - COALESCE(r.amount, 0) AS net_amount
    FROM public.bookings AS b
    JOIN public.clients AS c ON c.client_id = b.client_id
    JOIN public.computers AS pc ON pc.computer_id = b.computer_id
    JOIN public.tariffs AS t ON t.tariff_id = b.tariff_id
"""


def upgrade() -> None:
    op.execute("CREATE INDEX ix_bookings_client_history ON bookings (client_id)")
    op.execute(VIEW_QUERY + """
        LEFT JOIN LATERAL (
            SELECT payment_id, payment_method, created_at, amount
            FROM public.payments
            WHERE booking_id = b.booking_id AND operation_type = 'payment'
            LIMIT 1
        ) AS p ON TRUE
        LEFT JOIN LATERAL (
            SELECT payment_id, created_at, amount
            FROM public.payments
            WHERE booking_id = b.booking_id AND operation_type = 'refund'
            LIMIT 1
        ) AS r ON TRUE
    """)


def downgrade() -> None:
    op.execute(VIEW_QUERY + """
        LEFT JOIN public.payments AS p
            ON p.booking_id = b.booking_id AND p.operation_type = 'payment'
        LEFT JOIN public.payments AS r
            ON r.booking_id = b.booking_id AND r.operation_type = 'refund'
    """)
    op.execute("DROP INDEX ix_bookings_client_history")
