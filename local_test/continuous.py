"""Exercise continuous workers, local controls, controller outage and real lease expiry."""

import argparse
from contextlib import ExitStack
import os
import signal
import socket
import subprocess
import time

import httpx
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.exc import SQLAlchemyError

from local_test.lab import Lab, LabError, STATE_DIR
from local_test.provider import control, queued, running, worker
from local_test.real_worker import acquire, lock_file
from local_test.recovery import RecoveryLab, until


def submit_sleep(h, name, seconds, maximum=2):
    return h.lab.request('POST', '/v1/jobs', json={
        'name': name, 'runtime': 'container', 'image': 'localhost/meshcompute-sleep:dev',
        'command': ['python', '/app/main.py', '--seconds', str(seconds)],
        'resources': {'cpu': .5, 'memory_mb': 128}, 'timeout_seconds': 60, 'max_attempts': maximum,
    }).json()


def succeeded(h, job, number=1):
    until(lambda: h.job(job)['state'] == 'SUCCEEDED', f'Job {job["name"]} did not succeed', 35)
    attempt = h.attempt(job, number)
    assert attempt['state'] == 'SUCCEEDED' and not h.reserved(attempt)
    return attempt


def worker_outcomes(port):
    body = httpx.get(f'http://127.0.0.1:{port}/metrics', timeout=2, trust_env=False).raise_for_status().text
    return {
        sample.labels['outcome']: sample.value
        for metric in text_string_to_metric_families(body)
        for sample in metric.samples
        if sample.name == 'meshcompute_worker_work_polls_total'
    }


def run(h):
    a, b = h.worker('continuous-a'), h.worker('continuous-b')
    for identity in (a, b):
        control(h, identity, 'resources', '--cpu', '1', '--memory', '256')
        control(h, identity, 'resume')

    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        metrics_port = probe.getsockname()[1]
    poll_env = {'MESHCOMPUTE_WORKER_POLL_INTERVAL_SECONDS': '.4',
                'MESHCOMPUTE_WORKER_MAX_POLL_BACKOFF_SECONDS': '2'}
    process_a = h.spawn(a, action='run', env_overrides=poll_env | {
        'MESHCOMPUTE_WORKER_METRICS_PORT': str(metrics_port),
    })
    process_b = h.spawn(b, action='run', env_overrides=poll_env | {'MESHCOMPUTE_WORKER_METRICS_PORT': ''})
    until(lambda: all(worker(h, w)['state'] == 'HEALTHY' for w in (a, b)), 'Workers never became healthy')

    first = submit_sleep(h, 'continuous-first', 8)
    second = submit_sleep(h, 'continuous-second', 8)
    third = queued(h, 'continuous-next')
    one, two = running(h, first), running(h, second)
    assert {one['worker_id'], two['worker_id']} == {a['id'], b['id']}
    assert h.reserved(one) and h.reserved(two) and h.attempt(third) is None
    for job in (first, second, third):
        succeeded(h, job)
    print('PASS two idle workers discover queued jobs, run independently and take subsequent work', flush=True)

    initial_failures = worker_outcomes(metrics_port).get('claim_unresolved', 0)
    h.stop_controller()
    time.sleep(7)
    assert process_a.poll() is None and process_b.poll() is None
    failures = worker_outcomes(metrics_port).get('claim_unresolved', 0) - initial_failures
    assert 1 <= failures <= 5, f'Unexpected poll failure count during outage: {failures}'
    h.start_controller()
    succeeded(h, queued(h, 'continuous-controller-returned'))
    print('PASS idle outage backs off, processes survive and resume claiming after controller restart', flush=True)

    control(h, b, 'pause')  # Isolate local control checks to A.
    control(h, a, 'pause')
    paused = queued(h, 'continuous-paused')
    until(lambda: all(worker(h, w)['state'] == 'PAUSED' for w in (a, b)), 'Pause not advertised')
    assert h.attempt(paused) is None
    control(h, a, 'resume')
    succeeded(h, paused)

    draining = submit_sleep(h, 'continuous-draining', 8)
    active = running(h, draining)
    before = worker(h, a)['last_heartbeat']
    control(h, a, 'drain')
    after_drain = queued(h, 'continuous-after-drain')
    until(lambda: worker(h, a)['state'] == 'DRAINING' and worker(h, a)['last_heartbeat'] > before,
          'Live worker did not heartbeat during drain')
    assert h.reserved(active)
    succeeded(h, draining)
    assert h.attempt(after_drain) is None
    control(h, a, 'resume')
    succeeded(h, after_drain)
    print('PASS pause and drain block new work, heartbeats continue and resume restarts execution', flush=True)

    reduced = submit_sleep(h, 'continuous-reduced', 8)
    running(h, reduced)
    control(h, a, 'resources', '--cpu', '.25', '--memory', '64')
    until(lambda: h.attempt(reduced)['state'] == 'PREEMPTED', 'Reduction did not preempt excess work')
    assert h.attempt(reduced, 2) is None
    control(h, a, 'resources', '--cpu', '1', '--memory', '256')
    succeeded(h, reduced, 2)

    reclaimed = submit_sleep(h, 'continuous-stop-all', 20, maximum=1)
    active = running(h, reclaimed)
    after_stop = queued(h, 'continuous-after-stop')
    control(h, a, 'stop-all')
    until(lambda: h.attempt(reclaimed)['state'] == 'PREEMPTED', 'stop-all did not preempt')
    assert h.api.get(f'/containers/meshcompute-{active["id"]}/json').status_code == 404
    time.sleep(1)
    assert h.attempt(after_stop) is None and control(h, a, 'status')['participation'] == 'PAUSED'
    control(h, a, 'resume')
    succeeded(h, after_stop)
    print('PASS contribution reduction and stop-all reclaim work; stop-all fences the next claim', flush=True)

    killed = submit_sleep(h, 'continuous-hard-death', 8)
    active = running(h, killed)
    assert active['worker_id'] == a['id']
    h.orphans.add(active['id'])
    process_a.kill()
    process_a.wait(timeout=10)
    control(h, b, 'resume')
    until(lambda: h.attempt(killed)['state'] == 'LOST', 'Hard death did not expire the real lease', 45)
    assert h.attempt(killed)['failure_reason'] == 'LEASE_EXPIRED' and not h.reserved(active)
    assert succeeded(h, killed, 2)['worker_id'] == b['id']

    shutdown = submit_sleep(h, 'continuous-sigterm', 20, maximum=1)
    active = running(h, shutdown)
    process_b.send_signal(signal.SIGTERM)
    assert process_b.wait(timeout=40) == 0
    assert h.attempt(shutdown)['state'] == 'PREEMPTED'
    assert not h.reserved(active)
    assert h.api.get(f'/containers/meshcompute-{active["id"]}/json').status_code == 404
    print('PASS SIGKILL recovers on the other worker; SIGTERM cleans locally and releases a live lease', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', choices=['auto', 'podman', 'docker'],
                        default=os.environ.get('MESHCOMPUTE_WORKER_CONTAINER_ENGINE', 'auto'))
    args = parser.parse_args()
    lab = None
    try:
        with ExitStack() as stack:
            for name in ('real-worker-test.lock', 'real-worker.lock'):
                if not acquire(stack.enter_context(lock_file(name))):
                    raise LabError('Stop helper agents/tests before test-continuous')
            lab = Lab(state_file=STATE_DIR / 'continuous-workers.json')
            harness = RecoveryLab(lab, args.engine)
            try:
                harness.start_controller()
                run(harness)
            finally:
                harness.close()
    except (LabError, AssertionError) as exc:
        raise SystemExit(f'FAIL {exc}; results retained, inspect make dev-state') from None
    except (SQLAlchemyError, httpx.HTTPError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f'Continuous checks failed ({type(exc).__name__}); inspect local configuration/state') from None
    finally:
        if lab:
            lab.close()


if __name__ == '__main__':
    main()
