"""Worker-local provider intent and live-session status. No credentials or recovery."""
import asyncio
import logging
from contextlib import asynccontextmanager, contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from common.logging import event
from common.schemas.profiles import Profile, STANDARD
from common.schemas.controls import ControlSnapshot


class ControlError(RuntimeError):
    pass


class LocalOverride(ControlError):
    """A local command or changed policy takes priority over the dashboard."""


class ProviderState(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    participation: Literal['HEALTHY', 'PAUSED', 'DRAINING'] = 'HEALTHY'
    cpu: float = Field(ge=0)
    memory_mb: int = Field(ge=0)
    revision: int = Field(default=0, ge=0)
    stop_sequence: int = Field(default=0, ge=0)
    remote_hold: bool = False
    # Retain the provider's local maximum while a remote reduction is in force.
    local_cpu: float | None = Field(default=None, ge=0)
    local_memory_mb: int | None = Field(default=None, ge=0)
    local_profiles: frozenset[Profile] = STANDARD
    remote_profiles: frozenset[Profile] | None = None
    sandbox_fingerprint: str | None = None
    sandbox_failure: str | None = None

    @property
    def permitted(self):
        if self.remote_profiles is None:
            return self.local_profiles
        return self.local_profiles & self.remote_profiles

    @property
    def local_hold(self):
        return self.participation != 'HEALTHY' and not self.remote_hold

    @property
    def local_limits(self):
        cpu = self.cpu if self.local_cpu is None else self.local_cpu
        memory = self.memory_mb if self.local_memory_mb is None else self.local_memory_mb
        return cpu, memory

    def snapshot(self, version, resources):
        cpu, memory = self.local_limits
        return ControlSnapshot(version=version, local_hold=self.local_hold, local_profiles=self.local_profiles,
                               cpu_limit=min(cpu, resources.cpu_physical),
                               memory_limit_mb=min(memory, resources.memory_physical_mb))

    @property
    def accepts_work(self):
        return bool(self.permitted) and self.participation == 'HEALTHY' and self.cpu > 0 and self.memory_mb > 0


class ControlStore:
    def __init__(self, settings):
        self.settings = settings
        self.directory = Path(settings.state_dir).expanduser() / str(settings.id)
        if any(path.is_symlink() for path in (self.directory, *self.directory.parents)):
            raise ControlError('Refusing symlinked provider state directory')
        for path in (self.directory.parent, self.directory):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
                raise ControlError('Provider state directory must belong to this user with mode 0700')
        with self.lock():
            if (self.directory / 'provider.json').is_symlink():
                raise ControlError('Refusing symlinked provider state')
            if not (self.directory / 'provider.json').exists():
                self.write(ProviderState(cpu=settings.cpu_limit, memory_mb=settings.memory_limit_mb))

    def open(self, name, flags):
        fd = os.open(self.directory / name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise ControlError('Provider state files require owner-only access (0600)')
        return fd

    @contextmanager
    def lock(self):
        fd = self.open('provider.lock', os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    @asynccontextmanager
    async def command_lock(self, *, remote=False):
        # Resume must wait for a concurrent stop-all's local cleanup to finish.
        fd = self.open('command.lock', os.O_CREAT | os.O_RDWR)
        try:
            async with asyncio.timeout(70):
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if remote:
                            raise LocalOverride('Local control in progress') from None
                        await asyncio.sleep(.1)
            yield
        finally:
            os.close(fd)

    def read(self):
        try:
            with os.fdopen(self.open('provider.json', os.O_RDONLY)) as source:
                value = source.read(4097)
            if len(value) > 4096:
                raise ValueError()
            return ProviderState.model_validate_json(value)
        except (OSError, ValueError):
            raise ControlError('Cannot read provider state; inspect permissions/configuration') from None

    def write(self, state):
        fd, name = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(fd, 'w') as target:
                target.write(state.model_dump_json(exclude_defaults=True))
                target.flush()
                os.fsync(target.fileno())
            os.replace(name, self.directory / 'provider.json')
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(name).unlink(missing_ok=True)

    def record_sandbox(self, fingerprint, failure=None):
        with self.lock():
            state = self.read()
            state.sandbox_fingerprint = fingerprint
            state.sandbox_failure = failure
            state.revision += 1
            self.write(state)

    def update(self, action, cpu=None, memory=None, *, profiles=None, expected_revision=None):
        with self.lock():
            state = self.read()
            remote = expected_revision is not None
            if remote and state.revision != expected_revision:
                raise LocalOverride('Provider state changed')
            values = state.model_dump()
            if action in ('pause', 'resume', 'drain', 'stop-all'):
                if remote and state.local_hold and action != 'stop-all':
                    raise LocalOverride('Participation is held locally')
                values['participation'] = {'pause': 'PAUSED', 'resume': 'HEALTHY', 'drain': 'DRAINING', 'stop-all': 'PAUSED'}[action]
                values['remote_hold'] = remote and not state.local_hold and action != 'resume'
            if action == 'stop-all':
                values['stop_sequence'] += 1
            if action == 'profiles':
                if profiles is None:
                    raise ValueError('Missing execution profiles')
                if remote:
                    if not set(profiles) <= state.local_profiles:
                        raise LocalOverride('Profile exceeds local authorization')
                    values.update(remote_profiles=profiles)
                else:
                    values.update(local_profiles=profiles, remote_profiles=None)
            if action == 'resources':
                if remote:
                    values['local_cpu'], values['local_memory_mb'] = state.local_limits
                    if cpu > values['local_cpu'] or memory > values['local_memory_mb']:
                        raise LocalOverride('Contribution exceeds local limits')
                else:
                    values.update(local_cpu=None, local_memory_mb=None)
                values.update(cpu=cpu, memory_mb=memory)
            values['revision'] += 1
            state = ProviderState.model_validate(values)
            self.write(state)
            return state


def same_user(writer):
    peer = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack('3i', peer)[1] == os.getuid()


def address(settings):
    return f'\0meshcompute-control-{os.getuid()}-{settings.id}'


class LiveAttempt:
    """Track a live attempt without adopting orphan containers on restart."""
    def __init__(self, settings, assignment, stop_sequence, *, continuous=False):
        self.settings, self.assignment = settings, assignment
        self.stop_sequence = stop_sequence
        self.continuous = continuous
        self.preempted = False
        self.cleaned = False
        self.cleanup_done = asyncio.Event()
        self.engine = None
        self.server = None
        self.handlers = set()

    async def __aenter__(self):
        self.server = await asyncio.start_unix_server(self.handle, path=address(self.settings), limit=1024)
        return self

    async def __aexit__(self, *args):
        self.server.close()
        await self.server.wait_closed()
        self.cleanup_done.set()  # Wake waiters even on failure, with cleaned=False.
        if self.handlers:
            done, pending = await asyncio.wait(self.handlers, timeout=2)
            for task in pending:
                task.cancel()
            await asyncio.gather(*done, *pending, return_exceptions=True)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        try:
            if not same_user(writer):
                return
            async with asyncio.timeout(35):
                request = await reader.readline()
                if request == b'wait-clean\n':
                    await self.cleanup_done.wait()
                elif request != b'status\n':
                    return
            writer.write(json.dumps({'attempt_id': str(self.assignment.attempt_id),
                                     'container': 'meshcompute-' + str(self.assignment.attempt_id),
                                     'engine': self.engine, 'local_cleanup_confirmed': self.cleaned}).encode() + b'\n')
            await asyncio.wait_for(writer.drain(), 1)
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            self.handlers.discard(task)

    def preempt(self, reason):
        if not self.preempted:
            self.preempted = True
            event(logging.getLogger(__name__), 'provider.attempt_preempting',
                  worker_id=self.settings.id, attempt_id=self.assignment.attempt_id, outcome=reason)

    def blocked(self, state, *, admitting=False):
        if state.stop_sequence != self.stop_sequence:
            self.preempt('stop_all')
        elif admitting and self.assignment.execution_profile not in state.permitted:
            self.preempt('profile_permission')
        elif admitting and not state.accepts_work:
            self.preempt('participation')
        elif (self.continuous or admitting) and (
            self.assignment.resources.cpu > state.cpu or self.assignment.resources.memory_mb > state.memory_mb
        ):
            self.preempt('contribution')
        return self.preempted

    async def watch(self, store):
        while True:
            if not self.cleaned and not self.preempted and self.blocked(store.read()):
                return
            await asyncio.sleep(.1)


async def live_status(settings):
    try:
        async with asyncio.timeout(2):
            reader, writer = await asyncio.open_unix_connection(address(settings), limit=4096)
            try:
                if not same_user(writer):
                    raise ControlError('Local execution socket belongs to another user')
                writer.write(b'status\n')
                await writer.drain()
                return json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (ConnectionRefusedError, FileNotFoundError):
        return None


async def command(settings, action, cpu=None, memory=None, *, profiles=None):
    store = ControlStore(settings)
    if action == 'status':
        return await apply_command(settings, store, action, cpu, memory, profiles=profiles)
    async with store.command_lock():
        return await apply_command(settings, store, action, cpu, memory, profiles=profiles)


async def apply_command(settings, store, action, cpu, memory, *, profiles=None, expected_revision=None):
    """The caller holds command_lock for mutations. Only remote actions pass a revision."""
    # Publish PAUSED and advance the stop sequence before looking for a live
    # session. In-flight claims must see the fence even if they have no socket yet.
    state = store.read() if action == 'status' else store.update(
        action, cpu, memory, profiles=profiles, expected_revision=expected_revision,
    )
    connection = None
    if action == 'stop-all':
        try:
            async with asyncio.timeout(2):
                connection = await asyncio.open_unix_connection(address(settings), limit=4096)
        except (ConnectionRefusedError, FileNotFoundError):
            pass
    try:
        if action == 'stop-all' and connection:
            reader, writer = connection
            if not same_user(writer):
                raise ControlError('Local execution socket belongs to another user')
            writer.write(b'wait-clean\n')
            await writer.drain()
            async with asyncio.timeout(35):
                reply = await reader.readline()
                if reply and not json.loads(reply).get('local_cleanup_confirmed'):
                    raise ControlError('Local cleanup was not confirmed')
    finally:
        if connection:
            connection[1].close()
            with suppress(OSError):
                await connection[1].wait_closed()
    if action != 'status':
        event(logging.getLogger(__name__), 'provider.control_applied', worker_id=settings.id, action=action, state=state.participation)
    if action == 'stop-all':
        from worker.agent.reconciliation import reclaim_local
        await reclaim_local(settings)
        event(logging.getLogger(__name__), 'provider.local_reclaim_confirmed', worker_id=settings.id, action=action)
        if expected_revision is None:
            print('Participation PAUSED; live local attempt cleaned or no live execution session. '
                  'Explicitly worker-labeled containers reclaimed; controller release is separate.')
    elif action == 'status':
        reachable = False
        try:
            async with httpx.AsyncClient(timeout=2, trust_env=False, follow_redirects=False) as client:
                reachable = (await client.get(str(settings.controller_url).rstrip('/') + '/health')).status_code == 200
        except httpx.HTTPError:
            pass
        print(json.dumps({'worker_id': str(settings.id), **state.model_dump(mode='json', exclude={'sandbox_fingerprint'}),
                          'permitted_profiles': sorted(state.permitted),
                          'configured_engine': settings.container_engine, 'controller_reachable': reachable,
                          'active_local_session': await live_status(settings)}, indent=2))
    elif action == 'profiles' and expected_revision is None:
        print('Locally permitted profiles:', ', '.join(sorted(state.permitted)) or 'none')
    elif expected_revision is None:
        print(f'Local {state.participation}: {state.cpu} CPU / {state.memory_mb} MiB. '
              'Live heartbeat will advertise changes.')
