"""Enable GiST support for scalar equality in exclusion constraints."""

from alembic import op

revision = "0001_btree_gist"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION btree_gist")


def downgrade() -> None:
    op.execute("DROP EXTENSION btree_gist")
