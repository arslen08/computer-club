"""Add the user who initiated an audit event; retain historical events."""

from alembic import op
import sqlalchemy as sa

revision = "0004_audit_actor"
down_revision = "0003_bookings_payments_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("audit_log", sa.Column("user_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_audit_log_user",
        "audit_log",
        "users",
        ["user_id"],
        ["user_id"],
        ondelete="RESTRICT",
        onupdate="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint("fk_audit_log_user", "audit_log", type_="foreignkey")
    op.drop_column("audit_log", "user_id")
