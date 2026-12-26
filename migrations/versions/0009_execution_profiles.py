"""Standard for legacy jobs. No fabricated runtime evidence for historical attempts."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workers", sa.Column("execution_profiles", JSONB()))
    for table, name in (("jobs", "execution_profile"), ("job_attempts", "requested_profile")):
        op.add_column(table, sa.Column(name, sa.String(16), nullable=False, server_default="standard"))
        op.create_check_constraint("ck_" + table + "_profile", table, f"{name} IN ('standard','sandboxed')")
    op.add_column("job_attempts", sa.Column("actual_profile", sa.String(16)))
    op.add_column("job_attempts", sa.Column("oci_runtime", sa.String(16)))
    op.create_check_constraint("ck_attempt_profile_match", "job_attempts", "actual_profile = requested_profile")
    op.create_check_constraint("ck_attempt_oci", "job_attempts", "oci_runtime IN ('crun','runc','runsc')")


def downgrade():
    # An old scheduler would run these jobs without the requested isolation.
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM jobs WHERE execution_profile='sandboxed')")):
        raise RuntimeError("Downgrade would discard sandbox requirements. Preserve the profile-aware schema.")
    for column in ("oci_runtime", "actual_profile", "requested_profile"):
        op.drop_column("job_attempts", column)
    op.drop_column("jobs", "execution_profile")
    op.drop_column("workers", "execution_profiles")
