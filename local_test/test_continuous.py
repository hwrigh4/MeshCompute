"""Focused worker lifecycle regressions without PostgreSQL or a container engine."""

import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx

from common.schemas.assignments import WorkAssignment
from common.schemas.attempts import AttemptResult, AttemptView
from common.schemas.controls import ControlRecord
from worker.agent.claim import ClaimFailed, ClaimRejected, claim_once
from worker.agent.controls import RemoteControls
from worker.agent.execution import CleanupUnconfirmed, ReportingFailed, execute_leased, poll_work, report, work_once
from worker.config import WorkerSettings
from worker.executors.compatible import ExecutionError
from worker.executors.container import ContainerExecutor, engine_info
from worker.preemption.control import ControlStore, LiveAttempt, command


class EngineSelectionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.info = {
            "podman.sock": {"OSType": "linux", "BuildahVersion": "1.0", "Rootless": True},
            "docker.sock": {"OSType": "linux"},
        }

        def transport(*, uds):
            def respond(request):
                self.assertEqual(request.method, "GET")
                if request.url.path == "/_ping":
                    return httpx.Response(200, text="OK")
                self.assertEqual(request.url.path, "/info")
                return httpx.Response(200, json=self.info[uds])
            return httpx.MockTransport(respond)

        self.enterContext(patch.object(httpx, "AsyncHTTPTransport", side_effect=transport))

    async def test_auto_rechecks_podman_mode_before_execution_and_falls_back(self):
        selector = ContainerExecutor("podman.sock", "docker.sock")
        self.assertTrue((await selector.capabilities()).container_engines.podman)
        backend = await selector.select()
        self.addAsyncCleanup(backend.client.aclose)
        self.assertEqual(backend.engine, "podman")
        self.info["podman.sock"]["Rootless"] = False
        fallback = await selector.select()
        self.addAsyncCleanup(fallback.client.aclose)
        self.assertEqual(fallback.engine, "docker")
        self.assertFalse((await selector.capabilities()).container_engines.podman)
        self.assertIsNotNone(await engine_info("podman.sock"))  # Still visible to cleanup.
        self.info["docker.sock"] = self.info["podman.sock"]
        self.assertFalse((await selector.capabilities()).healthy)
        with self.assertRaises(ExecutionError):
            await selector.select()

    async def test_explicit_podman_requires_boolean_true_and_never_falls_back(self):
        selector = ContainerExecutor("podman.sock", "docker.sock", "podman")
        for fields in ({}, {"Rootless": False}, {"Rootless": "true"}, {"Rootless": 1}):
            with self.subTest(fields=fields):
                self.info["podman.sock"] = {"OSType": "linux", "SecurityOptions": ["name=rootless"], **fields}
                capabilities = await selector.capabilities()
                self.assertFalse(capabilities.healthy)
                self.assertFalse(capabilities.container_engines.podman)
                self.assertTrue(capabilities.container_engines.docker)
                with self.assertRaises(ExecutionError):
                    await selector.select()


class ContinuousWorkerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.settings = WorkerSettings(id=uuid4(), token='test', state_dir=Path(directory).resolve() / 'state',
                                       cpu_limit=1, memory_limit_mb=256)
        self.store = ControlStore(self.settings)
        self.assignment = WorkAssignment(
            attempt_id=uuid4(), job_id=uuid4(), runtime='container', image='example',
            command=['sleep', '5'], resources={'cpu': .5, 'memory_mb': 128},
            timeout_seconds=60, lease_expires_at=datetime.now(timezone.utc),
            lease_duration_seconds=30, renew_after_seconds=10,
        )
        self.assignment._provider_stop_sequence = 0

    def mock_transport(self, handle):
        client = httpx.AsyncClient
        self.enterContext(patch.object(
            httpx, 'AsyncClient', side_effect=lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
        ))

    async def test_work_once_still_claims_once_and_stops_its_heartbeat(self):
        heartbeat_stopped = asyncio.Event()
        attempt = object()

        async def heartbeats(settings, executor, ready, continuous):
            self.assertFalse(continuous)
            ready.set()
            try:
                await asyncio.Future()
            finally:
                heartbeat_stopped.set()

        with patch('worker.agent.execution.socket') as local_socket, \
             patch('worker.agent.execution.run_agent', side_effect=heartbeats), \
             patch('worker.agent.execution.claim_once', return_value=self.assignment) as claim, \
             patch('worker.agent.execution.execute_assignment', return_value=attempt) as execute:
            self.assertIs(await work_once(self.settings, None), attempt)

        claim.assert_awaited_once_with(self.settings, single_attempt=False, executor=None)
        execute.assert_awaited_once_with(self.settings, None, self.assignment, continuous=False)
        self.assertTrue(heartbeat_stopped.is_set())
        local_socket.socket.return_value.close.assert_called_once()

    async def test_polls_after_idle_and_each_execution(self):
        events = []
        claims = iter((None, self.assignment, self.assignment))

        async def claim(settings, *, single_attempt, executor):
            self.assertTrue(single_attempt)
            events.append('claim')
            try:
                return next(claims)
            except StopIteration:
                raise ClaimRejected('test finished') from None

        async def execute(*args, **kwargs):
            events.append('execute')
            return object()

        with patch('worker.agent.execution.claim_once', side_effect=claim), \
             patch('worker.agent.execution.execute_assignment', side_effect=execute), \
             patch('worker.agent.execution.asyncio.sleep', side_effect=lambda delay: events.append(delay)):
            with self.assertRaises(ClaimRejected):
                await poll_work(self.settings, None)
        self.assertEqual(events, ['claim', 2, 'claim', 'execute', 'claim', 'execute', 'claim'])

    async def test_outage_retries_are_capped_and_reset(self):
        outcomes = [ClaimFailed('unavailable')] * 6 + [None, ClaimFailed('unavailable'), ClaimRejected('invalid')]
        with patch('worker.agent.execution.claim_once', side_effect=outcomes), \
             patch('worker.agent.backoff.uniform', side_effect=lambda low, high: high) as jitter, \
             patch('worker.agent.execution.asyncio.sleep', new_callable=AsyncMock) as sleep:
            with self.assertRaises(ClaimRejected):
                await poll_work(self.settings, None)
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [2, 4, 8, 16, 30, 30, 2, 2])
        self.assertTrue(all(c.args[0] == c.args[1] / 2 for c in jitter.call_args_list))

    async def test_ambiguous_claim_is_fenced_until_reconciliation(self):
        posts = []

        def handle(request):
            posts.append(request.url.path)
            self.assertEqual(request.content, b'{"single_attempt":true}')
            if len(posts) == 1:
                raise httpx.ReadError('claim may have committed', request=request)
            return httpx.Response(204)

        self.mock_transport(handle)
        with patch('worker.agent.reconciliation.reconcile', side_effect=[True, False, True]):
            with self.assertRaisesRegex(ClaimFailed, 'may have committed'):
                await claim_once(self.settings, single_attempt=True)
            with self.assertRaisesRegex(ClaimFailed, 'no new claim'):
                await claim_once(self.settings, single_attempt=True)
            self.assertEqual(len(posts), 1)
            self.assertIsNone(await claim_once(self.settings, single_attempt=True))
            self.assertEqual(len(posts), 2)

    async def test_unconfirmed_cleanup_stops_polling(self):
        with patch('worker.agent.execution.claim_once', return_value=self.assignment) as claim, \
             patch('worker.agent.execution.execute_assignment', side_effect=CleanupUnconfirmed('unknown')):
            with self.assertRaises(CleanupUnconfirmed):
                await poll_work(self.settings, None)
        claim.assert_awaited_once()

    async def test_ambiguous_result_replays_only_identical_terminal_report(self):
        payload = AttemptResult(state='SUCCEEDED', container_engine='podman', exit_code=0)
        view = AttemptView(
            id=self.assignment.attempt_id, job_id=self.assignment.job_id, worker_id=self.settings.id,
            attempt_number=1, created_at=datetime.now(timezone.utc), started_at=None,
            completed_at=datetime.now(timezone.utc), lease_expires_at=None, **payload.model_dump(),
        )
        posts = []

        def handle(request):
            posts.append((request.url.path, request.content))
            if len(posts) == 1:
                raise httpx.ReadError('result committed before response was lost', request=request)
            return httpx.Response(200, json=view.model_dump(mode='json'))

        self.mock_transport(handle)
        with patch('worker.agent.execution.asyncio.sleep', new_callable=AsyncMock):
            self.assertEqual(await report(self.settings, self.assignment, 'result', payload), view)
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0], posts[1])
        self.assertTrue(posts[0][0].endswith('/result'))

    async def test_stop_all_fences_an_inflight_claim_and_serializes_resume(self):
        stopping, reclaimed = asyncio.Event(), asyncio.Event()

        async def connect(*args, **kwargs):
            self.assertEqual(self.store.read().participation, 'PAUSED')
            raise ConnectionRefusedError

        async def reclaim(settings):
            stopping.set()
            await reclaimed.wait()

        with patch('worker.preemption.control.asyncio.open_unix_connection', side_effect=connect), \
             patch('worker.agent.reconciliation.reclaim_local', side_effect=reclaim), redirect_stdout(io.StringIO()):
            stop = asyncio.create_task(command(self.settings, 'stop-all'))
            await asyncio.wait_for(stopping.wait(), 1)
            resume = asyncio.create_task(command(self.settings, 'resume'))
            try:
                await asyncio.sleep(0)
                self.assertFalse(resume.done())
                self.assertFalse(self.store.read().accepts_work)
            finally:
                reclaimed.set()
                await asyncio.gather(stop, resume)

        self.assertTrue(self.store.read().accepts_work)
        stale = LiveAttempt(self.settings, self.assignment, 0, continuous=True)
        self.assertTrue(stale.blocked(self.store.read(), admitting=True))

    async def test_drain_allows_admitted_work_but_reduced_capacity_preempts(self):
        live = LiveAttempt(self.settings, self.assignment, 0, continuous=True)
        legacy = LiveAttempt(self.settings, self.assignment, 0)
        self.assertFalse(live.blocked(self.store.update('drain')))
        self.assertTrue(LiveAttempt(self.settings, self.assignment, 0).blocked(self.store.read(), admitting=True))
        self.assertFalse(live.blocked(self.store.update('resources', .5, 128)))
        reduced = self.store.update('resources', .5, 127)
        self.assertFalse(legacy.blocked(reduced))
        self.assertTrue(live.blocked(reduced))

    async def test_remote_requests_cannot_override_local_intent_or_replay(self):
        controls = RemoteControls(self.store, continuous=True)
        hardware = Mock(cpu_physical=2, memory_physical_mb=1024)
        snapshot = controls.outgoing(self.store.read(), hardware)["control"]
        now = datetime.now(timezone.utc)
        request = ControlRecord(id=uuid4(), version=snapshot.version, action="pause",
                                requested_at=now, expires_at=now, status="SENT")
        async with self.store.command_lock():
            result = await controls.apply(request, snapshot, 0, time())
            self.assertEqual(result.status, "REJECTED")
        self.assertEqual((await controls.apply(request, snapshot, 0, time() - 10)).status, "REJECTED")
        self.assertEqual((await controls.apply(request, snapshot, 0, time())).status, "APPLIED")
        self.assertEqual((await controls.apply(request, snapshot, 0, time())).status, "REJECTED")
        paused = controls.outgoing(self.store.read(), hardware)["control"]
        self.assertFalse(paused.local_hold)
        self.assertNotEqual(paused.version, snapshot.version)
        resume = request.model_copy(update=dict(action="resume", version=paused.version, id=uuid4()))
        self.store.update("pause")  # Local pause races an already delivered resume.
        self.assertEqual((await controls.apply(resume, paused, 1, time())).status, "REJECTED")
        held = controls.outgoing(self.store.read(), hardware)["control"]
        self.assertTrue(held.local_hold)
        self.assertFalse(resume.model_copy(update=dict(version=held.version)).permitted(held))
        self.assertFalse(self.store.read().accepts_work)

    async def test_remote_limits_preserve_local_ceiling_across_restart(self):
        from worker.preemption.control import LocalOverride
        self.store.update("resources", .25, 100, expected_revision=0)
        state = ControlStore(self.settings).read()
        self.assertEqual(state.local_limits, (1, 256))
        self.assertTrue(LiveAttempt(self.settings, self.assignment, 0, continuous=True).blocked(state))
        with self.assertRaises(LocalOverride):
            self.store.update("resources", 1, 257, expected_revision=1)
        restored = self.store.update("resources", 1, 256, expected_revision=1)
        self.assertEqual(restored.cpu, 1)
        self.store.update("resources", 0, 0)
        with self.assertRaises(LocalOverride):
            self.store.update("resources", .5, 128, expected_revision=3)
        self.assertFalse(self.store.read().accepts_work)

    async def test_shutdown_cleans_before_reporting_preemption(self):
        await self.assert_shutdown_cleanup(stop_first=False)

    async def test_shutdown_does_not_interrupt_cleanup_started_by_stop_all(self):
        await self.assert_shutdown_cleanup(stop_first=True)

    async def test_offline_stop_all_report_cannot_turn_shutdown_into_a_poll_retry(self):
        await self.assert_shutdown_cleanup(stop_first=True, offline=True)

    async def assert_shutdown_cleanup(self, *, stop_first, offline=False):
        self.assignment._lease_deadline = asyncio.get_running_loop().time() + 30
        live = LiveAttempt(self.settings, self.assignment, 0, continuous=True)
        running, cleaning, allow_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
        backend = AsyncMock()
        backend.engine = 'podman'
        backend.oci_runtime = 'crun'
        backend.logs.return_value = Mock(
            stdout=Mock(text=Mock(return_value=''), truncated=False),
            stderr=Mock(text=Mock(return_value=''), truncated=False),
        )

        async def wait_for_interruption():
            running.set()
            await asyncio.Future()

        async def renew_until_cancelled():
            await asyncio.Future()

        async def cleanup():
            cleaning.set()
            await allow_cleanup.wait()

        async def report_after_cleanup(settings, assignment, action, payload, lease):
            if action == 'result':
                backend.cleanup.assert_awaited_once()
                self.assertEqual(payload.state, 'PREEMPTED')
                if offline:
                    raise ReportingFailed('controller unavailable')
            return Mock()

        backend.wait.side_effect = wait_for_interruption
        backend.cleanup.side_effect = cleanup
        executor = AsyncMock()
        executor.select.return_value = backend
        with patch('worker.agent.execution.LeaseKeeper.run', side_effect=renew_until_cancelled), \
             patch('worker.agent.execution.report', side_effect=report_after_cleanup) as report_call:
            task = asyncio.create_task(execute_leased(self.settings, executor, self.assignment, self.store, live))
            await asyncio.wait_for(running.wait(), 1)
            if stop_first:
                self.store.update('stop-all')
                await asyncio.wait_for(cleaning.wait(), 1)
            task.cancel()
            await asyncio.wait_for(cleaning.wait(), 1)
            allow_cleanup.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(live.cleaned)
        self.assertEqual([call.args[2] for call in report_call.await_args_list], ['start', 'result'])
