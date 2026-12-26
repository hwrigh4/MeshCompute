from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import Boolean, String, CheckConstraint, DateTime, Enum, ForeignKey, Integer, Index, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from common.schemas.states import AttemptState
from controller.models.base import Base


class JobAttempt(Base):
    __tablename__ = "job_attempts"
    __table_args__ = (
        Index('ix_job_attempts_state_lease', 'state', 'lease_expires_at'),
        CheckConstraint("state NOT IN ('LEASED', 'RUNNING') OR lease_expires_at IS NOT NULL", name='ck_active_attempt_lease'),
        UniqueConstraint("job_id", "attempt_number", name="uq_job_attempt_number"),
        CheckConstraint("requested_profile IN ('standard','sandboxed')", name="ck_job_attempts_profile"),
        CheckConstraint("actual_profile = requested_profile", name="ck_attempt_profile_match"),
        CheckConstraint("oci_runtime IN ('crun','runc','runsc')", name="ck_attempt_oci"),
        CheckConstraint("container_engine IS NULL OR container_engine IN ('podman', 'docker')", name="ck_attempt_engine"),
        CheckConstraint("octet_length(stdout_tail) <= 65536 AND octet_length(stderr_tail) <= 65536", name="ck_attempt_log_bytes"),
        CheckConstraint("attempt_number >= 1", name="ck_attempt_number_positive"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    job_id: Mapped[UUID] = mapped_column(ForeignKey("jobs.id"))
    worker_id: Mapped[UUID] = mapped_column(ForeignKey("workers.id"), index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    state: Mapped[AttemptState] = mapped_column(
        Enum(AttemptState, native_enum=False, length=16), default=AttemptState.LEASED
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_profile: Mapped[str] = mapped_column(String(16), server_default="standard")
    actual_profile: Mapped[str | None] = mapped_column(String(16))
    oci_runtime: Mapped[str | None] = mapped_column(String(16))
    container_engine: Mapped[str | None] = mapped_column(String(16))
    exit_code: Mapped[int | None] = mapped_column(Integer)
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    stdout_tail: Mapped[str | None] = mapped_column(String(65536))
    stderr_tail: Mapped[str | None] = mapped_column(String(65536))
    stdout_truncated: Mapped[bool] = mapped_column(Boolean, server_default="false")
    stderr_truncated: Mapped[bool] = mapped_column(Boolean, server_default="false")
