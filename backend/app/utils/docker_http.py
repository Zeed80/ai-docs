"""Docker Engine HTTP transport helper supporting both TCP proxy and Unix socket."""

from __future__ import annotations

import os

import httpx


def docker_http_target(default_sock: str = "/var/run/docker.sock") -> tuple[str, str | None]:
    """Return ``(base_url, uds_path_or_none)`` from ``DOCKER_HOST`` or Unix socket fallback."""
    raw = os.environ.get("DOCKER_HOST", "").strip()
    if not raw:
        return ("http://docker", default_sock)
    if raw.startswith("tcp://"):
        host_port = raw[len("tcp://") :].rstrip("/")
        return (f"http://{host_port}", None)
    if raw.startswith(("http://", "https://")):
        return (raw.rstrip("/"), None)
    if raw.startswith("unix://"):
        return ("http://docker", raw[len("unix://") :])
    return (f"http://{raw.rstrip('/')}", None)


def docker_socket_available(default_sock: str = "/var/run/docker.sock") -> bool:
    """Return ``True`` when Docker API access is configured via TCP proxy or existing socket."""
    _, uds = docker_http_target(default_sock=default_sock)
    if uds is None:
        return True
    return os.path.exists(uds)


def docker_async_client(
    timeout: float | httpx.Timeout | None = 30.0,
    default_sock: str = "/var/run/docker.sock",
) -> httpx.AsyncClient:
    """Build an ``httpx.AsyncClient`` pointing at ``DOCKER_HOST`` or the Unix socket."""
    base_url, uds = docker_http_target(default_sock=default_sock)
    if uds is not None:
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=uds),
            base_url=base_url,
            timeout=timeout,
        )
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)


def docker_sync_client(
    timeout: float | httpx.Timeout | None = 30.0,
    default_sock: str = "/var/run/docker.sock",
) -> httpx.Client:
    """Build a synchronous ``httpx.Client`` pointing at ``DOCKER_HOST`` or the Unix socket."""
    base_url, uds = docker_http_target(default_sock=default_sock)
    if uds is not None:
        return httpx.Client(
            transport=httpx.HTTPTransport(uds=uds),
            base_url=base_url,
            timeout=timeout,
        )
    return httpx.Client(base_url=base_url, timeout=timeout)
