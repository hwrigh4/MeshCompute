"""Native worker for Linux hosts and Linux guests."""
import asyncio
import json
import logging
import platform
import signal
import sys
from contextlib import suppress
from uuid import UUID

from pydantic import ValidationError

from common.logging import configure_logging, event
from worker import metrics
from worker.agent.loop import HeartbeatRejected, run_agent
from worker.agent.claim import ClaimFailed, ClaimRejected, claim_once
from worker.agent.leases import LeaseLost
from worker.agent.reconciliation import reconcile, ReconciliationFailed, ReconciliationRejected
from worker.agent.execution import ReportingFailed, execution_lock, run_execution
from worker.config import WorkerSettings
from worker.executors.compatible import ExecutionError
from worker.executors.container import ContainerExecutor
from worker.main import CONTROLS, REJECTED_EXIT
from worker.preemption.control import ControlError, ControlStore, command


def local_executor(settings):
    return ContainerExecutor(settings.podman_socket, settings.docker_socket, settings.container_engine,
                             store=ControlStore(settings))


async def serve(settings: WorkerSettings, action: str | None = None, *, supervised=False) -> None:
    loop = asyncio.get_running_loop()
    executor = local_executor(settings)
    agent = asyncio.create_task(
        run_execution(settings, executor, continuous=action == 'run')
        if action in ('run', 'work-once') else run_agent(settings, executor)
    )

    def stop():
        if supervised:
            loop.remove_reader(sys.stdin.fileno())
        if not agent.cancelling():
            agent.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    try:
        # The host holds this pipe open for the session. A stop byte or EOF
        # must take exactly the same cleanup path as a local SIGTERM.
        if supervised:
            loop.add_reader(sys.stdin.fileno(), stop)
        with suppress(asyncio.CancelledError):
            await agent
    finally:
        if supervised:
            loop.remove_reader(sys.stdin.fileno())
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


async def doctor(settings):
    executor = ContainerExecutor(settings.podman_socket, settings.docker_socket, settings.container_engine)
    backend = await executor.select()
    try:
        print(json.dumps({'system': platform.system(), 'architecture': platform.machine(),
                          'engine': backend.engine, 'socket': backend.socket_path}, indent=2))
    finally:
        await backend.client.aclose()


def run(args, *, supervised=False) -> None:
    local = args.action in CONTROLS
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        if args.action == 'doctor':
            settings = WorkerSettings(id=UUID(int=0), token='local-check')
            try:
                asyncio.run(doctor(settings))
            except ExecutionError:
                raise SystemExit("Linux container engine unavailable. Check the selected socket. Podman must report rootless mode.") from None
            return
        settings = WorkerSettings(token='local-control-no-credential') if local else WorkerSettings()
    except ValidationError:
        # Never print configuration values, even in validation errors.
        raise SystemExit("Invalid worker configuration; check MESHCOMPUTE_WORKER_* settings") from None
    logger = logging.getLogger("worker.main")
    event(logger, "worker.starting", worker_id=settings.id, action=args.action or "heartbeat")
    server = None
    try:
        if not local:
            server = metrics.serve()
        if args.action == 'refresh-profiles':
            executor = local_executor(settings)
            with execution_lock(settings):
                profiles = asyncio.run(executor.refresh()).execution_profiles
            print(profiles.model_dump_json(indent=2))
            if 'sandboxed' not in profiles.supported:
                raise SystemExit(1)
        elif local:
            asyncio.run(command(settings, args.action, args.cpu, args.memory, profiles=args.allow or []))
        elif args.action == "reconcile":
            clear = asyncio.run(reconcile(settings))
            print("Reconciled; " + ("no active reservation" if clear else "active work remains; claims blocked"))
        elif args.action == "claim":
            executor = local_executor(settings)
            assignment = asyncio.run(claim_once(settings, executor=executor))
            print(assignment.model_dump_json(indent=2) if assignment else "No work (local controls or controller 204)")
        else:
            asyncio.run(serve(settings, args.action, supervised=supervised))
    except (HeartbeatRejected, ClaimFailed, ReportingFailed, LeaseLost, ControlError, ReconciliationFailed, metrics.MetricsUnavailable) as exc:
        event(logger, "worker.failed", level=logging.ERROR, worker_id=settings.id, action=args.action or "heartbeat", error_type=type(exc).__name__)
        if supervised and args.action == 'run' and isinstance(exc, (HeartbeatRejected, ClaimRejected, ReconciliationRejected)):
            print(str(exc), file=sys.stderr)
            raise SystemExit(REJECTED_EXIT) from None
        raise SystemExit(str(exc)) from None
    except (OSError, TimeoutError, ValueError):
        message = 'Worker/control failed; inspect provider settings, permissions, and live agent.'
        if args.action == 'stop-all':
            message += ' Local cleanup is not confirmed.'
        raise SystemExit(message) from None
    finally:
        if server:
            server[0].shutdown()
            server[0].server_close()
            server[1].join(timeout=2)
    event(logger, "worker.stopped", worker_id=settings.id)
