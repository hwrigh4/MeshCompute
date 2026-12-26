"""Opt-in real Linux checks. No image pulls, installs or engine configuration."""
import argparse
import asyncio
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from local_test.execution import COMMANDS, SCENARIOS, clean
from local_test.lab import Lab, LabError, STATE_DIR
from local_test.provider import control, running
from local_test.real_worker import acquire, lock_file
from local_test.recovery import RecoveryLab, until
from worker.config import WorkerSettings
from worker.executors.container import ContainerExecutor
from worker.executors.sandbox import host_cgroup, probe_assignment
from worker.preemption.control import ControlStore


def selector(directory):
    settings = WorkerSettings(id=uuid4(), token='local-check', state_dir=Path(directory).resolve())
    if settings.container_engine == 'docker':
        raise SystemExit('Docker sandbox execution is unavailable. Use a rootless Podman test environment.')
    return ContainerExecutor(settings.podman_socket, settings.docker_socket, 'podman',
                             store=ControlStore(settings))


async def require_sandbox(executor):
    profiles = (await executor.refresh()).execution_profiles
    if 'sandboxed' not in profiles.supported:
        raise SystemExit('UNAVAILABLE: ' + profiles.diagnostics['sandboxed'])
    print('PASS rootless Podman, native runsc inspect, restricted execution, host cgroup v2 and output')


def run(h, profile):
    w = h.worker('profiles-' + profile)
    control(h, w, 'resume')
    control(h, w, 'profiles', '--allow', profile)
    sandbox = profile == 'sandboxed'
    if sandbox:
        control(h, w, 'refresh-profiles')

    def submit(name, image, command, timeout=30, attempts=1):
        clean(h.lab)
        tag = f'localhost/meshcompute-{image}:dev'
        if h.api.get('/images/' + tag + '/json').status_code != 200:
            raise LabError(f'Missing cached image {tag}')
        return h.lab.request('POST', '/v1/jobs', json=dict(
            name='sandbox-check-' + name, runtime='container', execution_profile=profile,
            image=tag, command=command, resources=dict(cpu=.5, memory_mb=256),
            timeout_seconds=timeout, max_attempts=attempts)).json()

    def finished(process, job, expected):
        assert process.wait(timeout=70) == 0
        attempt = h.attempt(job)
        assert attempt and attempt['state'] == expected, (job['name'], expected)
        assert attempt['requested_profile'] == attempt['actual_profile'] == profile
        assert attempt['container_engine'] == 'podman'
        assert attempt['oci_runtime'] in (('runsc',) if sandbox else ('crun', 'runc'))
        assert not h.reserved(attempt)
        assert h.api.get(f'/containers/meshcompute-{attempt["id"]}/json').status_code == 404
        print('PASS', profile, job['name'], expected, 'cleanup and release', flush=True)
        return attempt

    for name in ('success', 'failure', 'cpu', 'memory', 'monte-carlo', 'timeout', 'output', 'argv'):
        image, args, timeout, _, state, code, marker = SCENARIOS[name]
        job = submit(name, image, COMMANDS.get(name, ['python', '/app/main.py', *args]), timeout)
        result = finished(h.spawn(w, execute=True), job, state)
        if code is not None:
            assert result['exit_code'] == code
        if marker:
            assert marker in result['stdout_tail'] + result['stderr_tail']
        if name == 'output':
            assert result['stdout_truncated'] and result['stderr_truncated']
            assert result['stderr_tail'].endswith('ERR_END')

    sleep = ['python', '/app/main.py', '--seconds', '40']
    job = submit('preempt', 'sleep', sleep, timeout=55)
    process = h.spawn(w, execute=True)
    active = running(h, job)
    assert h.reserved(active)
    info = h.api.get(f'/containers/meshcompute-{active["id"]}/json').raise_for_status().json()
    host_cgroup(info, probe_assignment().resources, sandbox=sandbox)
    control(h, w, 'profiles', '--none')
    until(lambda: h.attempt(job)['lease_expires_at'] > active['lease_expires_at'], 'Lease did not renew')
    control(h, w, 'stop-all')
    finished(process, job, 'PREEMPTED')
    control(h, w, 'profiles', '--allow', profile)
    control(h, w, 'resume')

    job = submit('expiry', 'sleep', sleep, timeout=55)
    process = h.spawn(w, execute=True)
    active = running(h, job)
    h.orphans.add(active['id'])
    process.kill()
    process.wait(timeout=10)
    h.backdate(active)
    h.lost(job, state='FAILED')
    control(h, w, 'stop-all')
    assert h.api.get(f'/containers/meshcompute-{active["id"]}/json').status_code == 404
    print('PASS', profile, 'hard death, expired lease, reservation release and local orphan cleanup')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true')
    group.add_argument('--standard-only', action='store_true')
    args = parser.parse_args()
    if not args.standard_only:
        with TemporaryDirectory() as directory:
            asyncio.run(require_sandbox(selector(directory)))
    if args.check:
        return
    with ExitStack() as stack:
        for name in ('real-worker-test.lock', 'real-worker.lock'):
            if not acquire(stack.enter_context(lock_file(name))):
                raise SystemExit('Stop helper agents/tests first.')
        lab = Lab(state_file=STATE_DIR / 'sandbox-workers.json')
        stack.callback(lab.close)
        harness = RecoveryLab(lab, 'podman')
        stack.callback(harness.close)
        harness.start_controller()
        run(harness, 'standard')
        if not args.standard_only:
            run(harness, 'sandboxed')


if __name__ == '__main__':
    main()
