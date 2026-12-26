"""Receive provider requests only via the continuous worker's authenticated heartbeat."""
import asyncio
import logging
from time import time
from uuid import uuid4

from common.logging import event
from common.schemas.controls import ControlResult
from common.schemas.workers import HeartbeatResponse
from worker.preemption.control import LocalOverride, apply_command

logger = logging.getLogger(__name__)


class RemoteControls:
    def __init__(self, store, continuous):
        self.store = store
        url = store.settings.controller_url
        self.enabled = continuous and (url.scheme == "https" or url.host in ("localhost", "127.0.0.1", "[::1]"))
        self.revision = self.version = self.task = self.result = None

    def outgoing(self, state, resources):
        if not self.enabled:
            return {}
        if self.task and self.task.done():
            self.result = self.task.result()
            self.task = None
            self.revision = None
        if state.revision != self.revision:
            self.revision = state.revision
            self.version = uuid4()
        return dict(control=state.snapshot(self.version, resources), control_result=self.result)

    def receive(self, response, snapshot, sent_at):
        if not self.enabled:
            return
        reply = HeartbeatResponse.model_validate(response.json())
        if reply.id != self.store.settings.id:
            raise ValueError("Wrong worker")
        self.result = None
        request = reply.control_request
        if request is not None and request.status == "SENT" and not self.task:
            # Keep heartbeats and lease renewal independent of stop-all cleanup.
            self.task = asyncio.create_task(self.apply(request, snapshot, self.revision, sent_at))

    async def apply(self, request, snapshot, revision, sent_at):
        try:
            async with self.store.command_lock(remote=True):
                # Don't act on a delayed response (including after laptop sleep).
                if not 0 <= time() - sent_at <= 5 or not request.permitted(snapshot):
                    raise LocalOverride("Stale request or local restriction")
                await apply_command(self.store.settings, self.store, request.action,
                                    request.cpu, request.memory_mb, profiles=request.profiles, expected_revision=revision)
            status = "APPLIED"
        except LocalOverride:
            status = "REJECTED"
        except (OSError, RuntimeError, TimeoutError, ValueError):
            status = "FAILED"
        event(logger, "provider.remote_control", worker_id=self.store.settings.id,
              action=request.action, outcome=status)
        return ControlResult(id=request.id, status=status)

    async def aclose(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
