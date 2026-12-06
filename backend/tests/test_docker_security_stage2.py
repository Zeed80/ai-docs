"""Contract and security tests for Package 2D (SEC-03):
least-privilege docker-socket-proxy ACL, DOCKER_HOST transport helper,
and 3-zone Compose network segmentation.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import yaml

from app.utils.docker_http import (
    docker_async_client,
    docker_http_target,
    docker_socket_available,
    docker_sync_client,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_proxy_module():
    proxy_path = _REPO_ROOT / "infra" / "docker-socket-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("docker_socket_proxy_mod", proxy_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_proxy = _load_proxy_module()
check_docker_acl = _proxy.check_docker_acl


# ── docker-socket-proxy ACL ──────────────────────────────────────────────────


def test_acl_allows_expected_read_and_lifecycle_calls():
    assert check_docker_acl("GET", "/_ping", b"")[0] is True
    assert check_docker_acl("HEAD", "/_ping", b"")[0] is True
    assert check_docker_acl("GET", "/v1.45/containers/json", b"")[0] is True
    assert check_docker_acl("POST", "/v1.45/containers/infra-strata-1/start", b"")[0] is True
    assert check_docker_acl("POST", "/v1.45/exec/exec123/start", b"")[0] is True
    assert check_docker_acl("POST", "/v1.45/images/create?fromImage=foo", b"")[0] is True
    assert check_docker_acl("POST", "/build", b"")[0] is True

    create_named = json.dumps(
        {
            "Image": "alpine:3.20",
            "HostConfig": {"Binds": ["backups_data:/backup:ro"]},
        }
    ).encode("utf-8")
    assert check_docker_acl("POST", "/v1.45/containers/create", create_named) == (True, "ok")

    create_hf = json.dumps(
        {
            "Image": "trainer:latest",
            "HostConfig": {"Binds": ["/root/.cache/huggingface:/root/.cache/huggingface:rw"]},
        }
    ).encode("utf-8")
    assert check_docker_acl("POST", "/containers/create", create_hf) == (True, "ok")

    create_extra = json.dumps(
        {
            "Image": "ai-workspace/strata:current",
            "HostConfig": {
                "Binds": ["infra_strata_data:/data", "/mnt/scratch-nvme:/mnt/scratch-nvme"]
            },
        }
    ).encode("utf-8")
    assert check_docker_acl("POST", "/containers/create", create_extra) == (True, "ok")

    create_other = json.dumps(
        {
            "Image": "alpine",
            "HostConfig": {"Binds": ["/mnt/other:/mnt/other"]},
        }
    ).encode("utf-8")
    ok_other, reason_other = check_docker_acl("POST", "/containers/create", create_other)
    assert ok_other is False and reason_other == "host_bind_forbidden:/mnt/other"


def test_acl_rejects_privileged_host_ns_caps_binds_and_admin_endpoints():
    priv_body = json.dumps({"Image": "alpine", "HostConfig": {"Privileged": True}}).encode()
    ok, reason = check_docker_acl("POST", "/containers/create", priv_body)
    assert ok is False and reason == "privileged_forbidden"

    for ns_key in ("PidMode", "NetworkMode", "IpcMode", "UsernsMode"):
        ns_body = json.dumps({"Image": "alpine", "HostConfig": {ns_key: "host"}}).encode()
        ok, reason = check_docker_acl("POST", "/containers/create", ns_body)
        assert ok is False and reason == "host_namespace_forbidden"

    bind_root = json.dumps({"Image": "alpine", "HostConfig": {"Binds": ["/:/host"]}}).encode()
    ok, reason = check_docker_acl("POST", "/containers/create", bind_root)
    assert ok is False and reason.startswith("host_bind_forbidden:")

    bind_sock = json.dumps(
        {"Image": "alpine", "HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]}}
    ).encode()
    ok, reason = check_docker_acl("POST", "/containers/create", bind_sock)
    assert ok is False and reason.startswith("host_bind_forbidden:")

    mount_etc = json.dumps(
        {
            "Image": "alpine",
            "HostConfig": {"Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/host_etc"}]},
        }
    ).encode()
    ok, reason = check_docker_acl("POST", "/containers/create", mount_etc)
    assert ok is False and reason.startswith("host_bind_forbidden:")

    cap_body = json.dumps({"Image": "alpine", "HostConfig": {"CapAdd": ["SYS_ADMIN"]}}).encode()
    ok, reason = check_docker_acl("POST", "/containers/create", cap_body)
    assert ok is False and reason == "dangerous_capability_forbidden"

    ok, reason = check_docker_acl("POST", "/containers/create", b"{bad json")
    assert ok is False and reason == "invalid_json"

    ok, reason = check_docker_acl("POST", "/swarm/init", b"{}")
    assert ok is False and reason == "blocked_admin_endpoint"

    ok, reason = check_docker_acl("GET", "/v1.45/secrets", b"")
    assert ok is False and reason == "blocked_admin_endpoint"

    ok, reason = check_docker_acl("DELETE", "/volumes/postgres_data", b"")
    assert ok is False and reason == "blocked_volume_or_network_delete"

    ok, reason = check_docker_acl("DELETE", "/networks/app", b"")
    assert ok is False and reason == "blocked_volume_or_network_delete"

    # Docker BuildKit session/grpc upgrade endpoints are required for Maya & Strata builds.
    ok, reason = check_docker_acl("POST", "/v1.52/session", b"")
    assert ok is True and reason == "allow_buildkit_session"

    ok, reason = check_docker_acl("POST", "/v1.52/grpc", b"")
    assert ok is True and reason == "allow_buildkit_session"

    ok, reason = check_docker_acl("GET", "/v1.52/session", b"")
    assert ok is False and reason == "endpoint_not_allowed"


# ── Compose security invariants ──────────────────────────────────────────────


def _load_compose(filename: str) -> dict:
    return yaml.safe_load((_REPO_ROOT / "infra" / filename).read_text(encoding="utf-8"))


def test_compose_removes_direct_docker_sock_mounts():
    base = _load_compose("docker-compose.yml")
    prod = _load_compose("docker-compose.prod.yml")

    protected_services = (
        "traefik",
        "authentik-worker",
        "backend",
        "celery-worker",
        "celery-worker-gpu",
        "celery-worker-lora",
    )
    for compose in (base, prod):
        services = compose.get("services") or {}
        for svc_name in protected_services:
            volumes = (services.get(svc_name) or {}).get("volumes") or []
            for vol in volumes:
                assert "/var/run/docker.sock" not in str(vol), (
                    f"{svc_name} must not mount docker.sock directly"
                )

    proxy_svc = base["services"]["docker-socket-proxy"]
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in proxy_svc["volumes"]
    assert proxy_svc["networks"] == ["docker_control"]
    assert "docker-socket-proxy" in base["services"]["backend"]["depends_on"]


def test_compose_3_zone_network_segmentation():
    base = _load_compose("docker-compose.yml")
    networks = base["networks"]
    services = base["services"]

    assert networks["data_internal"].get("internal") is True
    assert networks["docker_control"].get("internal") is True
    assert networks["cad_sandbox"].get("internal") is True

    for svc_name in ("postgres", "redis", "minio", "qdrant", "authentik-db", "authentik-worker"):
        assert services[svc_name]["networks"] == ["data_internal"]

    for svc_name in ("web-browser", "searxng"):
        assert services[svc_name]["networks"] == ["untrusted_egress"]

    assert services["traefik"]["networks"] == ["frontend_edge"]
    assert services["frontend"]["networks"] == ["frontend_edge"]
    assert services["ntfy"]["networks"] == ["frontend_edge"]


# ── docker_http transport helper ─────────────────────────────────────────────


def test_docker_http_target_and_clients(monkeypatch, tmp_path):
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker-socket-proxy:2375")
    assert docker_http_target() == ("http://docker-socket-proxy:2375", None)
    assert docker_socket_available() is True

    async_client = docker_async_client()
    assert str(async_client.base_url) == "http://docker-socket-proxy:2375"
    sync_client = docker_sync_client()
    assert str(sync_client.base_url) == "http://docker-socket-proxy:2375"
    sync_client.close()

    monkeypatch.setenv("DOCKER_HOST", "http://127.0.0.1:2375/")
    assert docker_http_target() == ("http://127.0.0.1:2375", None)

    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/custom.sock")
    assert docker_http_target() == ("http://docker", "/tmp/custom.sock")

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    fake_sock = str(tmp_path / "missing.sock")
    assert docker_http_target(default_sock=fake_sock) == ("http://docker", fake_sock)
    assert docker_socket_available(default_sock=fake_sock) is False
