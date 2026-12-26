"""Sequential assignment execution and bounded idempotent reporting."""
import asyncio
from contextlib import contextmanager, suppress
import logging
import os
import socket
from time import monotonic

import httpx

from common.logging import event, attempt_context
from worker import metrics
from common.schemas.attempts import AttemptResult, AttemptStart, AttemptView
from common.schemas.states import AttemptState
from worker.agent.backoff import RetryDelay
from worker.agent.claim import claim_once, ClaimFailed, ClaimRejected
from worker.agent.leases import LeaseKeeper, LeaseLost
from worker.agent.reconciliation import observed, report_absence
from worker.agent.loop import run_agent
from worker.executors.compatible import ExecutionError
from worker.preemption.control import ControlStore, LiveAttempt

logger = logging.getLogger(__name__)


class ReportingFailed(RuntimeError):
    pass


class CleanupUnconfirmed(ReportingFailed):
    """Require local inspection when execution cleanup cannot be confirmed."""


async def report(settings, assignment, action, payload, lease=None):
    """Only idempotent mutations may retry; never claims or container starts."""
    async with httpx.AsyncClient(
        base_url=str(settings.controller_url).rstrip('/') + '/',
        headers={'Authorization': f'Bearer {settings.token.get_secret_value()}'},
        timeout=5, trust_env=False, follow_redirects=False,
    ) as client:
        for retry in range(3):
            if lease is not None:
                lease.check()
            try:
                response = await client.post(
                    f'v1/workers/{settings.id}/attempts/{assignment.attempt_id}/{action}',
                    json=payload.model_dump(mode='json'),
                )
                if response.status_code not in (408, 429) and response.status_code < 500:
                    if response.status_code != 200:
                        raise ReportingFailed(f'{action} rejected (HTTP {response.status_code}); inspect attempt {assignment.attempt_id}')
                    view = AttemptView.model_validate(response.json())
                    if view.id != assignment.attempt_id or view.job_id != assignment.job_id or view.worker_id != settings.id:
                        raise ValueError('Mismatched response')
                    expected = {'state': AttemptState.RUNNING, **payload.model_dump()} if action == 'start' else payload.model_dump()
                    if not all(getattr(view, key) == value for key, value in expected.items()):
                        raise ValueError('Mismatched response')
                    return view
            except (httpx.RequestError, ValueError):
                pass
            if retry < 2:
                await asyncio.sleep(retry + 1)
    raise ReportingFailed(f'{action} outcome unresolved for attempt {assignment.attempt_id}; inspect controller state. No new claim or assumed release.')


async def execute_assignment(settings, executor, assignment, *, continuous=False):
    store = ControlStore(settings)
    stop_sequence = assignment._provider_stop_sequence
    if stop_sequence is None:
        stop_sequence = store.read().stop_sequence
    async with LiveAttempt(settings, assignment, stop_sequence, continuous=continuous) as live:
        return await execute_leased(settings, executor, assignment, store, live)


async def execute_leased(settings, executor, assignment, store, live):
    lease = LeaseKeeper(settings, assignment)
    keeper = asyncio.create_task(lease.run())

    async def execute():
        await lease.ready.wait()
        lease.check()
        return await _execute_assignment(settings, executor, assignment, lease, live, store)

    work = asyncio.create_task(execute())
    preemption = asyncio.create_task(live.watch(store))
    try:
        done, _ = await asyncio.wait((work, keeper, preemption), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return await work
        if preemption in done:
            work.cancel()
            try:
                return await asyncio.shield(work)
            finally:
                await preemption  # Surface invalid local state only after cleanup.
        lease.lose()
        work.cancel()
        with suppress(asyncio.CancelledError, LeaseLost):
            await asyncio.shield(work)
        raise LeaseLost(lease.reason)
    except asyncio.CancelledError:
        if live.continuous and not live.cleaned:
            live.preempt('worker_stopping')
        if not work.cancelling():
            work.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await asyncio.shield(work)
        except (LeaseLost, ReportingFailed) as exc:
            # An offline report after stop-all must not replace shutdown with
            # a retryable error and let the continuous poll loop run again.
            if not live.continuous or not live.cleaned or isinstance(exc, CleanupUnconfirmed):
                raise
            event(logger, 'worker.shutdown_report_unresolved', level=logging.WARNING,
                  worker_id=settings.id, attempt_id=assignment.attempt_id, error_type=type(exc).__name__)
        raise
    finally:
        preemption.cancel()
        keeper.cancel()
        await asyncio.gather(preemption, keeper, return_exceptions=True)


async def _execute_assignment(settings, executor, assignment, lease, live, store):
    launched = None
    profile = assignment.execution_profile
    context = dict(worker_id=settings.id, job_id=assignment.job_id, attempt_id=assignment.attempt_id,
                   execution_profile=profile)
    backend = None
    output = None
    result = AttemptResult(state=AttemptState.FAILED, failure_reason='ENGINE_UNAVAILABLE')
    interrupted = False
    missing = False
    try:
        if live.blocked(store.read(), admitting=True):
            raise asyncio.CancelledError
        backend = await executor.select(profile)
        backend.worker_id = settings.id
        result.container_engine = backend.engine
        live.engine = backend.engine
        event(logger, "engine.selected", engine=backend.engine, **context)
        image = await backend.ensure_image(assignment.image)
        # Create (without launching) allows policy validation before start reporting.
        await backend.create(assignment, image)
        output = await backend.logs()
        start = AttemptStart(container_engine=backend.engine, actual_profile=profile, oci_runtime=backend.oci_runtime)
        started_view = await report(settings, assignment, 'start', start, lease)
        event(logger, 'attempt.started', **attempt_context(started_view))

        def authorize_launch():
            lease.check()
            state = store.read()
            if profile not in state.permitted:
                live.preempt('profile_permission')
            if live.blocked(state):
                raise asyncio.CancelledError

        authorize_launch()
        try:
            async with asyncio.timeout(assignment.timeout_seconds):
                await backend.start(authorize_launch)
                launched = monotonic()
                metrics.executions.labels(backend.engine).inc()
                event(logger, "container.started", engine=backend.engine, **context)
                observed(settings, assignment.attempt_id, True)
                result.exit_code = await backend.wait()
            result.state = AttemptState.SUCCEEDED if result.exit_code == 0 else AttemptState.FAILED
            result.failure_reason = None if result.exit_code == 0 else 'NONZERO_EXIT'
        except TimeoutError:
            await backend.terminate()
            result.exit_code = (await backend.inspect())['State']['ExitCode']
            result.state = AttemptState.TIMED_OUT
            result.failure_reason = 'TIMEOUT'
        await output.finish()
    except asyncio.CancelledError:
        interrupted = not lease.lost and not live.preempted
        result.state, result.failure_reason = AttemptState.FAILED, 'WORKER_INTERRUPTED'
    except ExecutionError as exc:
        missing = exc.reason == 'WORKLOAD_MISSING'
        if not missing:
            result.state, result.failure_reason = AttemptState.FAILED, exc.reason
    except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError, TimeoutError):
        result.state, result.failure_reason = AttemptState.FAILED, 'CONTAINER_START_FAILED'
    finally:
        # Also removes partially created containers when start reporting fails.
        # Never report resource release if we cannot confirm local cleanup.
        if backend:
            try:
                cleanup = asyncio.create_task(backend.cleanup())
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    # Lease loss during cleanup must not interrupt container removal.
                    interrupted = not lease.lost and not live.preempted
                    await asyncio.shield(cleanup)
            except (ExecutionError, httpx.HTTPError, OSError, TimeoutError):
                if profile == 'sandboxed':
                    store.record_sandbox(None, 'Check sandbox cleanup before running refresh-profiles.')
                raise CleanupUnconfirmed(f'Cleanup unresolved for attempt {assignment.attempt_id}; inspect its labeled container and controller reservation') from None
        if launched is not None:
            duration = monotonic() - launched
            metrics.execution_time.labels(backend.engine).observe(duration)
            metrics.profile_duration.labels(profile, backend.oci_runtime or 'unknown').observe(duration)
        if profile == 'sandboxed' and (missing or result.failure_reason in (
            'ENGINE_UNAVAILABLE', 'CONTAINER_CREATE_FAILED', 'CONTAINER_START_FAILED',
            'RESULT_CAPTURE_FAILED', 'SECURITY_POLICY_UNSUPPORTED',
        )):
            metrics.sandbox_failures.inc()
            store.record_sandbox(None, 'Sandbox failed. Run refresh-profiles locally.')
        observed(settings, assignment.attempt_id, False)
        live.cleaned = True
        live.cleanup_done.set()
    if missing and not lease.lost:
        try:
            await report_absence(settings, assignment)
        except (httpx.HTTPError, ValueError):
            logger.warning('Missing-workload report unresolved; lease recovery remains authoritative')
        lease.reason = 'Local workload disappeared; controller reconciliation/recovery owns the outcome'
        lease.lose()
    lease.check()  # Never turn lease-loss cleanup into a stale terminal report.
    if live.preempted:
        result.state, result.failure_reason = AttemptState.PREEMPTED, 'PROVIDER_PREEMPTED'
    if output:
        result.stdout_tail = output.stdout.text()
        result.stderr_tail = output.stderr.text()
        result.stdout_truncated = output.stdout.truncated
        result.stderr_truncated = output.stderr.truncated
    view = await report(settings, assignment, 'result', result, lease)
    event(logger, 'attempt.result_confirmed', **attempt_context(view))
    if interrupted:
        raise asyncio.CancelledError
    return view


async def claim_and_execute(settings, executor, *, continuous):
    assignment = await claim_once(settings, single_attempt=continuous, executor=executor)
    if assignment is None:
        return None
    if continuous:
        metrics.work_polls.labels('claimed').inc()
    event(logger, 'attempt.claimed', worker_id=settings.id, job_id=assignment.job_id, attempt_id=assignment.attempt_id)
    return await execute_assignment(settings, executor, assignment, continuous=continuous)


async def poll_work(settings, executor):
    retry = RetryDelay(settings)
    retrying = False
    while True:
        try:
            result = await claim_and_execute(settings, executor, continuous=True)
        except ClaimRejected:
            metrics.work_polls.labels('rejected').inc()
            raise
        except CleanupUnconfirmed:
            metrics.work_polls.labels('cleanup_unconfirmed').inc()
            raise
        except (ClaimFailed, LeaseLost, ReportingFailed) as exc:
            # An ambiguous response may have committed. The next cycle must
            # reconcile again before sending a fresh claim. Never adopt or
            # execute the unconfirmed assignment.
            outcome = 'claim_unresolved' if isinstance(exc, ClaimFailed) else 'attempt_unresolved'
            metrics.work_polls.labels(outcome).inc()
            delay = retry.next_delay()
            event(logger, 'worker.poll_retry',
                  level=logging.DEBUG if retrying else logging.WARNING, worker_id=settings.id,
                  outcome=outcome, error_type=type(exc).__name__, duration_seconds=round(delay, 3))
            retrying = True
            await asyncio.sleep(delay)
            continue
        if retrying:
            event(logger, 'worker.poll_recovered', worker_id=settings.id)
        retrying = False
        retry.reset()
        if result is None:
            metrics.work_polls.labels('idle').inc()
            await asyncio.sleep(settings.poll_interval_seconds)


@contextmanager
def execution_lock(settings):
    # Linux abstract socket is an atomic process-lifetime lock, no credential or
    # runtime files. A second executor for this identity on this host must stop.
    lock = socket.socket(socket.AF_UNIX)
    try:
        try:
            lock.bind(f'\0meshcompute-work-{os.getuid()}-{settings.id}')
        except OSError:
            raise ReportingFailed('Another execution process owns this local worker identity') from None
        yield
    finally:
        lock.close()


async def run_execution(settings, executor, *, continuous=False):
    with execution_lock(settings):
        ready = asyncio.Event()
        heartbeat = asyncio.create_task(run_agent(settings, executor, ready=ready, continuous=continuous))

        async def work():
            if continuous:
                await ready.wait()
                return await poll_work(settings, executor)
            try:
                await asyncio.wait_for(ready.wait(), 30)
            except TimeoutError:
                raise ReportingFailed('No confirmed heartbeat within 30 seconds; no claim made') from None
            result = await claim_and_execute(settings, executor, continuous=False)
            if result is None:
                logger.info('No work (local controls or controller 204)')
            return result

        task = asyncio.create_task(work())
        try:
            done, _ = await asyncio.wait((task, heartbeat), return_when=asyncio.FIRST_COMPLETED)
            if heartbeat in done:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await heartbeat
            return await task
        finally:
            try:
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat


async def work_once(settings, executor):
    return await run_execution(settings, executor)
