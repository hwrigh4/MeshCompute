"""Installer and service checks. No controller or login service is required."""
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

from worker.service import accounts, app, credentials, managers


class ServiceTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = self.root / 'service'
        self.worker_id = str(uuid4())
        self.secret = 'sample-url_safe'
        self.enterContext(patch.dict(os.environ, {'MESHCOMPUTE_WORKER_TOKEN': self.secret}))
        self.enterContext(patch.object(app, 'service_dir', return_value=self.directory))
        mask = os.umask(0o077)
        self.addCleanup(os.umask, mask)

    def test_portable_installation_contains_only_worker_sources(self):
        subprocess.run([sys.executable, 'installers/build.py', 'portable', '--out', self.root],
                       check=True, capture_output=True)
        program = self.root / 'mesh-service.pyz'
        result = subprocess.run([sys.executable, '-I', '-B', program, 'install', '--help'],
                                cwd=self.root, capture_output=True, check=True)
        self.assertIn(b'--controller-url', result.stdout)
        with ZipFile(program) as package:
            with ZipFile(io.BytesIO(package.read('worker.zip'))) as source:
                self.assertIn('meshcompute/worker/guest.py', source.namelist())
                for name in source.namelist():
                    self.assertTrue(name == 'meshcompute/pyproject.toml' or (
                        name.startswith(('meshcompute/worker/', 'meshcompute/common/')) and name.endswith('.py')))

    def test_service_definitions_quote_paths_and_never_include_token(self):
        program = self.root / 'Worker (50%)' / 'mesh-service.pyz'
        unit = managers.systemd_unit(sys.executable, program)
        self.assertIn(b'50%%', unit)
        self.assertIn(b'Restart=on-failure', unit)
        agent = plistlib.loads(managers.launch_agent(sys.executable, program))
        self.assertEqual(agent['ProgramArguments'][-2:], [str(program), '_run'])
        self.assertEqual(agent['ExitTimeOut'], 75)
        self.assertIn('-LogonType Interactive', managers.TASK)
        self.assertNotIn('MESHCOMPUTE_WORKER_TOKEN', managers.TASK + str(agent) + unit.decode())

    def test_local_controls_need_no_credential_lookup(self):
        settings = {'store': 'keychain', 'controller_url': 'http://127.0.0.1:1',
                    'id': self.worker_id, 'podman': '/opt/podman/bin/podman'}
        app.service_directory('install')
        (self.directory / 'settings.json').write_text(json.dumps(settings))
        with patch.object(credentials.Credential, 'load') as get, patch.object(app, 'dispatch') as forward:
            app.run(app.arguments(['stop-all']))
            self.assertNotIn('MESHCOMPUTE_WORKER_TOKEN', os.environ)
            forward.assert_called_once_with(self.directory, ['stop-all'])
            get.assert_not_called()

    def test_rejects_unmanaged_directories(self):
        self.directory.mkdir(mode=0o700)
        unrelated = self.directory / 'keep'
        unrelated.write_text('unchanged')
        with self.assertRaises(SystemExit):
            app.service_directory('install')
        self.assertEqual(unrelated.read_text(), 'unchanged')

    def install_args(self):
        args = ['install', '--controller-url', 'https://example.org', '--cpu', '1',
                '--memory', '512', '--register', 'test']
        if sys.platform == 'darwin':
            args.extend(['--machine', 'example'])
        elif sys.platform == 'win32':
            args.extend(['--distro', 'Ubuntu'])
        return args

    def test_failed_setup_can_be_removed_without_registering_or_touching_credentials(self):
        with patch.object(app, 'runtime', side_effect=SystemExit('engine unavailable')), \
             patch.object(app.shutil, 'which', return_value='/usr/bin/podman'), \
             patch.object(credentials, 'backend', return_value='keychain'), \
             patch.object(credentials, 'Credential') as vault, patch.object(app, 'enroll') as enroll, \
             patch.object(managers, 'manage') as manage:
            with self.assertRaisesRegex(SystemExit, 'engine unavailable'):
                app.run(app.arguments(self.install_args()))
            self.assertFalse((self.directory / 'settings.json').exists())
            manage.assert_not_called()
            app.run(app.arguments(['uninstall']))
            self.assertFalse(self.directory.exists())
            enroll.assert_not_called()
            vault.assert_not_called()

    def test_simultaneous_install_is_blocked_before_enrollment(self):
        directory = app.service_directory('install')
        with app.process_lock(directory / 'service.lock') as acquired, patch.object(app, 'install') as install:
            self.assertTrue(acquired)
            with self.assertRaisesRegex(SystemExit, 'already active'):
                app.run(app.arguments(self.install_args()))
            install.assert_not_called()

    def test_lifecycle_does_not_reregister_or_restart_disabled_worker(self):
        args = self.install_args()
        with patch.object(app, 'runtime'), patch.object(app, 'prepare_machine'), \
             patch.object(app.shutil, 'which', return_value='/usr/bin/podman'), \
             patch.object(credentials, 'backend', return_value='keychain'), \
             patch.object(credentials.Credential, 'save') as save, \
             patch.object(credentials.Credential, 'remove') as remove, \
             patch.object(app, 'enroll', return_value=(self.worker_id, self.secret.encode())) as enroll, \
             patch.object(managers, 'manage') as manage:
            app.run(app.arguments(args))
            config = (self.directory / 'settings.json').read_text()
            self.assertNotIn(self.secret, config)
            self.assertEqual(json.loads(config)['id'], self.worker_id)
            save.assert_called_once_with(self.secret.encode())
            with self.assertRaises(SystemExit):
                app.run(app.arguments(args))
            app.run(app.arguments(['stop']))
            app.run(app.arguments(['upgrade']))
            self.assertTrue((self.directory / 'stopped').exists())
            app.run(app.arguments(['start']))
            app.run(app.arguments(['uninstall']))
            self.assertFalse(self.directory.exists())
            self.assertEqual([call.args[0] for call in manage.call_args_list],
                             ['start', 'stop', 'stop', 'start', 'stop', 'uninstall'])
            enroll.assert_called_once()
            remove.assert_called_once()

    def test_enrollment_rejects_redirects_and_does_not_retry(self):
        client = Mock()
        client.getresponse.return_value.status = 307
        with patch.object(app.http.client, 'HTTPSConnection', return_value=client):
            with self.assertRaises(SystemExit):
                app.enroll('https://example.org', 'test')
        client.request.assert_called_once()
        client.getresponse.return_value.read.assert_not_called()

    def test_one_time_enrollment_does_not_pass_grant_to_guest_or_disk(self):
        args = self.install_args()
        args[args.index('--register')] = '--enroll'
        grant = 'single_use_token'
        os.environ['MESHCOMPUTE_ENROLLMENT_TOKEN'] = grant

        def runtime(*_):
            self.assertNotIn(grant, os.environ.values())

        with patch.object(app, 'runtime', side_effect=runtime), patch.object(app, 'prepare_machine'), \
             patch.object(app.shutil, 'which', return_value='/usr/bin/podman'), \
             patch.object(credentials, 'backend', return_value='keychain'), \
             patch.object(credentials.Credential, 'save') as save, patch.object(managers, 'manage'), \
             patch.object(accounts, 'request', return_value={'id': self.worker_id, 'token': self.secret}) as send:
            app.run(app.arguments(args))
        self.assertEqual(send.call_args.args[2], 'workers/enroll')
        self.assertEqual(send.call_args.kwargs['bearer'], grant)
        save.assert_called_once_with(self.secret.encode())
        self.assertNotIn(grant, (self.directory / 'settings.json').read_text())

    def test_provider_command_logs_out_after_error_without_local_service(self):
        args = app.arguments(['provider', 'devices', '--username', 'alice',
                              '--controller-url', 'https://example.org'])
        with patch.object(accounts.sys.stdin, 'isatty', return_value=True), \
             patch.object(accounts, 'getpass', return_value='a long private password'), \
             patch.object(accounts, 'request', side_effect=[{'token': self.secret}, SystemExit(1), None]) as send:
            with self.assertRaises(SystemExit):
                app.run(args)
            self.assertEqual([c.args[2] for c in send.call_args_list],
                             ['providers/login', 'providers/devices', 'providers/logout'])
            self.assertFalse(self.directory.exists())

    def test_service_stays_stopped_after_permanent_rejection(self):
        directory = app.service_directory('install')
        with patch.object(app.host, 'launch', return_value=app.REJECTED_EXIT), \
             patch.object(app.host, 'supervise', return_value=app.REJECTED_EXIT):
            app.dispatch(directory, ['run'], token=self.secret.encode())
        self.assertTrue((directory / 'stopped').exists())
        with patch.object(app, 'dispatch') as dispatch:
            app.background(directory, {}, Mock())
            dispatch.assert_not_called()

    def test_secret_helpers_never_put_token_in_arguments(self):
        for store in ('libsecret', 'keychain', 'systemd'):
            vault = credentials.Credential(self.root, store, self.worker_id)
            with patch.object(credentials, 'private_command', return_value=b'encrypted') as helper, \
                 patch.object(vault, 'load', return_value=self.secret.encode()):
                vault.save(self.secret.encode())
                command, data = helper.call_args.args
                self.assertNotIn(self.secret, str(command))
                self.assertIn(self.secret.encode(), data)
                if vault.path.exists():
                    self.assertEqual(vault.path.read_bytes(), b'encrypted')
                vault.remove()

    def test_invalid_secret_never_sent_to_keychain(self):
        with patch.object(credentials, 'private_command') as helper, self.assertRaises(SystemExit):
            credentials.Credential(self.root, 'keychain', self.worker_id).save(b'token\nsecond command')
        helper.assert_not_called()

    def test_failed_readback_rolls_back_only_new_encrypted_file(self):
        vault = credentials.Credential(self.root, 'systemd', self.worker_id)
        with patch.object(vault, 'transform', return_value=b'encrypted'), \
             patch.object(vault, 'load', side_effect=SystemExit('unreadable')):
            with self.assertRaisesRegex(SystemExit, 'unreadable'):
                vault.save(self.secret.encode())
            self.assertFalse(vault.path.exists())
            vault.path.write_bytes(b'previous')
            with self.assertRaises(FileExistsError):
                vault.save(self.secret.encode())
            self.assertEqual(vault.path.read_bytes(), b'previous')

    def test_lock_is_released_even_after_failure(self):
        lock = self.root / 'lock'
        with self.assertRaises(RuntimeError), app.process_lock(lock) as acquired:
            self.assertTrue(acquired)
            with app.process_lock(lock) as other:
                self.assertFalse(other)
            raise RuntimeError()
        with app.process_lock(lock) as acquired:
            self.assertTrue(acquired)

    @skipUnless(sys.platform == 'win32', 'Requires Windows PowerShell and DPAPI')
    def test_native_windows_credential_and_task_script(self):
        vault = credentials.Credential(self.root, 'dpapi', self.worker_id)
        vault.save(self.secret.encode())
        self.assertNotIn(self.secret.encode(), vault.path.read_bytes())
        self.assertEqual(vault.load(), self.secret.encode())
        vault.remove()
        check = "$ErrorActionPreference='Stop'; [void][scriptblock]::Create([Console]::In.ReadToEnd())"
        subprocess.run(credentials.powershell() + [check], input=managers.TASK.encode(), timeout=20, check=True)
