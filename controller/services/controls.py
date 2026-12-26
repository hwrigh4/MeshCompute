"""A bounded mailbox on the worker row, serialized with claims and revocation."""
from datetime import timedelta
import logging
from uuid import uuid4

from common.logging import event
from common.schemas.controls import ControlRecord, ControlSnapshot

logger = logging.getLogger(__name__)
FRESH = timedelta(seconds=15)
DELIVERY_WINDOW = timedelta(seconds=30)
# Local stop-all can wait for live cleanup (35s) and engine discovery (30s).
RESULT_WINDOW = timedelta(seconds=90)


def last_control(worker, now):
    if not worker.last_control:
        return None
    record = ControlRecord.model_validate(worker.last_control)
    if record.expires_at <= now:
        if record.status == "PENDING":
            record.status = "EXPIRED"
        elif record.status == "SENT":
            record.status = "UNCONFIRMED"
    return record


def control_busy(worker, now):
    record = last_control(worker, now)
    return record is not None and record.status in ("PENDING", "SENT")


def fresh(worker, now):
    return worker.last_heartbeat is not None and now - worker.last_heartbeat < FRESH


def queue_control(worker, request, now):
    if (worker.revoked_at or not worker.control or not fresh(worker, now)
            or control_busy(worker, now)
            or not request.permitted(ControlSnapshot.model_validate(worker.control))):
        return None
    record = ControlRecord(**request.model_dump(), id=uuid4(), requested_at=now,
                           expires_at=now + DELIVERY_WINDOW, status="PENDING")
    worker.last_control = record.model_dump(mode="json")
    return record


def exchange_control(worker, payload, now):
    """Run before replacing last_heartbeat. Never resend an ambiguous delivery."""
    if worker.provider_id is None:
        return None
    snapshot = payload.control
    worker.control = snapshot.model_dump(mode="json") if snapshot else None
    record = last_control(worker, now)
    if not record:
        return None
    result = payload.control_result
    if record.status == "PENDING":
        if snapshot and fresh(worker, now) and record.permitted(snapshot):
            record.status = "SENT"
            record.expires_at = now + RESULT_WINDOW
        else:
            record.status = "REJECTED"
    elif record.status in ("SENT", "UNCONFIRMED") and result and result.id == record.id:
        record.status = result.status
    else:
        return None
    worker.last_control = record.model_dump(mode="json")
    event(logger, "device.control_updated", worker_id=worker.id, action=record.action, outcome=record.status)
    return record if record.status == "SENT" else None
