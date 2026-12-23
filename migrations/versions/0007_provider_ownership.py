"""Provider accounts, pending enrollments and revocable worker credentials."""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "providers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(256), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "provider_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("provider_id", sa.Uuid(), sa.ForeignKey("providers.id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "device_enrollments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider_id", sa.Uuid(), sa.ForeignKey("providers.id"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    for table in ("provider_sessions", "device_enrollments"):
        op.create_index(f"ix_{table}_provider_id", table, ["provider_id"])

    # Earlier workers retain their identity, credential, history and reservations.
    op.add_column("workers", sa.Column("provider_id", sa.Uuid(), sa.ForeignKey("providers.id")))
    op.add_column("workers", sa.Column("enrolled_at", sa.DateTime(timezone=True)))
    op.add_column("workers", sa.Column("revoked_at", sa.DateTime(timezone=True)))
    op.create_index("ix_workers_provider_id", "workers", ["provider_id"])
    op.alter_column("workers", "token_hash", nullable=True)
    op.create_check_constraint("ck_worker_enrollment", "workers", "(provider_id IS NULL) = (enrolled_at IS NULL)")
    op.create_check_constraint(
        "ck_worker_revocation", "workers",
        "(revoked_at IS NULL AND token_hash IS NOT NULL AND state <> 'REVOKED') OR "
        "(revoked_at IS NOT NULL AND token_hash IS NULL AND provider_id IS NOT NULL AND state = 'REVOKED')",
    )


def downgrade():
    op.execute("LOCK TABLE workers, providers IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM providers)")):
        raise RuntimeError("Cannot discard provider accounts, device ownership or revocations. Restore a pre-upgrade backup.")
    op.drop_constraint("ck_worker_revocation", "workers")
    op.drop_constraint("ck_worker_enrollment", "workers")
    op.alter_column("workers", "token_hash", nullable=False)
    op.drop_index("ix_workers_provider_id", table_name="workers")
    for name in ("revoked_at", "enrolled_at", "provider_id"):
        op.drop_column("workers", name)
    op.drop_table("device_enrollments")
    op.drop_table("provider_sessions")
    op.drop_table("providers")
