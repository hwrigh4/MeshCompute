"""Desktop launcher regressions. No Linux-only imports, guest or credentials required."""
from io import BytesIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from worker import host
from worker.main import CONTROLS, parse_args


class HostTests(TestCase):
    def setUp(self):
        self.env = {
            'MESHCOMPUTE_WORKER_ID': 'test-id',
            'MESHCOMPUTE_WORKER_TOKEN': 'test-bearer',
            'MESHCOMPUTE_WORKER_PODMAN_MACHINE': 'my-mac',
            'MESHCOMPUTE_WORKER_WSL_DISTRO': 'Ubuntu-24.04',
            'MESHCOMPUTE_WORKER_POLL_INTERVAL_SECONDS': '.5',
            'MESHCOMPUTE_DATABASE_URL': 'private-db',
            'WSLENV': 'MESHCOMPUTE_WORKER_TOKEN',
        }
        env = {k: v for k, v in os.environ.items() if not k.startswith('MESHCOMPUTE_')}
        self.enterContext(patch.dict(os.environ, env | self.env, clear=True))

    def test_help_imports_without_linux_modules_or_dependencies(self):
        subprocess.run([sys.executable, '-S', '-m', 'worker.main', '--help'],
                       check=True, capture_output=True, timeout=10)

    def test_mac_uses_named_machine_and_private_input(self):
        with patch('worker.host.supervise', return_value=19) as run:
            self.assertEqual(host.launch('darwin', 'run', ['run']), 19)
        cmd, env, data = run.call_args.args
        self.assertEqual(cmd, ['podman', 'machine', 'ssh', 'my-mac', host.START])
        self.assertNotIn('test-bearer', str(cmd))
        self.assertNotIn('WSLENV', env)
        self.assertFalse(any(k.startswith('MESHCOMPUTE_') for k in env))
        settings = json.loads(data)['settings']
        self.assertEqual(settings['MESHCOMPUTE_WORKER_TOKEN'], 'test-bearer')
        self.assertEqual(settings['MESHCOMPUTE_WORKER_CONTAINER_ENGINE'], 'podman')
        self.assertEqual(settings['MESHCOMPUTE_WORKER_POLL_INTERVAL_SECONDS'], '.5')
        self.assertNotIn('MESHCOMPUTE_DATABASE_URL', settings)

    def test_local_controls_and_doctor_never_send_a_bearer(self):
        for action in (*CONTROLS, 'doctor'):
            argv = [action]
            if action == 'profiles':
                argv.extend(['--allow', 'sandboxed'])
            if action == 'resources':
                argv.extend(['--cpu', '0.5', '--memory', '256'])
            for platform in ('darwin', 'win32'):
                data = host.request(platform, action, argv)
                self.assertNotIn(b'test-bearer', data)
                self.assertEqual(parse_args(json.loads(data)['argv']).action, action)

    def test_wsl2_checks_exact_distribution_before_launch(self):
        listing = '\ufeff  NAME    STATUS    VERSION\r\n* Ubuntu-24.04    Wird ausgeführt     2\r\n'
        with patch('worker.host.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, listing.encode('utf-16-le'))) as probe, patch('worker.host.supervise', return_value=0) as run:
            host.launch('win32', 'work-once', ['work-once'])
        self.assertEqual(probe.call_args.args[0], ['wsl.exe', '--list', '--verbose'])
        self.assertNotIn('MESHCOMPUTE_WORKER_TOKEN', probe.call_args.kwargs['env'])
        cmd, _, data = run.call_args.args
        self.assertEqual(cmd, ['wsl.exe', '--distribution', 'Ubuntu-24.04', '--cd', '~',
                               '--exec', '/bin/sh', '-c', host.START])
        self.assertEqual(json.loads(data)['argv'], ['work-once'])
        self.assertNotIn('test-bearer', str(cmd))

    def test_wsl1_missing_distribution_and_failed_probe_are_rejected(self):
        for output, code in ((b'* Ubuntu-24.04 Running 1\n  Debian Running 2', 0),
                             (b'Ubuntu-24.04-copy Stopped 2', 0), (b'Ubuntu-24.04 Stopped 2', 1)):
            with patch('worker.host.subprocess.run', return_value=subprocess.CompletedProcess([], code, output)), \
                 patch('worker.host.supervise') as run, self.assertRaises(SystemExit):
                host.launch('win32', 'run', ['run'])
            run.assert_not_called()

    def test_unsafe_or_implicit_guest_names_rejected(self):
        for platform, setting in (('darwin', 'PODMAN_MACHINE'), ('win32', 'WSL_DISTRO')):
            for name in ('', '--help', 'bad;cmd', '../other'):
                with patch.dict(os.environ, {host.PREFIX + setting: name}), \
                     patch('worker.host.subprocess.run') as run, self.assertRaises(SystemExit):
                    host.launch(platform, 'run', ['run'])
                run.assert_not_called()

    def test_guest_paths_and_engine_cannot_silently_target_another_runtime(self):
        for setting, value in (('STATE_DIR', r'C:\Users\worker'), ('PODMAN_SOCKET', 'relative'),
                               ('CONTAINER_ENGINE', 'docker')):
            with patch.dict(os.environ, {host.PREFIX + setting: value}), self.assertRaises(SystemExit):
                host.request('darwin', 'status', ['status'])

    def test_setup_only_transfers_worker_source_and_build_metadata(self):
        with patch('worker.host.subprocess.run', return_value=subprocess.CompletedProcess([], 0)) as setup:
            host.launch('darwin', 'setup', ['setup'])
        self.assertNotIn('MESHCOMPUTE_WORKER_TOKEN', setup.call_args.kwargs['env'])
        with ZipFile(BytesIO(setup.call_args.kwargs['input'])) as archive:
            names = set(archive.namelist())
        self.assertTrue({'meshcompute/worker/guest.py', 'meshcompute/common/__init__.py',
                         'meshcompute/pyproject.toml'} <= names)
        for name in names - {'meshcompute/pyproject.toml'}:
            self.assertIn(Path(name).parts[1], ('worker', 'common'))
            self.assertTrue(name.endswith('.py'))

    def test_foreground_transport_passes_exit_status(self):
        # Run a real foreground subprocess with the same binary stdin protocol.
        code = 'import sys; sys.exit(23 if sys.stdin.buffer.readline() == b"test\\n" else 4)'
        self.assertEqual(host.supervise([sys.executable, '-c', code], os.environ.copy(), b'test\n'), 23)

    def test_interrupt_signals_guest_before_waiting_for_cleanup(self):
        child = Mock()
        child.stdin = BytesIO()
        events = []

        def wait(timeout):
            if not events:
                events.append(child.stdin.getvalue())
                signal.getsignal(signal.SIGINT)()
                raise subprocess.TimeoutExpired('transport', timeout)
            self.assertTrue(child.stdin.closed)
            return 0

        child.wait.side_effect = wait
        original = signal.getsignal(signal.SIGINT)
        with patch('worker.host.subprocess.Popen') as process:
            process.return_value.__enter__.return_value = child
            self.assertEqual(host.supervise(['transport'], {}, b'request\n'), 0)
        self.assertIs(signal.getsignal(signal.SIGINT), original)
        self.assertEqual(events, [b'request\n'])
        child.kill.assert_not_called()


@skipUnless(sys.platform == 'linux', 'The receiving agent runs inside Linux')
class GuestTests(TestCase):
    def receive(self, data):
        return subprocess.run([sys.executable, '-m', 'worker.guest'], input=data,
                              capture_output=True, timeout=10)

    def test_invalid_requests_rejected_without_displaying_input(self):
        for data in (b'not-json\n', b'{"argv":[],"settings":{}}',
                     b'{"argv":[],"settings":{"PATH":"private"}}\n'):
            result = self.receive(data)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'Invalid MeshCompute guest request', result.stderr)
            self.assertNotIn(b'private', result.stderr)

    def test_status_and_closed_host_pipe(self):
        with TemporaryDirectory() as state:
            settings = {'MESHCOMPUTE_WORKER_ID': str(uuid4()), 'MESHCOMPUTE_WORKER_TOKEN': 'test-bearer',
                        'MESHCOMPUTE_WORKER_STATE_DIR': str(Path(state).resolve()),
                        'MESHCOMPUTE_WORKER_CONTROLLER_URL': 'http://127.0.0.1:1'}
            for action in ('status', 'run'):
                with patch.dict(os.environ, settings, clear=True):
                    data = host.request('win32', action, [action])
                result = self.receive(data)
                self.assertEqual(result.returncode, 0)
                self.assertNotIn(b'test-bearer', result.stdout + result.stderr)
                if action == 'status':
                    self.assertEqual(json.loads(result.stdout)['worker_id'], settings['MESHCOMPUTE_WORKER_ID'])
                else:
                    self.assertIn(b'worker.stopped', result.stderr)
