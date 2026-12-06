"""Least-privilege asyncio HTTP/TCP-to-Unix-socket proxy for Docker Engine API.

Enforces an explicit ACL on Docker Engine API requests before forwarding them
to `/var/run/docker.sock`, blocking Swarm/secrets/configs/plugins/auth admin
endpoints, destructive volume/network deletion, privileged containers, host
namespaces, dangerous Linux capabilities, and host filesystem bind mounts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import posixpath
import re
import urllib.parse

logger = logging.getLogger("docker-socket-proxy")

LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "2375"))
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")

_MAX_HEADER_BYTES = 64 * 1024
_MAX_CREATE_BODY_BYTES = 2 * 1024 * 1024
_VERSION_PREFIX_RE = re.compile(r"^/v\d+\.\d+(?=/|$)")

_BLOCKED_ADMIN_PREFIXES = (
    "/swarm",
    "/nodes",
    "/secrets",
    "/configs",
    "/plugins",
    "/distribution",
    "/auth",
)

_READ_PREFIXES = (
    "/_ping",
    "/version",
    "/info",
    "/containers",
    "/images",
    "/volumes",
    "/networks",
    "/events",
    "/exec",
)

_FORBIDDEN_CAPS = frozenset(
    {"SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH", "ALL"}
)

_ALLOWED_HOST_BINDS = frozenset({"/root/.cache/huggingface", "/mnt/scratch-nvme"})


def _normalize_docker_path(raw_path: str) -> str:
    """Extract path from request-target and strip optional /vX.Y version prefix."""
    path = urllib.parse.urlsplit(raw_path).path or "/"
    stripped = _VERSION_PREFIX_RE.sub("", path)
    return stripped or "/"


def _is_host_bind_allowed(src: str) -> bool:
    """Allow named Docker volumes and explicitly whitelisted model cache/storage dirs."""
    if "docker.sock" in src:
        return False
    if not src.startswith("/"):
        return True
    norm_src = posixpath.normpath("/" + src.lstrip("/"))
    return norm_src in _ALLOWED_HOST_BINDS


def check_docker_acl(method: str, raw_path: str, body: bytes = b"") -> tuple[bool, str]:
    """Evaluate least-privilege Docker Engine API ACL.

    Returns `(True, "ok")` when permitted or `(False, reason)` when denied.
    """
    method_u = method.strip().upper()
    norm_path = _normalize_docker_path(raw_path)

    if norm_path.startswith(_BLOCKED_ADMIN_PREFIXES):
        return (False, "blocked_admin_endpoint")

    if method_u == "DELETE" and norm_path.startswith(("/volumes", "/networks")):
        return (False, "blocked_volume_or_network_delete")

    if method_u in ("GET", "HEAD"):
        if any(norm_path == prefix or norm_path.startswith(prefix + "/") for prefix in _READ_PREFIXES):
            return (True, "ok")
        return (False, "endpoint_not_allowed")

    if method_u == "POST" and norm_path == "/containers/create":
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return (False, "invalid_json")
        if not isinstance(payload, dict):
            return (False, "invalid_json")

        hc = payload.get("HostConfig") or {}
        if not isinstance(hc, dict):
            return (False, "invalid_json")

        if hc.get("Privileged") is True:
            return (False, "privileged_forbidden")

        if (
            hc.get("PidMode") == "host"
            or hc.get("NetworkMode") == "host"
            or hc.get("IpcMode") == "host"
            or hc.get("UsernsMode") == "host"
        ):
            return (False, "host_namespace_forbidden")

        caps = {str(c).upper().removeprefix("CAP_") for c in (hc.get("CapAdd") or [])}
        if caps & _FORBIDDEN_CAPS:
            return (False, "dangerous_capability_forbidden")

        for bind in hc.get("Binds") or []:
            src = str(bind).split(":", 1)[0]
            if not _is_host_bind_allowed(src):
                return (False, f"host_bind_forbidden:{src}")

        for mount in hc.get("Mounts") or []:
            if isinstance(mount, dict) and str(mount.get("Type") or "").lower() == "bind":
                src = str(mount.get("Source") or "")
                if not src or not _is_host_bind_allowed(src):
                    return (False, f"host_bind_forbidden:{src}")

        return (True, "ok")

    if method_u == "POST" and (
        norm_path == "/session" or norm_path == "/grpc" or norm_path.startswith("/grpc/")
    ):
        return (True, "allow_buildkit_session")

    if method_u in ("POST", "DELETE") and (
        norm_path == "/build"
        or norm_path.startswith(("/containers/", "/exec/", "/images/", "/build/"))
    ):
        return (True, "ok")

    return (False, "endpoint_not_allowed")


def _send_error_response(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    reason = {400: "Bad Request", 403: "Forbidden", 413: "Payload Too Large"}.get(status, "Error")
    body = json.dumps({"message": message}).encode("utf-8")
    resp = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + body
    writer.write(resp)


async def _read_headers(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            return bytes(buf[:idx]), bytes(buf[idx + 4 :])
        if len(buf) >= _MAX_HEADER_BYTES:
            raise ValueError("header_too_large")
        chunk = await reader.read(65536)
        if not chunk:
            raise EOFError("eof_before_headers")
        buf.extend(chunk)


async def _read_exact_body(
    reader: asyncio.StreamReader, initial: bytes, content_length: int
) -> tuple[bytes, bytes]:
    if content_length > _MAX_CREATE_BODY_BYTES:
        raise OverflowError("body_too_large")
    raw = bytearray(initial)
    while len(raw) < content_length:
        chunk = await reader.read(min(65536, content_length - len(raw)))
        if not chunk:
            raise EOFError("eof_in_body")
        raw.extend(chunk)
    return bytes(raw[:content_length]), bytes(raw)


async def _read_chunked_body(
    reader: asyncio.StreamReader, initial: bytes
) -> tuple[bytes, bytes]:
    raw = bytearray(initial)
    decoded = bytearray()
    pos = 0

    async def _ensure_bytes(needed: int) -> None:
        while len(raw) < needed:
            chunk = await reader.read(65536)
            if not chunk:
                raise EOFError("eof_in_chunked_body")
            raw.extend(chunk)
            if len(raw) > _MAX_CREATE_BODY_BYTES * 2:
                raise OverflowError("body_too_large")

    async def _read_line_end(start: int) -> int:
        while True:
            idx = raw.find(b"\r\n", start)
            if idx != -1:
                return idx
            chunk = await reader.read(65536)
            if not chunk:
                raise EOFError("eof_in_chunk_header")
            raw.extend(chunk)
            if len(raw) > _MAX_CREATE_BODY_BYTES * 2:
                raise OverflowError("body_too_large")

    while True:
        line_end = await _read_line_end(pos)
        size_token = bytes(raw[pos:line_end]).split(b";", 1)[0].strip()
        size = int(size_token, 16)
        pos = line_end + 2
        if size == 0:
            # Consume optional trailer headers up to empty line.
            while True:
                trailer_end = await _read_line_end(pos)
                if trailer_end == pos:
                    pos += 2
                    return bytes(decoded), bytes(raw)
                pos = trailer_end + 2
        if len(decoded) + size > _MAX_CREATE_BODY_BYTES:
            raise OverflowError("body_too_large")
        await _ensure_bytes(pos + size + 2)
        decoded.extend(raw[pos : pos + size])
        pos += size + 2


def _rewrite_connection_close(header_bytes: bytes) -> bytes:
    """Force Connection: close on non-upgrade requests so every request hits ACL."""
    lines = header_bytes.split(b"\r\n")
    request_line = lines[0]
    new_lines = [request_line]
    is_upgrade = False
    for line in lines[1:]:
        lower = line.lower()
        if lower.startswith(b"connection:"):
            val = line.split(b":", 1)[1].lower()
            if b"upgrade" in val:
                is_upgrade = True
                new_lines.append(line)
        else:
            new_lines.append(line)
    if not is_upgrade:
        new_lines.append(b"Connection: close")
    return b"\r\n".join(new_lines)


async def _pipe(
    src: asyncio.StreamReader,
    dst: asyncio.StreamWriter,
    *,
    close_on_eof: bool = False,
) -> None:
    try:
        while True:
            data = await src.read(65536)
            if not data:
                if dst.can_write_eof():
                    dst.write_eof()
                if close_on_eof:
                    dst.close()
                break
            dst.write(data)
            await dst.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass


async def _handle_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    up_writer: asyncio.StreamWriter | None = None
    try:
        try:
            header_bytes, rest = await _read_headers(reader)
        except (EOFError, ValueError):
            writer.close()
            return

        lines = header_bytes.split(b"\r\n")
        parts = lines[0].decode("latin-1").split(" ")
        if len(parts) < 2:
            _send_error_response(writer, 400, "Malformed HTTP request line")
            await writer.drain()
            writer.close()
            return

        method, raw_path = parts[0], parts[1]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()

        norm_path = _normalize_docker_path(raw_path)
        body = b""
        raw_body = rest

        if method.strip().upper() == "POST" and norm_path == "/containers/create":
            te = headers.get("transfer-encoding", "").lower()
            try:
                if "chunked" in te:
                    body, raw_body = await _read_chunked_body(reader, rest)
                else:
                    cl = int(headers.get("content-length", "0") or "0")
                    if cl > 0:
                        body, raw_body = await _read_exact_body(reader, rest, cl)
            except OverflowError:
                _send_error_response(writer, 413, "Container create payload exceeds 2 MiB limit")
                await writer.drain()
                writer.close()
                return
            except (EOFError, ValueError):
                _send_error_response(writer, 400, "Malformed container create request body")
                await writer.drain()
                writer.close()
                return

        allowed, reason = check_docker_acl(method, raw_path, body)
        if not allowed:
            _send_error_response(writer, 403, f"Forbidden by docker-socket-proxy: {reason}")
            await writer.drain()
            writer.close()
            return

        up_reader, up_writer = await asyncio.open_unix_connection(DOCKER_SOCK)
        forwarded_headers = _rewrite_connection_close(header_bytes)
        up_writer.write(forwarded_headers + b"\r\n\r\n" + raw_body)
        await up_writer.drain()

        await asyncio.gather(
            _pipe(reader, up_writer, close_on_eof=False),
            _pipe(up_reader, writer, close_on_eof=True),
            return_exceptions=True,
        )
    except OSError as exc:
        logger.warning("proxy_client_error: %s", exc)
    finally:
        for w in (up_writer, writer):
            if w is not None and not w.is_closing():
                w.close()


async def main() -> None:
    server = await asyncio.start_server(_handle_client, LISTEN_HOST, LISTEN_PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
