import asyncio
import logging

import httpx

from common.logging import event
from common.schemas.profiles import ExecutionProfiles, Profile, STANDARD
from common.schemas.workers import ContainerEngines, ExecutorCapabilities, RuntimeCapabilities
from worker import metrics
from worker.executors.base import ExecutionBackend
from worker.executors.compatible import ExecutionError
from worker.executors.sandbox import diagnostic, fingerprint


async def engine_info(socket_path: str) -> dict | None:
    """Check reachability separately so cleanup can still find older workloads."""
    transport = httpx.AsyncHTTPTransport(uds=socket_path)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://engine", timeout=2, trust_env=False,
        ) as client:
            ping = await client.get("/_ping")
            ping.raise_for_status()
            info = await client.get("/info")
            info.raise_for_status()
            data = info.json()
            if ping.text.strip() == "OK" and isinstance(data, dict) and data.get("OSType") == "linux":
                return data
    except (httpx.HTTPError, OSError, ValueError):
        return None
    return None


async def engine_usable(socket_path: str, *, engine: str) -> bool:
    """Verify the configured socket itself before advertising or starting work."""
    return usable(await engine_info(socket_path), engine)


def usable(info, engine):
    if info is None:
        return False
    if engine == "podman":
        return info.get("Rootless") is True
    # Podman can also expose its compatible API at /var/run/docker.sock.
    # Do not run it via the Docker adapter, which skips Podman's native checks.
    return engine == "docker" and "BuildahVersion" not in info


class ContainerExecutor:
    def __init__(self, podman_socket: str, docker_socket: str, engine: str = "auto", *, store=None):
        self.podman_socket = podman_socket
        self.docker_socket = docker_socket
        self.engine = engine
        self.store = store
        self.last_failure = None

    def unavailable(self, message):
        if self.last_failure != message:
            metrics.capability_failures.labels('sandboxed').inc()
            event(logging.getLogger(__name__), 'runtime.unavailable', execution_profile='sandboxed',
                  oci_runtime='runsc', outcome=message)
            self.last_failure = message

    def sandbox_key(self, info):
        if self.engine == 'docker':
            return None, 'Docker with runsc has not been validated.'
        if not usable(info, 'podman'):
            return None, 'Sandboxing requires a rootless Podman socket.'
        try:
            return fingerprint(info, self.podman_socket)
        except (OSError, ValueError, TypeError, AttributeError):
            return None, 'Could not verify Podman runtime configuration.'

    def checked_key(self, info, state):
        key, reason = self.sandbox_key(info)
        if reason:
            return None, reason
        if state and state.sandbox_failure and state.sandbox_fingerprint is None:
            return None, state.sandbox_failure
        if state is None or key != state.sandbox_fingerprint:
            return None, 'Run refresh-profiles locally to verify gVisor.'
        if state.sandbox_failure:
            return None, state.sandbox_failure
        return key, None

    async def refresh(self):
        """Run only by explicit local request. Never change authorizations."""
        state = self.store.read()
        key, reason = self.sandbox_key(await engine_info(self.podman_socket))
        self.store.record_sandbox(None, 'Diagnostic incomplete.')

        def check_stop():
            if self.store.read().stop_sequence != state.stop_sequence:
                raise ExecutionError('PROVIDER_PREEMPTED')

        if key:
            try:
                await diagnostic(self.podman_socket, self.store.settings.id, check_stop)
                check_stop()
                if self.sandbox_key(await engine_info(self.podman_socket))[0] != key:
                    reason = 'Podman configuration changed during the diagnostic.'
            except ExecutionError as exc:
                reason = ('Build the local meshcompute-success:dev diagnostic image first.'
                          if exc.reason == 'IMAGE_PULL_FAILED' else f'gVisor diagnostic failed ({exc.reason}).')
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, TimeoutError):
                reason = 'Could not verify gVisor execution or host cgroup limits.'
            if reason:
                metrics.sandbox_failures.inc()
        self.store.record_sandbox(key, reason)
        return await self.capabilities()

    async def capabilities(self) -> RuntimeCapabilities:
        p, d = await asyncio.gather(engine_info(self.podman_socket), engine_info(self.docker_socket))
        podman, docker = usable(p, 'podman'), usable(d, 'docker')
        engine = ('podman' if self.engine != 'docker' and podman else
                  'docker' if self.engine != 'podman' and docker else None)
        detected = engine or ('podman' if self.engine != 'docker' and p else
                              'docker' if self.engine != 'podman' and d else None)
        rootless = None
        if detected == 'podman' and isinstance(p.get('Rootless'), bool):
            rootless = p['Rootless']
        if detected == 'docker' and isinstance(d.get('SecurityOptions'), list):
            rootless = 'name=rootless' in d['SecurityOptions']
        state = self.store.read() if self.store else None
        permitted = state.permitted if state else STANDARD
        selected = p if engine == 'podman' else d
        runtime = (selected or {}).get('DefaultRuntime')
        standard = engine and runtime in (None, '', 'crun', 'runc', 'io.containerd.runc.v2')
        supported = set(STANDARD) if standard else set()
        diagnostics = {}
        if not engine:
            diagnostics['standard'] = 'No usable Linux engine. Podman must report rootless mode.'
        elif not standard:
            diagnostics['standard'] = 'Use crun or runc as the standard engine default.'
        key, reason = self.checked_key(p, state)
        if key:
            supported.add('sandboxed')
            self.last_failure = None
        else:
            diagnostics['sandboxed'] = reason
            self.unavailable(reason)
        return RuntimeCapabilities(
            executors=ExecutorCapabilities(container=podman or docker),
            container_engines=ContainerEngines(podman=podman, docker=docker), healthy=bool(engine),
            execution_profiles=ExecutionProfiles(engine=detected, rootless=rootless,
                                                 supported=supported, permitted=permitted,
                                                 effective=supported & permitted, diagnostics=diagnostics),
        )

    async def select(self, profile: Profile = 'standard') -> ExecutionBackend:
        from worker.executors.podman import PodmanExecutor
        from worker.executors.docker import DockerExecutor

        if profile == 'sandboxed':
            async def recheck():
                info = await engine_info(self.podman_socket)
                state = self.store.read() if self.store else None
                if not self.checked_key(info, state)[0]:
                    raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')

            await recheck()
            return PodmanExecutor(self.podman_socket, profile=profile, recheck=recheck)
        if profile != 'standard':
            raise ExecutionError('SECURITY_POLICY_UNSUPPORTED')
        if self.engine in ('auto', 'podman') and await engine_usable(self.podman_socket, engine="podman"):
            return PodmanExecutor(self.podman_socket)
        if self.engine in ('auto', 'docker') and await engine_usable(self.docker_socket, engine="docker"):
            return DockerExecutor(self.docker_socket)
        raise ExecutionError('ENGINE_UNAVAILABLE')
