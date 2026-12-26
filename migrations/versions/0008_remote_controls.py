"""One outstanding provider request and last advertised policy per worker."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workers", sa.Column("control", JSONB()))
    op.add_column("workers", sa.Column("last_control", JSONB()))


def downgrade():
    op.drop_column("workers", "last_control")
    op.drop_column("workers", "control")
