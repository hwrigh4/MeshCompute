"""Provider-initiated, cache-only gVisor diagnostic in the Linux execution host."""
import asyncio
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from common.schemas.assignments import WorkAssignment
from worker.executors.compatible import ExecutionError
from worker.executors.podman import PodmanExecutor

PROBE_IMAGE = 'localhost/meshcompute-success:dev'
PROBE_COMMAND = """import os, sys, time
from pathlib import Path
assert os.getuid() == os.getgid() == 65532
assert 'MESHCOMPUTE_WORKER_TOKEN' not in os.environ
assert not Path('/var/run/docker.sock').exists()
assert os.statvfs('/').f_flag & os.ST_RDONLY
for path in ('/tmp', '/mesh/work'):
    assert os.statvfs(path).f_flag & os.ST_NOEXEC
    Path(path, 'probe').write_bytes(b'ok')
assert set(os.listdir('/sys/class/net')) <= {'lo'}
print('probe-out', flush=True)
print('probe-err', file=sys.stderr, flush=True)
time.sleep(1)
"""


def fingerprint(info, socket_path):
    """A runtime entry alone is insufficient. Podman lists missing binaries."""
    entry = (info.get('Runtimes') or {}).get('runsc') or {}
    binary = entry.get('path')
    if not binary or not os.path.isabs(binary) or not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        return None, 'Podman has no executable runsc runtime.'
    if str(info.get('CgroupVersion')) != '2':
        return None, 'Sandbox verification requires cgroup v2.'
    # Include changes to engine defaults, per-user overrides and drop-ins.
    sidecars = Path(binary).resolve().parent / 'gvisor-bin'
    paths = [Path(binary), Path(socket_path), sidecars, *sidecars.glob('*')]
    for root in (Path('/usr/share/containers'), Path('/etc/containers'),
                 Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'containers'):
        paths.extend([root / 'containers.conf', *(root / 'containers.conf.d').glob('*.conf')])
    stamps = []
    for path in sorted(paths):
        if path.exists():
            st = path.stat()
            stamps.append((str(path), st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size))
    # Changing verification policy invalidates older successful probes.
    evidence = [PROBE_COMMAND, Path('/proc/sys/kernel/random/boot_id').read_text(), stamps, entry,
                info.get('ServerVersion'), info.get('CgroupDriver'), info.get('SecurityOptions')]
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(), None


def host_cgroup(info, resources, *, sandbox):
    """Read the host hierarchy, including sandbox overhead, never guest /proc."""
    pid = int(info['State']['Pid'])
    if pid <= 0:
        raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
    proc = Path('/proc') / str(pid)
    relative = (proc / 'cgroup').read_text().strip().removeprefix('0::/')
    root = Path('/sys/fs/cgroup')
    group = (root / relative).resolve()
    if not group.is_relative_to(root) or info['Id'] not in str(group):
        raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
    # With systemd, libpod can nest the process under a scoped parent.
    for path in (group, *group.parents):
        if info['Id'] not in str(path):
            break
        quota, period = (path / 'cpu.max').read_text().split()
        if (quota != 'max' and Fraction(int(quota), int(period)) == Fraction(str(resources.cpu))
                and (path / 'memory.max').read_text().strip() == str(resources.memory_mb * 1048576)
                and (path / 'memory.swap.max').read_text().strip() == '0'
                and (path / 'pids.max').read_text().strip() == '64'):
            if sandbox:
                verify_sandbox_processes(path, pid)
            return path
    raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')


def verify_sandbox_processes(group, init_pid):
    # These are host process identities from the local engine, never marker
    # strings from an untrusted guest. Both must be charged to the same budget.
    names = {}
    for member in (group / 'cgroup.procs').read_text().split():
        args = Path('/proc', member, 'cmdline').read_bytes().split(b'\0')
        names[int(member)] = args[0]
        unsafe = {b'ignore-cgroups', b'ignore-cgroups=true', b'disable-seccomp', b'disable-seccomp=true',
                  b'network=host', b'device-cgroup=best-effort'}
        if any(arg.lstrip(b'-') in unsafe for arg in args[1:]):
            raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
    if names.get(init_pid) != b'runsc-sandbox' or b'runsc-gofer' not in names.values():
        raise ExecutionError('SANDBOX_PROCESS_UNVERIFIED')


def probe_assignment(command=None, *, profile='sandboxed', image=PROBE_IMAGE, timeout=15):
    return WorkAssignment(attempt_id=uuid4(), job_id=uuid4(), runtime='container',
                          execution_profile=profile, image=image,
                          command=command or ['python', '-I', '-c', PROBE_COMMAND],
                          resources=dict(cpu=.5, memory_mb=256), timeout_seconds=timeout,
                          lease_expires_at=datetime.now(timezone.utc), lease_duration_seconds=30,
                          renew_after_seconds=10)


async def diagnostic(socket_path, worker_id=None, before_start=None):
    backend = PodmanExecutor(socket_path, profile='sandboxed')
    backend.worker_id = worker_id
    assignment = probe_assignment()
    try:
        async with asyncio.timeout(assignment.timeout_seconds):
            image = await backend.ensure_image(assignment.image, pull=False)
            await backend.create(assignment, image)
            output = await backend.logs()
            await backend.start(before_start)
            host_cgroup(await backend.inspect(), assignment.resources, sandbox=True)
            code = await backend.wait()
            await output.finish()
            if code or output.stdout.text().strip() != 'probe-out' or output.stderr.text().strip() != 'probe-err':
                raise ExecutionError('PROBE_OUTPUT_OR_POLICY_FAILED')
    finally:
        await backend.cleanup()
