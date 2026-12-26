"""Sequential paired measurements against one cached image ID. No downloads."""
import argparse
import asyncio
import json
import math
from pathlib import Path
import platform
import statistics
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx

from local_test.sandbox import require_sandbox, selector
from worker.executors.compatible import ExecutionError, Tail
from worker.executors.container import engine_info
from worker.executors.sandbox import host_cgroup, probe_assignment, PROBE_IMAGE

WORK = {
    'startup': 'pass',
    'cpu': 'x=1\nfor i in range(4000000): x=(1664525*x+1013904223) & 0xffffffff',
    'monte-carlo': ('import random\nr=random.Random(42).random\n'
                    'print(sum(r()**2+r()**2<=1 for _ in range(500000)))'),
    'memory': 'x=bytearray(64*1024*1024)\nfor i in range(32): x[:]=x[::-1]',
    'filesystem': ('from pathlib import Path\np=Path("payload")\nb=b"x"*65536\n'
                   'for i in range(1000):\n p.write_bytes(b)\n assert p.read_bytes()==b\n p.unlink()'),
    'syscalls': 'for i in range(250000): os.getpid(); os.getuid(); os.getppid()',
}
MEASURES = ('startup_ms', 'completion_ms', 'cpu_ms', 'peak_mib', 'idle_mib', 'cleanup_ms')


class TimedOutput(Tail):
    """Timestamp actual attach delivery, including output before POST start returns."""
    def __init__(self):
        super().__init__()
        self.ready = self.done = None
        self.finished = asyncio.Event()

    def add(self, chunk):
        super().add(chunk)
        if self.ready is None and b'READY\n' in self.data:
            self.ready = perf_counter()
        if self.done is None and b'DONE\n' in self.data:
            self.done = perf_counter()
            self.finished.set()


def version(info, runtime):
    entry = info.get('Runtimes', {}).get(runtime) or {}
    binary = entry.get('path')
    if not binary or Path(binary).name != runtime or not Path(binary).is_absolute():
        return None
    try:
        result = subprocess.run([binary, '--version'], capture_output=True, timeout=5, check=True, text=True)
        return result.stdout.splitlines()[0][:160]
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def optional_number(file, key=None):
    try:
        raw = file.read_text()
        if key:
            raw = dict(line.split() for line in raw.splitlines())[key]
        return int(raw)
    except (OSError, KeyError, ValueError):
        return None


async def measure(executor, image, profile, name, meta):
    # A short post-work dwell leaves the cgroup readable even for startup.
    # Both timestamps precede it. Never subtract an estimated sleep duration.
    code = ('import os,time\nos.write(1,b"READY\\n")\n' + WORK[name]
            + '\nos.write(1,b"DONE\\n")\ntime.sleep(.4)')
    assignment = probe_assignment(['python', '-I', '-c', code], profile=profile, timeout=90)
    backend = None
    row = dict(workload=name, profile=profile, success=False)
    try:
        async with asyncio.timeout(assignment.timeout_seconds):
            backend = await executor.select(profile)
            begin = perf_counter()
            await backend.create(assignment, image)
            runtime = backend.oci_runtime
            row['oci_runtime'] = runtime
            streams = await backend.logs()
            streams.stdout = output = TimedOutput()
            await backend.start()
            info = await backend.inspect()
            group = host_cgroup(info, assignment.resources, sandbox=profile == 'sandboxed')
            if profile == 'sandboxed':
                args = Path('/proc', str(info['State']['Pid']), 'cmdline').read_bytes().split(b'\0')
                for arg in args:
                    if arg.startswith(b'--platform='):
                        meta['gvisor_platform'] = arg.split(b'=', 1)[1].decode('ascii')
            # Abnormal exits do not have a completion marker.
            while not output.finished.is_set():
                if streams.task.done():
                    raise ExecutionError('MISSING_MARKER')
                try:
                    await asyncio.wait_for(output.finished.wait(), .1)
                except TimeoutError:
                    pass
            row.update(startup_ms=1000*(output.ready-begin), completion_ms=1000*(output.done-begin))
            cpu = optional_number(group/'cpu.stat', 'usage_usec')
            peak = optional_number(group/'memory.peak')
            row['cpu_ms'] = cpu/1000 if cpu is not None else None
            row['peak_mib'] = peak/1048576 if peak is not None else None
            if name == 'startup':
                await asyncio.sleep(.1)
                idle = optional_number(group/'memory.current')
                row['idle_mib'] = idle/1048576 if idle is not None else None
            row['exit_code'] = await backend.wait()
            await streams.finish()
            row['success'] = row['exit_code'] == 0
    except (ExecutionError, httpx.HTTPError, OSError, KeyError, TypeError, ValueError, TimeoutError) as exc:
        row['error'] = getattr(exc, 'reason', type(exc).__name__)
    finally:
        if backend:
            start = perf_counter()
            await backend.cleanup()  # Abort on unconfirmed cleanup, never launch the next sample.
            row['cleanup_ms'] = 1000*(perf_counter()-start)
    return row


def summary(rows):
    good = [row for row in rows if row['success']]
    result = dict(success_rate=len(good)/len(rows), completed=len(good), trials=len(rows))
    for key in MEASURES:
        values = sorted(r[key] for r in good if r.get(key) is not None)
        result[key] = dict(n=len(values), median=statistics.median(values) if values else None,
                           p95=values[math.ceil(.95*len(values))-1] if len(values) >= 20 else None)
    return result


def display(value):
    return '—' if value is None else f'{value:.2f}'


async def run(executor, args):
    profiles = ['standard'] if args.standard_only else ['standard', 'sandboxed']
    if not args.standard_only:
        await require_sandbox(executor)
    info = await engine_info(executor.podman_socket)
    backend = await executor.select()
    try:
        image = await backend.ensure_image(PROBE_IMAGE, pull=False)
    finally:
        await backend.cleanup()
    meta = dict(architecture=platform.machine(), kernel=platform.release(), engine='podman',
                engine_version=info.get('ServerVersion'), image_id=image, gvisor_platform=args.platform,
                rootless=info.get('Rootless'), cpu=.5, memory_mib=256, swap_mib=0, pids=64,
                warmups=args.warmups, iterations=args.iterations, runtime_versions={})
    results = dict(metadata=meta, samples=[], summary={})
    print('Median / p95 (— unavailable). Startup, completion, CPU and cleanup in ms. Memory in MiB.')
    for name in WORK:
        summaries = results['summary'][name] = {}
        rows = {profile: [] for profile in profiles}
        for iteration in range(-args.warmups, args.iterations):
            for profile in profiles[::(-1 if iteration % 2 else 1)]:
                sample = await measure(executor, image, profile, name, meta)
                runtime = sample.get('oci_runtime')
                if runtime and runtime not in meta['runtime_versions']:
                    meta['runtime_versions'][runtime] = version(info, runtime)
                if iteration >= 0:
                    rows[profile].append(sample)
                    results['samples'].append(sample)
                elif not sample['success']:
                    raise SystemExit(f'{profile} {name} warm-up failed: {sample.get("error", "nonzero exit")}')
        for profile in profiles:
            stats = summaries[profile] = summary(rows[profile])
            print(f'{name:12} {profile:10} {stats["success_rate"]:4.0%}',
                  ' '.join(f'{k}={display(stats[k]["median"])}/{display(stats[k]["p95"])}' for k in MEASURES),
                  flush=True)
        if not args.standard_only:
            changes = summaries['median_overhead_percent'] = {}
            for key in MEASURES:
                base, sandbox = (summaries[p][key]['median'] for p in profiles)
                changes[key] = 100*(sandbox/base-1) if base and sandbox is not None else None
            print('  Overhead (%)', ' '.join(f'{k}={display(v)}' for k, v in changes.items()))
    print(json.dumps(meta, indent=2))
    args.output.write_text(json.dumps(results, indent=2, allow_nan=False)+'\n')
    print('Saved', args.output)
    if not all(r['success'] for r in results['samples']):
        raise SystemExit('Some measurements failed. Inspect the JSON samples.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--standard-only', action='store_true')
    parser.add_argument('--iterations', type=int, default=5)
    parser.add_argument('--warmups', type=int, default=1)
    parser.add_argument('--platform', help='Provider-reported gVisor platform when absent from host argv')
    parser.add_argument('--output', type=Path, default=Path('sandbox-benchmark.json'))
    args = parser.parse_args()
    if min(args.iterations, args.warmups) < 1:
        parser.error('Use at least one warm-up and one measured iteration.')
    with TemporaryDirectory() as directory:
        try:
            asyncio.run(run(selector(directory), args))
        except ExecutionError as exc:
            raise SystemExit(f'Benchmark aborted ({exc.reason}). Check the engine, image and cleanup.') from None


if __name__ == '__main__':
    main()
