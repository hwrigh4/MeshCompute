"""Worker regressions without a daemon, installed runtime or controller."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from common.schemas.controls import ControlRecord
from worker.agent.controls import RemoteControls
from worker.agent.execution import _execute_assignment
from worker.config import WorkerSettings
from worker.executors.compatible import ExecutionError
from worker.executors.container import ContainerExecutor
from worker.executors.podman import PodmanExecutor
from worker.executors.sandbox import probe_assignment
from worker.preemption.control import ControlStore, LiveAttempt, LocalOverride


class Profiles(IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = WorkerSettings(id=uuid4(), token='test', cpu_limit=1, memory_limit_mb=256,
                                       state_dir=Path(self.enterContext(TemporaryDirectory())).resolve())
        self.store = ControlStore(self.settings)
        self.executor = ContainerExecutor('podman.sock', 'docker.sock', store=self.store)
        self.info = dict(Rootless=True, BuildahVersion='1', CgroupVersion='2',
                         Runtimes={'runsc': {'path': '/missing/runsc'}})
        self.enterContext(patch('worker.executors.container.engine_info',
                                side_effect=lambda path: self.info if path == 'podman.sock' else {}))
        self.probe = self.enterContext(patch('worker.executors.container.diagnostic'))
        self.assignment = probe_assignment()

    async def test_missing_and_unusable_runsc_do_not_break_standard(self):
        report = (await self.executor.refresh()).execution_profiles
        self.assertEqual(report.effective, {'standard'})
        self.assertIn('executable', report.diagnostics['sandboxed'])
        self.probe.assert_not_called()
        with patch('worker.executors.container.fingerprint', return_value=('installed', None)):
            self.probe.side_effect = ExecutionError('CONTAINER_START_FAILED')
            report = (await self.executor.refresh()).execution_profiles
            self.assertIn('CONTAINER_START_FAILED', report.diagnostics['sandboxed'])
            with self.assertRaises(ExecutionError):
                await self.executor.select('sandboxed')
            self.assertEqual((await self.executor.capabilities()).execution_profiles.effective, {'standard'})
            self.probe.assert_awaited_once()
        self.info['Rootless'] = False
        self.assertEqual((await self.executor.capabilities()).execution_profiles.engine, 'docker')
        with self.assertRaises(ExecutionError):
            await self.executor.select('sandboxed')

    async def test_refresh_does_not_grant_and_changed_runtime_blocks_start(self):
        with patch('worker.executors.container.fingerprint', return_value=('a', None)) as fingerprint:
            report = (await self.executor.refresh()).execution_profiles
            self.assertEqual(report.supported, {'standard', 'sandboxed'})
            self.assertEqual(report.effective, {'standard'})
            self.store.update('profiles', profiles=['sandboxed'])
            for _ in range(3):
                self.assertEqual((await self.executor.capabilities()).execution_profiles.effective, {'sandboxed'})
            self.probe.assert_awaited_once()
            backend = await self.executor.select('sandboxed')
            self.addAsyncCleanup(backend.client.aclose)
            fingerprint.return_value = ('b', None)
            backend.verify_policy = AsyncMock()
            backend.request = AsyncMock()
            with self.assertRaises(ExecutionError):
                await backend.start()
            backend.request.assert_not_awaited()
            self.assertFalse((await self.executor.capabilities()).execution_profiles.effective)

    async def test_remote_restrict_restore_and_local_restart(self):
        state = self.store.update('profiles', profiles=['sandboxed'])
        controls = RemoteControls(self.store, True)
        snapshot = state.snapshot(uuid4(), Mock(cpu_physical=2, memory_physical_mb=1024))
        now = self.assignment.lease_expires_at
        request = ControlRecord(action='profiles', profiles=['standard'], id=uuid4(), version=snapshot.version,
                                requested_at=now, expires_at=now, status='SENT')
        self.assertEqual((await controls.apply(request, snapshot, state.revision, time())).status, 'REJECTED')
        with self.assertRaises(LocalOverride):
            self.store.update('profiles', profiles=['standard'], expected_revision=state.revision)
        request.profiles = frozenset()
        self.assertEqual((await controls.apply(request, snapshot, state.revision, time())).status, 'APPLIED')
        restarted = ControlStore(self.settings).read()
        self.assertFalse(restarted.accepts_work)
        self.assertEqual(restarted.local_profiles, {'sandboxed'})
        restored = self.store.update('profiles', profiles=['sandboxed'], expected_revision=restarted.revision)
        self.assertEqual(restored.permitted, {'sandboxed'})
        self.assertFalse(self.store.update('profiles', profiles=[]).permitted)

    async def test_native_create_and_runtime_mismatch(self):
        backend = PodmanExecutor('test.sock', profile='sandboxed')
        self.addAsyncCleanup(backend.client.aclose)
        backend.request = AsyncMock(return_value=Mock(json=lambda: dict(Id='test', OCIRuntime='crun',
                                                                       EffectiveCaps=[], BoundingCaps=[])))
        backend.client.get = AsyncMock(return_value=Mock(status_code=404))
        backend.inspect = AsyncMock(return_value=dict(Config={'User': '65532:65532'},
                                                      HostConfig=dict(NetworkMode='none', ReadonlyRootfs=True)))
        with self.assertRaisesRegex(ExecutionError, 'SECURITY_POLICY_UNSUPPORTED'):
            await backend.create(self.assignment, 'pinned')
        create, inspect = backend.request.await_args_list
        self.assertEqual(create.args[1], '/v4.0.0/libpod/containers/create')
        spec = create.kwargs['json']
        self.assertEqual(spec['oci_runtime'], 'runsc')
        self.assertEqual(spec['resource_limits']['pids'], {'limit': 64})
        self.assertEqual(inspect.args[0], 'GET')
        self.assertFalse(backend.started)

    async def test_claim_to_launch_revocation_and_setup_failure(self):
        for fail in (False, True):
            self.store.update('profiles', profiles=['sandboxed'])
            self.store.record_sandbox('valid')
            live = LiveAttempt(self.settings, self.assignment, 0, continuous=True)
            backend = AsyncMock(engine='podman', oci_runtime='runsc')
            backend.logs.return_value = None
            if fail:
                backend.create.side_effect = ExecutionError('CONTAINER_CREATE_FAILED')
            selector = AsyncMock()
            selector.select.return_value = backend

            async def report(settings, assignment, action, payload, lease):
                if action == 'start':
                    self.store.update('profiles', profiles=[])
                return payload

            with patch('worker.agent.execution.report', side_effect=report), patch('worker.agent.execution.attempt_context', return_value={}):
                result = await _execute_assignment(self.settings, selector, self.assignment,
                                                   Mock(lost=False), live, self.store)
            backend.start.assert_not_called()
            selector.select.assert_awaited_once_with('sandboxed')
            backend.cleanup.assert_awaited_once()
            self.assertEqual(result.state, 'FAILED' if fail else 'PREEMPTED')
            if fail:
                self.assertIsNone(self.store.read().sandbox_fingerprint)
            else:
                running = LiveAttempt(self.settings, self.assignment, 0, continuous=True)
                self.assertFalse(running.blocked(self.store.read()))
                self.assertTrue(running.blocked(self.store.read(), admitting=True))
