import asyncio

import httpx

from worker.executors.base import ExecutionBackend
from common.schemas.workers import ContainerEngines, ExecutorCapabilities, RuntimeCapabilities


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
    info = await engine_info(socket_path)
    if info is None:
        return False
    if engine == "podman":
        return info.get("Rootless") is True
    # Podman can also expose its compatible API at /var/run/docker.sock.
    # Do not run it via the Docker adapter, which skips Podman's native checks.
    return engine == "docker" and "BuildahVersion" not in info


class ContainerExecutor:
    def __init__(self, podman_socket: str, docker_socket: str, engine: str = "auto"):
        self.podman_socket = podman_socket
        self.docker_socket = docker_socket
        self.engine = engine

    async def capabilities(self) -> RuntimeCapabilities:
        podman, docker = await asyncio.gather(
            engine_usable(self.podman_socket, engine="podman"),
            engine_usable(self.docker_socket, engine="docker"),
        )
        return RuntimeCapabilities(
            executors=ExecutorCapabilities(container=podman or docker),
            container_engines=ContainerEngines(podman=podman, docker=docker),
            healthy=(podman or docker) if self.engine == "auto" else {"podman": podman, "docker": docker}[self.engine],
        )

    async def select(self) -> ExecutionBackend:
        """Re-probe at execution time; explicit choices never fall back."""
        from worker.executors.compatible import ExecutionError
        from worker.executors.podman import PodmanExecutor
        from worker.executors.docker import DockerExecutor

        if self.engine in ('auto', 'podman') and await engine_usable(self.podman_socket, engine="podman"):
            return PodmanExecutor(self.podman_socket)
        if self.engine in ('auto', 'docker') and await engine_usable(self.docker_socket, engine="docker"):
            return DockerExecutor(self.docker_socket)
        raise ExecutionError('ENGINE_UNAVAILABLE')
