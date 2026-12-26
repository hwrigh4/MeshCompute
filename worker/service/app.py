"""Install and control one per-user worker. Background runs reuse the foreground agent."""
import argparse
from contextlib import contextmanager
from getpass import getpass
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID
import zipfile

from worker import host
from worker.main import profile_arguments, CONTROLS, REJECTED_EXIT
from worker.service import accounts, credentials, managers


def service_dir():
    if sys.platform == 'win32':
        return Path(os.environ['LOCALAPPDATA']) / 'MeshCompute/Service'
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/MeshCompute/Service'
    return Path.home() / '.local/share/meshcompute-service'


@contextmanager
def process_lock(path):
    """Kernel-owned lifetime guard. A crashed process leaves no stale liveness claim."""
    with path.open('a+b') as handle:
        if sys.platform == 'win32':
            import msvcrt
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def endpoint(value):
    url = urlsplit(value)
    if (url.scheme not in ('https', 'http') or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or url.port == 0
            or any(c.isspace() for c in value)):
        raise ValueError('Invalid controller URL')
    return value.rstrip('/')


def enroll(url, name, grant=None):
    path = 'workers/enroll' if grant is not None else 'workers/register'
    worker = accounts.request(endpoint(url), 'POST', path, 201, bearer=grant,
                              payload={'name': name, 'agent_version': '0.1.0'})
    return str(UUID(worker['id'])), credentials.validate(worker['token'].encode('ascii'))


def arguments(argv):
    parser = argparse.ArgumentParser(prog='mesh-service', description='Manage your MeshCompute background worker.')
    sub = parser.add_subparsers(dest='action', required=True)
    accounts.add_commands(sub.add_parser('provider', help='Manage your account and devices'), endpoint)
    link = sub.add_parser('link', help='Link this existing worker using a one-time enrollment token')
    link.add_argument('--registration-url', type=endpoint, help='Same controller as seen from this host')
    install = sub.add_parser('install', help='Enroll, enable at login and start a worker')
    identity = install.add_mutually_exclusive_group(required=True)
    identity.add_argument('--enroll', metavar='NAME', help='Enroll a new device using a one-time token')
    identity.add_argument('--register', metavar='NAME', help='Register an unowned development lab worker')
    identity.add_argument('--id', type=UUID, help='Existing worker ID. Supply the token via environment or prompt.')
    install.add_argument('--controller-url', required=True, type=endpoint, help='Controller URL as seen from Linux')
    install.add_argument('--registration-url', type=endpoint, help='Optional controller URL as seen from this host')
    install.add_argument('--engine', choices=['auto', 'podman', 'docker'], default='auto')
    if sys.platform == 'darwin':
        install.add_argument('--machine', required=True, help='Existing Podman Machine')
        install.add_argument('--start-machine', action='store_true', help='Allow starting this machine at login')
    elif sys.platform == 'win32':
        install.add_argument('--distro', required=True, help='Existing WSL2 distribution')
    for action in ('start', 'stop', 'restart', 'uninstall', 'upgrade', 'doctor', *CONTROLS):
        command = sub.add_parser(action)
        if action == 'profiles':
            profile_arguments(command)
        if action == 'resources':
            resources = command
    for command in (install, resources):
        command.add_argument('--cpu', type=float, required=True)
        command.add_argument('--memory', type=int, required=True, metavar='MIB')
    if argv == ['_run']:
        return argparse.Namespace(action='_run')
    args = parser.parse_args(argv)
    if args.action == 'profiles' and not (args.allow or args.none):
        parser.error('profiles requires --allow PROFILE ... or --none')
    if args.action in ('install', 'resources'):
        if not math.isfinite(args.cpu) or args.cpu < 0 or args.memory < 0:
            parser.error('CPU and memory must be finite and nonnegative')
    return args


def configure(settings):
    # Service configuration is allowlisted. Never import arbitrary environment
    # variables or inherit another worker's ID, paths, credentials or engine.
    for key in list(os.environ):
        if key.upper().startswith('MESHCOMPUTE_WORKER_'):
            del os.environ[key]
    fields = {'controller_url', 'id', 'container_engine', 'cpu_limit', 'memory_limit_mb',
              'podman_machine', 'wsl_distro', 'podman_socket', 'docker_socket', 'state_dir'}
    for key in fields & settings.keys():
        os.environ[host.PREFIX + key.upper()] = str(settings[key])
    if sys.platform == 'darwin':
        os.environ['PATH'] = str(Path(settings['podman']).parent) + os.pathsep + os.defpath + ':/usr/sbin:/sbin'


def prepare_machine(settings):
    if sys.platform != 'darwin' or not settings['start_machine']:
        return
    name = settings['podman_machine']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
        raise SystemExit('Invalid Podman Machine name.')
    command = [settings['podman'], 'machine']
    info = subprocess.run(command + ['inspect', name], check=True, capture_output=True, timeout=15)
    if json.loads(info.stdout)[0]['State'].lower() == 'stopped':
        subprocess.run(command + ['start', name], check=True, timeout=120)


def runtime(directory, package):
    with zipfile.ZipFile(package) as bundle:
        source = bundle.read('worker.zip')
    if sys.platform == 'linux':
        venv = directory / 'venv'
        subprocess.run([sys.executable, '-I', '-m', 'venv', str(venv)], check=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            archive = Path(tmp) / 'meshcompute.zip'
            archive.write_bytes(source)
            subprocess.run([str(venv / 'bin/python'), '-I', '-m', 'pip', 'install',
                            '--disable-pip-version-check', '--no-input', str(archive)], check=True)
    elif host.launch(sys.platform, 'setup', ['setup'], archive=source):
        raise SystemExit('Guest setup failed. Check the selected Linux environment.')
    dispatch(directory, ['doctor'])
    atomic_write(directory / 'mesh-service.pyz', package.read_bytes())


def dispatch(directory, argv, *, token=None):
    action = argv[0]
    if token is not None:
        os.environ[host.PREFIX + 'TOKEN'] = token.decode('ascii')
    stopped = (directory / 'stopped').exists if action == 'run' else None
    if sys.platform == 'linux':
        program = [str(directory / 'venv/bin/python'), '-Iu', '-m', 'worker.guest']
        rc = host.supervise(program, host.transport_env(), host.request('linux', action, argv),
                            stop_requested=stopped)
    else:
        rc = host.launch(sys.platform, action, argv, stop_requested=stopped)
    if rc == REJECTED_EXIT and action == 'run':
        # Native managers restart failures. Keep a revoked worker stopped even
        # across logins, leaving local reclamation and uninstall available.
        (directory / 'stopped').touch()
        print('Controller rejected this worker. Check its credential and enrollment before restarting.',
              file=sys.stderr)
        return
    if rc:
        raise SystemExit(rc)


def atomic_write(path, data):
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def install(directory, args, token, enrollment):
    if (directory / 'settings.json').exists():
        raise SystemExit('A service is already installed. Use upgrade, resources or uninstall.')
    if args.id and not token:
        if not sys.stdin.isatty():
            raise SystemExit('Set MESHCOMPUTE_WORKER_TOKEN or run interactively.')
        token = getpass('Existing worker token: ')
    if args.id:
        secret = credentials.validate(token.encode('ascii'))
    if args.enroll is not None:
        enrollment = accounts.enrollment_token(enrollment)
    elif enrollment is not None:
        raise SystemExit('Use --enroll with MESHCOMPUTE_ENROLLMENT_TOKEN.')
    settings = dict(controller_url=args.controller_url, cpu_limit=args.cpu, memory_limit_mb=args.memory,
                    container_engine=args.engine, store=credentials.backend())
    for key in ('PODMAN_SOCKET', 'DOCKER_SOCKET', 'STATE_DIR'):
        if host.PREFIX + key in os.environ:
            settings[key.lower()] = os.environ[host.PREFIX + key]
    if sys.platform == 'darwin':
        podman = shutil.which('podman')
        if not podman or args.engine == 'docker':
            raise SystemExit('macOS requires Podman Machine. Check podman machine list.')
        settings.update(podman_machine=args.machine, start_machine=args.start_machine,
                        podman=str(Path(podman).absolute()), container_engine='podman')
    elif sys.platform == 'win32':
        settings['wsl_distro'] = args.distro
    configure(settings)
    prepare_machine(settings)
    runtime(directory, Path(sys.argv[0]))
    if args.id:
        worker_id = str(args.id)
    else:
        worker_id, secret = enroll(args.registration_url or args.controller_url, args.enroll or args.register,
                                   enrollment if args.enroll is not None else None)
    settings['id'] = worker_id
    vault = credentials.Credential(directory, settings['store'], worker_id)
    vault.save(secret)
    try:
        atomic_write(directory / 'settings.json', json.dumps(settings, indent=2).encode())
    except OSError:
        vault.remove()
        raise
    print(f'Configured worker {worker_id}. Use mesh-service status to check participation.')


def stop(directory):
    # Task Scheduler can kill a process without delivering SIGTERM. The
    # supervisor observes this stop request and waits for the Linux agent.
    (directory / 'stopped').touch()
    managers.manage('stop', directory)
    deadline = time.monotonic() + 75
    while True:
        with process_lock(directory / 'service.lock') as acquired:
            if acquired:
                return
        if time.monotonic() >= deadline:
            raise SystemExit('Shutdown unconfirmed. Check the guest and run mesh-service stop-all.')
        time.sleep(.25)


def background(directory, settings, vault):
    if (directory / 'stopped').exists():
        return
    if sys.platform == 'win32':
        # pythonw does not inherit console handles.
        sys.stdout = sys.stderr = (directory / 'worker.log').open('a', buffering=1)
    with process_lock(directory / 'service.lock') as acquired:
        if not acquired:
            raise SystemExit('This service already has a running worker.')
        prepare_machine(settings)
        if not (directory / 'stopped').exists():
            dispatch(directory, ['run'], token=vault.load())


def service_directory(action):
    directory = Path(sys.argv[0]).resolve().parent if action == '_run' else service_dir()
    if directory.is_symlink():
        raise SystemExit('Refusing a symlinked service directory.')
    if action == 'install':
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.is_dir():
        raise SystemExit('No service configured. Run mesh-service install --help.')
    if sys.platform != 'win32' and (directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077):
        raise SystemExit('Service directory must be private to the provider (0700).')
    marker = directory / '.meshcompute-service'
    if action == 'install' and not any(directory.iterdir()):
        marker.write_text('1')
    if (not marker.is_file() or marker.is_symlink() or marker.read_text() != '1'
            or any((directory / name).is_symlink() for name in
                   ('venv', 'settings.json', 'mesh-service.pyz', 'token.encrypted', 'worker.log',
                    'service.lock', 'stopped'))):
        raise SystemExit('Refusing an unmanaged or symlinked service installation.')
    return directory


def uninstall(directory):
    # Runtime setup and the engine check precede enrollment. A failed setup
    # can therefore leave a managed directory without a worker identity.
    stop(directory)
    managers.manage('uninstall', directory)
    config = directory / 'settings.json'
    if config.is_file():
        settings = json.loads(config.read_bytes())
        credentials.Credential(directory, settings['store'], settings['id']).remove()
        config.unlink()
    if sys.platform == 'linux' and (directory / 'venv/pyvenv.cfg').is_file():
        shutil.rmtree(directory / 'venv')
    for name in ('mesh-service.pyz', 'token.encrypted', 'stopped', 'worker.log', 'service.lock',
                 '.meshcompute-service'):
        (directory / name).unlink(missing_ok=True)
    if not any(directory.iterdir()):
        directory.rmdir()
    print('Service files removed. Provider settings remain in Linux.')


def run(args):
    if sys.platform not in ('darwin', 'linux', 'win32'):
        raise SystemExit('Unsupported service platform.')
    if sys.platform != 'win32' and os.getuid() == 0:
        raise SystemExit('Run mesh-service as the provider, without sudo.')
    os.umask(0o077)
    token = os.environ.pop(host.PREFIX + 'TOKEN', None)
    enrollment = os.environ.pop('MESHCOMPUTE_ENROLLMENT_TOKEN', None)
    if args.action == 'provider':
        return accounts.manage(args)
    directory = service_directory(args.action)
    if args.action == 'uninstall':
        return uninstall(directory)
    if args.action == 'install':
        with process_lock(directory / 'service.lock') as acquired:
            if not acquired:
                raise SystemExit('A worker or enrollment is already active.')
            install(directory, args, token, enrollment)
    config = directory / 'settings.json'
    if not config.is_file():
        raise SystemExit('Service enrollment incomplete. Run mesh-service install --help.')
    settings = json.loads(config.read_bytes())
    configure(settings)
    vault = credentials.Credential(directory, settings['store'], settings['id'])
    if args.action == 'link':
        grant = accounts.enrollment_token(enrollment)
        url = args.registration_url or endpoint(settings['controller_url'])
        accounts.request(url, 'POST', f"workers/{UUID(settings['id'])}/link", 200,
                         bearer=vault.load().decode('ascii'), enrollment=grant)
        print('Linked worker', settings['id'])
        return
    if args.action == '_run':
        return background(directory, settings, vault)
    was_stopped = (directory / 'stopped').exists()
    if args.action in ('stop', 'restart', 'upgrade'):
        stop(directory)
    if args.action == 'upgrade':
        prepare_machine(settings)
        runtime(directory, Path(sys.argv[0]))
        if was_stopped:
            print('Worker upgraded. The service remains stopped.')
            return
    if args.action in ('install', 'start', 'restart', 'upgrade'):
        (directory / 'stopped').unlink(missing_ok=True)
        managers.manage('start', directory)
        print('Background service enabled. Check mesh-service status.')
    elif args.action == 'stop':
        print('Background service stopped and login startup disabled.')
    elif args.action == 'profiles':
        dispatch(directory, ['profiles', '--none'] if args.none else ['profiles', '--allow', *args.allow])
    elif args.action == 'resources':
        dispatch(directory, ['resources', '--cpu', str(args.cpu), '--memory', str(args.memory)])
    else:
        if args.action == 'status':
            print('Service:', managers.manage('status', directory), flush=True)
        dispatch(directory, [args.action])


def main():
    try:
        run(arguments(sys.argv[1:]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, http.client.HTTPException,
            zipfile.BadZipFile) as exc:
        raise SystemExit(f'Service operation failed ({type(exc).__name__}). Check the installation, '
                         'service manager, controller URL and guest settings.') from None
