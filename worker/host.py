"""Run an installed Linux agent in one explicitly selected desktop guest."""
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from zipfile import ZipFile, ZIP_DEFLATED

from worker.main import CONTROLS


PREFIX = 'MESHCOMPUTE_WORKER_'
SETTINGS = {
    PREFIX + name for name in (
        'ID', 'TOKEN', 'CONTROLLER_URL', 'CPU_LIMIT', 'MEMORY_LIMIT_MB',
        'CONTAINER_ENGINE', 'PODMAN_SOCKET', 'DOCKER_SOCKET', 'STATE_DIR',
        'POLL_INTERVAL_SECONDS', 'MAX_POLL_BACKOFF_SECONDS', 'METRICS_PORT',
    )
} | {'MESHCOMPUTE_LOG_LEVEL', 'MESHCOMPUTE_LOG_FORMAT'}

# Only fixed scripts go through a guest shell. Source/configuration travel on stdin.
SETUP = """set -eu
umask 077
base="$HOME/.local/share/meshcompute"
mkdir -p "$base"
tmp=$(mktemp -d "$base/setup.XXXXXXXX")
trap 'rm -f "$tmp/meshcompute.zip"; rmdir "$tmp"' EXIT
cat > "$tmp/meshcompute.zip"
python3 -I -m venv "$base/venv"
"$base/venv/bin/python" -I -m pip install --disable-pip-version-check --no-input "$tmp/meshcompute.zip"
"""
START = """python="$HOME/.local/share/meshcompute/venv/bin/python"
if ! test -x "$python"; then
    echo 'Run mesh-worker setup from the MeshCompute checkout for this guest first.' >&2
    exit 1
fi
exec "$python" -Iu -m worker.guest
"""


def source_archive(root: Path) -> bytes:
    if not all((root / name).is_file() for name in ('pyproject.toml', 'worker/guest.py', 'common/__init__.py')):
        raise SystemExit('Run mesh-worker setup from the root of a MeshCompute checkout.')
    data = io.BytesIO()
    with ZipFile(data, 'w', ZIP_DEFLATED) as archive:
        archive.write(root / 'pyproject.toml', 'meshcompute/pyproject.toml')
        for package in ('worker', 'common'):
            for path in sorted((root / package).rglob('*.py')):
                if path.is_file() and not path.is_symlink():
                    archive.write(path, 'meshcompute/' + path.relative_to(root).as_posix())
    return data.getvalue()


def require_wsl2(name, env):
    result = subprocess.run(['wsl.exe', '--list', '--verbose'], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)
    # wsl.exe commonly emits UTF-16LE on a pipe. Headers and state are localized.
    encoding = 'utf-16-le' if b'\0' in result.stdout else 'utf-8-sig'
    listing = result.stdout.decode(encoding, errors='replace').lstrip('\ufeff')
    rows = (line.lstrip(' *\t').split() for line in listing.splitlines())
    if result.returncode or not any(len(row) >= 3 and row[0].casefold() == name.casefold()
                                    and row[-1] == '2' for row in rows):
        raise SystemExit('Select an installed WSL2 distribution. Check wsl.exe --list --verbose.')


def guest_command(platform, script, env):
    variable = PREFIX + ('PODMAN_MACHINE' if platform == 'darwin' else 'WSL_DISTRO')
    name = os.environ.get(variable, '')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
        raise SystemExit(f'Set {variable} to a trusted guest name using letters, digits, dots, dashes or underscores.')
    if platform == 'darwin':
        return ['podman', 'machine', 'ssh', name, script]
    require_wsl2(name, env)
    return ['wsl.exe', '--distribution', name, '--cd', '~', '--exec', '/bin/sh', '-c', script]


def request(platform, action, argv):
    values = {key: os.environ[key] for key in SETTINGS if key in os.environ}
    if action in CONTROLS or action == 'doctor':
        values.pop(PREFIX + 'TOKEN', None)
    for suffix in ('STATE_DIR', 'PODMAN_SOCKET', 'DOCKER_SOCKET'):
        if not values.get(PREFIX + suffix, '/').startswith('/'):
            raise SystemExit(f'{PREFIX}{suffix} must be an absolute Linux path in the guest.')
    if platform == 'darwin':
        if values.get(PREFIX + 'CONTAINER_ENGINE', 'auto') not in ('auto', 'podman'):
            raise SystemExit('Podman Machine requires MESHCOMPUTE_WORKER_CONTAINER_ENGINE=podman or auto.')
        values[PREFIX + 'CONTAINER_ENGINE'] = 'podman'
    data = json.dumps({'argv': argv, 'settings': values}).encode('ascii') + b'\n'
    if len(data) > 65536:
        raise SystemExit('Worker configuration exceeds the guest input limit.')
    return data


def supervise(command, env, payload, *, stop_requested=None):
    # Keep the transport alive on Ctrl-C. The Linux agent owns cleanup and
    # reporting, and also observes EOF if this host process disappears.
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signals = [signal.SIGINT, signal.SIGTERM]
    if sys.platform == 'win32':
        signals.append(signal.SIGBREAK)
    previous = {sig: signal.signal(sig, stop) for sig in signals}
    try:
        flags = 0
        streams = {}
        if sys.platform == 'win32':
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
            if sys.__stderr__ is None:  # pythonw.exe service has no console handles.
                flags |= subprocess.CREATE_NO_WINDOW
                streams = {'stdout': sys.stdout, 'stderr': sys.stderr}
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE,
                              start_new_session=sys.platform != 'win32',
                              creationflags=flags, **streams) as child:
            try:
                child.stdin.write(payload)
                child.stdin.flush()
                while not stopping and not (stop_requested and stop_requested()):
                    try:
                        return child.wait(timeout=.5)
                    except subprocess.TimeoutExpired:
                        pass
                child.stdin.write(b'\n')
                child.stdin.close()
            except BrokenPipeError:
                pass
            try:
                return child.wait(timeout=60)
            except subprocess.TimeoutExpired:
                if sys.platform == 'darwin':
                    # Podman may spawn a separate ssh client in our private session.
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
                raise SystemExit('Guest shutdown was not confirmed. Check mesh-worker status and use stop-all.') from None
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def transport_env():
    # Do not expose tokens through the transport's environment or WSLENV.
    return {k: v for k, v in os.environ.items() if not k.upper().startswith('MESHCOMPUTE_') and k != 'WSLENV'}


def launch(platform, action, argv, *, archive=None, stop_requested=None):
    env = transport_env()
    try:
        if action == 'setup':
            if archive is None:
                archive = source_archive(Path.cwd())
            command = guest_command(platform, SETUP, env)
            return subprocess.run(command, env=env, input=archive, timeout=300).returncode
        command = guest_command(platform, START, env)
        data = request(platform, action, argv)
        return supervise(command, env, data, stop_requested=stop_requested)
    except (OSError, subprocess.TimeoutExpired):
        tool = 'podman machine list' if platform == 'darwin' else 'wsl.exe --list --verbose'
        raise SystemExit(f'Could not reach the Linux guest. Check {tool} and run mesh-worker doctor.') from None
