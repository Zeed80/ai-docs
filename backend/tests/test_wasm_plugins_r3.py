"""Package R3 tests: Air-gapped WASM industrial plugin sandbox & static Rust sidecars."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from app.domain.wasm_plugins import (
    WasmPluginError,
    compile_wat,
    module_sha256,
    run_wasm_plugin,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

# Pure-computation guest plugin: echoes validated JSON payload from linear memory.
ECHO_PLUGIN_WAT = """
(module
  (memory (export "memory") 1)
  (global $bump (mut i32) (i32.const 1024))
  (func (export "alloc") (param $len i32) (result i32)
    (local $ptr i32)
    (local.set $ptr (global.get $bump))
    (global.set $bump (i32.add (local.get $ptr) (local.get $len)))
    (local.get $ptr)
  )
  (func (export "run") (param $ptr i32) (param $len i32) (result i64)
    (i64.or
      (i64.shl (i64.extend_i32_u (local.get $ptr)) (i64.const 32))
      (i64.extend_i32_u (local.get $len))
    )
  )
)
"""

INFINITE_LOOP_WAT = """
(module
  (memory (export "memory") 1)
  (func (export "alloc") (param $len i32) (result i32) (i32.const 1024))
  (func (export "run") (param $ptr i32) (param $len i32) (result i64)
    (loop $forever (br $forever))
    (i64.const 0)
  )
)
"""

MEMORY_BOMB_WAT = """
(module
  (memory (export "memory") 1)
  (func (export "alloc") (param $len i32) (result i32) (i32.const 1024))
  (func (export "run") (param $ptr i32) (param $len i32) (result i64)
    (drop (memory.grow (i32.const 512)))
    (i32.store (i32.const 30000000) (i32.const 42))
    (i64.const 0)
  )
)
"""


def test_wasm_plugin_executes_fast_and_enforces_allowlist():
    wasm = compile_wat(ECHO_PLUGIN_WAT)
    digest = module_sha256(wasm)

    res = run_wasm_plugin(
        wasm,
        {"operation": "turning", "vc_m_min": 180, "diameter_mm": 50},
        allowed_sha256={digest},
    )
    assert res.output == {"operation": "turning", "vc_m_min": 180, "diameter_mm": 50}
    assert res.fuel_consumed > 0
    assert res.duration_ms < 50.0
    assert res.module_sha256 == digest

    with pytest.raises(WasmPluginError, match="wasm_module_not_allowlisted"):
        run_wasm_plugin(wasm, {}, allowed_sha256={"0" * 64})


def test_wasm_plugin_traps_on_fuel_and_memory_limits():
    loop_wasm = compile_wat(INFINITE_LOOP_WAT)
    with pytest.raises(WasmPluginError, match="fuel_exhausted"):
        run_wasm_plugin(loop_wasm, {}, fuel_limit=5_000)

    mem_wasm = compile_wat(MEMORY_BOMB_WAT)
    with pytest.raises(WasmPluginError, match="memory_limit_exceeded"):
        run_wasm_plugin(mem_wasm, {}, max_memory_bytes=256 * 1024)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_rust_docker_socket_proxy_binary_enforces_acl_live():
    bin_path = (
        REPO_ROOT
        / "infra"
        / "docker-socket-proxy"
        / "target"
        / "x86_64-unknown-linux-musl"
        / "release"
        / "docker-socket-proxy"
    )
    if not bin_path.exists():
        pytest.skip("Rust docker-socket-proxy binary not built")

    port = _free_port()
    env = {
        **os.environ,
        "LISTEN_HOST": "127.0.0.1",
        "LISTEN_PORT": str(port),
        "DOCKER_SOCK": "/tmp/nonexistent-docker-test.sock",
    }
    proc = subprocess.Popen(
        [str(bin_path)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/v1.45/secrets", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            pytest.fail("Rust docker-socket-proxy did not listen in time")

        assert r.status_code == 403
        assert "blocked_admin_endpoint" in r.text

        r2 = httpx.post(
            f"http://127.0.0.1:{port}/containers/create",
            json={"HostConfig": {"Privileged": True}},
            timeout=2,
        )
        assert r2.status_code == 403
        assert "privileged_forbidden" in r2.text
    finally:
        proc.kill()
        proc.wait()


def test_rust_agent_script_supervisor_binary_health_and_wasm_execute():
    bin_path = (
        REPO_ROOT
        / "infra"
        / "agent-script-supervisor"
        / "target"
        / "x86_64-unknown-linux-musl"
        / "release"
        / "agent-script-supervisor"
    )
    if not bin_path.exists():
        pytest.skip("Rust agent-script-supervisor binary not built")

    port = _free_port()
    key = "r3-rust-supervisor-test-key"
    env = {
        **os.environ,
        "LISTEN_PORT": str(port),
        "SCRIPT_SUPERVISOR_KEY": key,
        "SCRIPT_RUNTIMES": "{}",
        "DOCKER_SOCK": "/tmp/nonexistent-docker-test.sock",
    }
    proc = subprocess.Popen(
        [str(bin_path)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            try:
                h = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            pytest.fail("Rust agent-script-supervisor did not listen in time")

        assert h.status_code == 200
        assert h.json()["wasm_engine"] == "wasmi"

        # --healthcheck CLI flag exits 0 against live /health
        hc = subprocess.run([str(bin_path), "--healthcheck"], env=env, timeout=5)
        assert hc.returncode == 0

        # Execute HMAC-signed WASM plugin via POST /wasm/execute
        wasm = compile_wat(ECHO_PLUGIN_WAT)
        body = json.dumps(
            {
                "wasm_b64": base64.b64encode(wasm).decode(),
                "input": {"spindle_rpm": 2400},
                "fuel_limit": 500_000,
                "max_memory_bytes": 1024 * 1024,
                "expires_at": int(time.time()) + 60,
            }
        ).encode()
        sig = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()

        resp = httpx.post(
            f"http://127.0.0.1:{port}/wasm/execute",
            content=body,
            headers={"Content-Type": "application/json", "X-AIW-Signature": sig},
            timeout=5,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "succeeded"
        assert data["output"] == {"spindle_rpm": 2400}
        assert data["fuel_consumed"] > 0

        # Bad signature must be rejected with 401
        bad = httpx.post(
            f"http://127.0.0.1:{port}/wasm/execute",
            content=body,
            headers={"Content-Type": "application/json", "X-AIW-Signature": "00" * 32},
            timeout=5,
        )
        assert bad.status_code == 401
    finally:
        proc.kill()
        proc.wait()
