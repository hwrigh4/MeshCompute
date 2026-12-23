from alembic import context

from controller.config import get_settings
from controller.database import get_engine
from controller.models.base import Base
from controller.models.provider import Provider, ProviderSession, DeviceEnrollment  # noqa: F401
from controller.models.worker import Worker  # noqa: F401 -- register model metadata
from controller.models.job import Job  # noqa: F401 -- register model metadata
from controller.models.job_attempt import JobAttempt  # noqa: F401
from controller.models.worker_allocation import WorkerAllocation  # noqa: F401

target_metadata = Base.metadata

if context.is_offline_mode():
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    with get_engine().connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
