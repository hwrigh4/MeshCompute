"""Selection policy for jobs that already satisfy the worker's constraints."""
from sqlalchemy import Select

from controller.models.job import Job


def oldest_first(candidates: Select[tuple[Job]]) -> Select[tuple[Job]]:
    return candidates.order_by(Job.created_at, Job.id)
