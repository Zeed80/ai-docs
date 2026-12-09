//! Agent script supervisor (E27/E29) + Air-gapped WASM plugin host (Package R3a/R3b).
//!
//! Drop-in static Rust replacement for `app.py` inside `FROM scratch`:
//! - `GET  /health`            -> Docker cgroup v2, OCI runtime, pinned image digest & wasmi status
//! - `POST /runs`              -> HMAC-signed ephemeral container run (network=none, RO rootfs, limits)
//! - `GET  /runs/{run_id}`     -> HMAC-signed owner-scoped run status lookup
//! - `POST /runs/{run_id}/cancel` -> HMAC-signed cancel + tombstone
//! - `POST /wasm/execute`      -> HMAC-signed deterministic `wasmi` plugin execution (zero WASI)
//! - `--healthcheck` CLI flag  -> TCP probe of `127.0.0.1:8078/health` for `FROM scratch` healthcheck.

use std::collections::HashMap;
use std::env;
use std::io::{Cursor, Read, Write};
use std::net::TcpStream as StdTcpStream;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum::body::Bytes;
use axum::extract::{Path, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::routing::{get, post};
use axum::{Json, Router};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use hmac::{Hmac, Mac};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, UnixStream};
use wasmi::{Config as WasmConfig, Engine as WasmEngine, Linker, Module, Store, StoreLimits, StoreLimitsBuilder};

type HmacSha256 = Hmac<Sha256>;

const FRAME: &str = "===AIW-SCRIPT-RESULT===";
const LABEL: &str = "aiw.script-run";
const DEFAULT_TIMEOUT: u64 = 60;
const MAX_TIMEOUT: u64 = 600;
const MAX_FILES_BYTES: usize = 256 * 1024 * 1024;
const DEFAULT_WASM_FUEL: u64 = 50_000_000;
const MAX_WASM_FUEL: u64 = 500_000_000;
const DEFAULT_WASM_MEM: usize = 16 * 1024 * 1024;
const MAX_WASM_MEM: usize = 64 * 1024 * 1024;

#[derive(Clone)]
struct Settings {
    key: String,
    runtimes: HashMap<String, String>,
    oci_runtime: String,
    docker_sock: String,
}

fn load_settings() -> Settings {
    let key = env::var("SCRIPT_SUPERVISOR_KEY").unwrap_or_default();
    let runtimes: HashMap<String, String> = env::var("SCRIPT_RUNTIMES")
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default();
    let oci_runtime = env::var("SCRIPT_OCI_RUNTIME").unwrap_or_else(|_| "runc".to_string());
    let docker_sock =
        env::var("DOCKER_SOCK").unwrap_or_else(|_| "/var/run/docker.sock".to_string());
    Settings {
        key,
        runtimes,
        oci_runtime,
        docker_sock,
    }
}

fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn verify_hmac(key: &str, body: &[u8], signature: Option<&str>) -> Result<(), (StatusCode, Json<Value>)> {
    if key.is_empty() {
        return Err((
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"detail": "Supervisor key is not configured"})),
        ));
    }
    let Some(sig_hex) = signature else {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "Invalid run signature"})),
        ));
    };
    let Ok(sig_bytes) = hex::decode(sig_hex.trim()) else {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "Invalid run signature"})),
        ));
    };
    let mut mac = HmacSha256::new_from_slice(key.as_bytes()).expect("hmac key");
    mac.update(body);
    if mac.verify_slice(&sig_bytes).is_err() {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "Invalid run signature"})),
        ));
    }
    Ok(())
}

// ── Minimal Unix-socket Docker Engine HTTP/1.1 client ────────────────────────

struct DockerHttpResponse {
    status: u16,
    body: Vec<u8>,
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

fn decode_chunked(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut pos = 0;
    while pos < data.len() {
        let Some(rel) = find_subslice(&data[pos..], b"\r\n") else {
            break;
        };
        let size_line = String::from_utf8_lossy(&data[pos..pos + rel]);
        let hex_part = size_line.split(';').next().unwrap_or("").trim();
        let Ok(size) = usize::from_str_radix(hex_part, 16) else {
            break;
        };
        pos += rel + 2;
        if size == 0 {
            break;
        }
        let end = (pos + size).min(data.len());
        out.extend_from_slice(&data[pos..end]);
        pos = end + 2;
    }
    out
}

async fn docker_request(
    sock: &str,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    timeout: Duration,
) -> Result<DockerHttpResponse, String> {
    tokio::time::timeout(timeout, async {
        let mut stream = UnixStream::connect(sock)
            .await
            .map_err(|e| format!("docker_connect: {e}"))?;
        let payload = body.unwrap_or(&[]);
        let mut req = format!(
            "{method} {path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n"
        );
        if !payload.is_empty() {
            req.push_str(&format!(
                "Content-Type: application/json\r\nContent-Length: {}\r\n",
                payload.len()
            ));
        }
        req.push_str("\r\n");
        stream
            .write_all(req.as_bytes())
            .await
            .map_err(|e| format!("docker_write: {e}"))?;
        if !payload.is_empty() {
            stream
                .write_all(payload)
                .await
                .map_err(|e| format!("docker_write_body: {e}"))?;
        }
        let mut raw = Vec::new();
        stream
            .read_to_end(&mut raw)
            .await
            .map_err(|e| format!("docker_read: {e}"))?;
        let Some(sep) = find_subslice(&raw, b"\r\n\r\n") else {
            return Err("docker_malformed_response".to_string());
        };
        let header_text = String::from_utf8_lossy(&raw[..sep]);
        let status = header_text
            .lines()
            .next()
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(500);
        let is_chunked = header_text
            .to_ascii_lowercase()
            .contains("transfer-encoding: chunked");
        let raw_body = &raw[sep + 4..];
        let body_bytes = if is_chunked {
            decode_chunked(raw_body)
        } else {
            raw_body.to_vec()
        };
        Ok(DockerHttpResponse {
            status,
            body: body_bytes,
        })
    })
    .await
    .map_err(|_| "docker_timeout".to_string())?
}

async fn docker_attach_stdin(sock: &str, container_id: &str) -> Result<UnixStream, String> {
    let mut stream = UnixStream::connect(sock)
        .await
        .map_err(|e| format!("attach_connect: {e}"))?;
    let req = format!(
        "POST /containers/{container_id}/attach?stdin=1&stream=1 HTTP/1.1\r\n\
         Host: docker\r\n\
         Connection: Upgrade\r\n\
         Upgrade: tcp\r\n\r\n"
    );
    stream
        .write_all(req.as_bytes())
        .await
        .map_err(|e| format!("attach_write: {e}"))?;

    let mut buf = Vec::with_capacity(512);
    let mut byte = [0u8; 1];
    while !buf.ends_with(b"\r\n\r\n") {
        let n = stream
            .read(&mut byte)
            .await
            .map_err(|e| format!("attach_read: {e}"))?;
        if n == 0 {
            return Err("attach_eof".to_string());
        }
        buf.push(byte[0]);
        if buf.len() > 8192 {
            return Err("attach_header_too_large".to_string());
        }
    }
    Ok(stream)
}

/// Strip Docker's 8-byte multiplexed log stream headers `[stream_type, 0, 0, 0, size_be_u32]`.
fn demux_docker_stdout(raw: &[u8]) -> String {
    let mut out = Vec::with_capacity(raw.len());
    let mut pos = 0;
    while pos + 8 <= raw.len() {
        let stream_type = raw[pos];
        if (stream_type == 1 || stream_type == 2)
            && raw[pos + 1] == 0
            && raw[pos + 2] == 0
            && raw[pos + 3] == 0
        {
            let len = u32::from_be_bytes([raw[pos + 4], raw[pos + 5], raw[pos + 6], raw[pos + 7]])
                as usize;
            pos += 8;
            let end = (pos + len).min(raw.len());
            if stream_type == 1 {
                out.extend_from_slice(&raw[pos..end]);
            }
            pos = end;
        } else {
            // Raw non-multiplexed stream fallback.
            return String::from_utf8_lossy(raw).into_owned();
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn url_encode_simple(s: &str) -> String {
    let mut out = String::with_capacity(s.len() * 2);
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char);
            }
            _ => out.push_str(&format!("%{:02X}", b)),
        }
    }
    out
}

// ── Supervisor State & Models ────────────────────────────────────────────────

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RunRequest {
    run_id: String,
    owner_key: String,
    #[allow(dead_code)]
    work_order_id: String,
    #[allow(dead_code)]
    step_id: String,
    #[allow(dead_code)]
    attempt_id: String,
    runtime: String,
    files: HashMap<String, String>,
    #[serde(default = "default_timeout")]
    timeout_seconds: u64,
    #[serde(default)]
    extended_time_authorized: bool,
    expires_at: i64,
}

fn default_timeout() -> u64 {
    DEFAULT_TIMEOUT
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct WasmExecuteRequest {
    wasm_b64: String,
    #[serde(default = "default_json_obj")]
    input: Value,
    #[serde(default = "default_wasm_fuel")]
    fuel_limit: u64,
    #[serde(default = "default_wasm_mem")]
    max_memory_bytes: usize,
    expires_at: i64,
}

fn default_json_obj() -> Value {
    json!({})
}
fn default_wasm_fuel() -> u64 {
    DEFAULT_WASM_FUEL
}
fn default_wasm_mem() -> usize {
    DEFAULT_WASM_MEM
}

#[derive(Debug, Deserialize)]
struct OwnerQuery {
    owner_key: String,
}

struct RunRecord {
    owner_key: String,
    result: Value,
    canceled: bool,
}

#[derive(Clone)]
struct AppState {
    runs: Arc<Mutex<HashMap<String, RunRecord>>>,
}

impl AppState {
    fn new() -> Self {
        Self {
            runs: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    fn is_canceled(&self, run_id: &str) -> bool {
        let guard = self.runs.lock().unwrap();
        guard.get(run_id).map(|r| r.canceled).unwrap_or(false)
    }
}

async fn environment_problem(settings: &Settings) -> Option<String> {
    let resp = match docker_request(&settings.docker_sock, "GET", "/info", None, Duration::from_secs(5)).await {
        Ok(r) if r.status == 200 => r,
        _ => return Some("docker_unavailable".to_string()),
    };
    let Ok(info) = serde_json::from_slice::<Value>(&resp.body) else {
        return Some("docker_unavailable".to_string());
    };
    if info.get("CgroupVersion").and_then(|v| v.as_str()) != Some("2")
        && info.get("CgroupVersion").and_then(|v| v.as_u64()) != Some(2)
    {
        return Some("cgroup_v2_required".to_string());
    }
    let has_runtime = info
        .get("Runtimes")
        .and_then(|v| v.as_object())
        .map(|m| m.contains_key(&settings.oci_runtime))
        .unwrap_or(false);
    if !has_runtime {
        return Some("oci_runtime_unavailable".to_string());
    }
    None
}

async fn resolve_image(settings: &Settings, runtime: &str) -> Result<String, String> {
    let Some(pinned) = settings.runtimes.get(runtime) else {
        return Err("runtime_not_allowed".to_string());
    };
    let path = format!("/images/{}/json", url_encode_simple(pinned));
    let resp = docker_request(&settings.docker_sock, "GET", &path, None, Duration::from_secs(5))
        .await
        .map_err(|_| "runtime_missing".to_string())?;
    if resp.status != 200 {
        return Err("runtime_missing".to_string());
    }
    let info: Value = serde_json::from_slice(&resp.body).map_err(|_| "runtime_missing".to_string())?;
    let actual_id = info.get("Id").and_then(|v| v.as_str()).unwrap_or("");
    if actual_id != pinned {
        return Err("runtime_digest_mismatch".to_string());
    }
    Ok(actual_id.to_string())
}

async fn cleanup_orphans(settings: &Settings) {
    let filters = url_encode_simple(&json!({"label": [LABEL]}).to_string());
    let path = format!("/containers/json?all=1&filters={filters}");
    if let Ok(resp) = docker_request(&settings.docker_sock, "GET", &path, None, Duration::from_secs(5)).await {
        if let Ok(Value::Array(items)) = serde_json::from_slice::<Value>(&resp.body) {
            for item in items {
                if let Some(id) = item.get("Id").and_then(|v| v.as_str()) {
                    let del = format!("/containers/{id}?force=1");
                    let _ = docker_request(&settings.docker_sock, "DELETE", &del, None, Duration::from_secs(5)).await;
                }
            }
        }
    }
}

async fn execute_container_run(state: &AppState, settings: &Settings, req: &RunRequest) -> Value {
    if let Some(prob) = environment_problem(settings).await {
        return json!({"status": "refused", "reason": prob});
    }
    let image_id = match resolve_image(settings, &req.runtime).await {
        Ok(id) => id,
        Err(reason) => return json!({"status": "refused", "reason": reason}),
    };
    if !req.files.contains_key("main.py") {
        return json!({"status": "refused", "reason": "main_py_missing"});
    }
    let limit = if req.extended_time_authorized {
        MAX_TIMEOUT
    } else {
        DEFAULT_TIMEOUT
    };
    let timeout = req.timeout_seconds.clamp(1, limit);

    let mut tar_bytes = Vec::new();
    {
        let mut builder = tar::Builder::new(&mut tar_bytes);
        let mut total = 0usize;
        for (name, encoded) in &req.files {
            if name.contains('/') || name.starts_with('.') {
                return json!({"status": "refused", "reason": "file_name_not_allowed"});
            }
            let Ok(data) = B64.decode(encoded.as_bytes()) else {
                return json!({"status": "refused", "reason": "invalid_base64"});
            };
            total += data.len();
            if total > MAX_FILES_BYTES {
                return json!({"status": "refused", "reason": "input_too_large"});
            }
            let mut header = tar::Header::new_gnu();
            header.set_size(data.len() as u64);
            header.set_mode(0o444);
            header.set_cksum();
            if builder.append_data(&mut header, name, data.as_slice()).is_err() {
                return json!({"status": "refused", "reason": "tar_build_failed"});
            }
        }
        if builder.finish().is_err() {
            return json!({"status": "refused", "reason": "tar_finish_failed"});
        }
    }

    let create_payload = json!({
        "Image": image_id,
        "Labels": {
            LABEL: req.run_id,
            "aiw.owner": req.owner_key,
        },
        "Env": [format!("AIW_TIMEOUT={timeout}")],
        "User": "65534:65534",
        "OpenStdin": true,
        "StdinOnce": false,
        "NetworkDisabled": true,
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": true,
            "Tmpfs": { "/tmp": "rw,noexec,nosuid,size=1g" },
            "Memory": 2_147_483_648_u64,
            "MemorySwap": 2_147_483_648_u64,
            "NanoCpus": 2_000_000_000_u64,
            "PidsLimit": 128,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Runtime": settings.oci_runtime,
        }
    });
    let create_bytes = serde_json::to_vec(&create_payload).unwrap();
    let create_resp = match docker_request(
        &settings.docker_sock,
        "POST",
        "/containers/create",
        Some(&create_bytes),
        Duration::from_secs(15),
    )
    .await
    {
        Ok(r) if r.status == 201 => r,
        Ok(r) => {
            return json!({
                "status": "failed",
                "reason": format!("container_create_http_{}", r.status)
            })
        }
        Err(e) => return json!({"status": "failed", "reason": e}),
    };

    let container_id = serde_json::from_slice::<Value>(&create_resp.body)
        .ok()
        .and_then(|v| v.get("Id").and_then(|i| i.as_str()).map(str::to_string))
        .unwrap_or_default();
    if container_id.is_empty() {
        return json!({"status": "failed", "reason": "missing_container_id"});
    }

    if state.is_canceled(&req.run_id) {
        let _ = docker_request(
            &settings.docker_sock,
            "DELETE",
            &format!("/containers/{container_id}?force=1"),
            None,
            Duration::from_secs(10),
        )
        .await;
        return json!({"status": "canceled"});
    }

    let started = Instant::now();
    let mut status_override: Option<&str> = None;

    let attach_res = docker_attach_stdin(&settings.docker_sock, &container_id).await;
    let start_res = docker_request(
        &settings.docker_sock,
        "POST",
        &format!("/containers/{container_id}/start"),
        None,
        Duration::from_secs(15),
    )
    .await;

    if state.is_canceled(&req.run_id) {
        let _ = docker_request(
            &settings.docker_sock,
            "POST",
            &format!("/containers/{container_id}/kill"),
            None,
            Duration::from_secs(5),
        )
        .await;
    }

    if let (Ok(mut stdin), Ok(_)) = (attach_res, start_res) {
        let _ = stdin.write_all(&tar_bytes).await;
        let _ = stdin.shutdown().await;
        drop(stdin);

        let wait_res = docker_request(
            &settings.docker_sock,
            "POST",
            &format!("/containers/{container_id}/wait"),
            None,
            Duration::from_secs(timeout + 10),
        )
        .await;
        if wait_res.is_err() {
            let _ = docker_request(
                &settings.docker_sock,
                "POST",
                &format!("/containers/{container_id}/kill"),
                None,
                Duration::from_secs(5),
            )
            .await;
            status_override = Some("timeout");
        }
    } else {
        status_override = Some("failed");
    }

    let inspect_resp = docker_request(
        &settings.docker_sock,
        "GET",
        &format!("/containers/{container_id}/json"),
        None,
        Duration::from_secs(10),
    )
    .await;
    let logs_resp = docker_request(
        &settings.docker_sock,
        "GET",
        &format!("/containers/{container_id}/logs?stdout=1&stderr=0"),
        None,
        Duration::from_secs(10),
    )
    .await;
    let _ = docker_request(
        &settings.docker_sock,
        "DELETE",
        &format!("/containers/{container_id}?force=1"),
        None,
        Duration::from_secs(10),
    )
    .await;

    let duration_ms = started.elapsed().as_millis() as u64;
    let state_json = inspect_resp
        .ok()
        .and_then(|r| serde_json::from_slice::<Value>(&r.body).ok())
        .and_then(|v| v.get("State").cloned())
        .unwrap_or_else(|| json!({}));
    let exit_code = state_json.get("ExitCode").cloned().unwrap_or(Value::Null);
    let oom_killed = state_json
        .get("OOMKilled")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    if oom_killed {
        return json!({
            "image_id": image_id,
            "oci_runtime": settings.oci_runtime,
            "timeout_seconds": timeout,
            "duration_ms": duration_ms,
            "status": "oom",
            "exit_code": exit_code,
        });
    }
    if let Some(st) = status_override {
        return json!({
            "image_id": image_id,
            "oci_runtime": settings.oci_runtime,
            "timeout_seconds": timeout,
            "duration_ms": duration_ms,
            "status": st,
            "exit_code": exit_code,
        });
    }

    let logs = logs_resp
        .ok()
        .map(|r| demux_docker_stdout(&r.body))
        .unwrap_or_default();
    let frame_line = logs.lines().rev().find(|l| l.starts_with(FRAME));
    let Some(line) = frame_line else {
        let reason = if exit_code.as_i64() == Some(137) {
            "killed_before_result"
        } else {
            "no_result_frame"
        };
        return json!({
            "image_id": image_id,
            "oci_runtime": settings.oci_runtime,
            "timeout_seconds": timeout,
            "duration_ms": duration_ms,
            "status": "failed",
            "exit_code": exit_code,
            "reason": reason,
        });
    };

    let Ok(mut frame_map) = serde_json::from_str::<serde_json::Map<String, Value>>(&line[FRAME.len()..]) else {
        return json!({
            "image_id": image_id,
            "oci_runtime": settings.oci_runtime,
            "timeout_seconds": timeout,
            "duration_ms": duration_ms,
            "status": "failed",
            "exit_code": exit_code,
            "reason": "invalid_result_frame",
        });
    };

    let mut outputs = Vec::new();
    if let Some(Value::String(tar_b64)) = frame_map.remove("out_tar_b64") {
        if let Ok(tar_raw) = B64.decode(tar_b64.as_bytes()) {
            let mut archive = tar::Archive::new(Cursor::new(tar_raw));
            if let Ok(entries) = archive.entries() {
                for entry_res in entries.flatten() {
                    let mut entry = entry_res;
                    let is_file = entry.header().entry_type().is_file();
                    let name = entry
                        .path()
                        .ok()
                        .map(|p| p.to_string_lossy().into_owned())
                        .unwrap_or_default();
                    let mut data = Vec::new();
                    if is_file {
                        let _ = entry.read_to_end(&mut data);
                    }
                    let sha = hex::encode(Sha256::digest(&data));
                    outputs.push(json!({
                        "name": name,
                        "size": data.len(),
                        "sha256": sha,
                        "content_b64": B64.encode(&data),
                    }));
                }
            }
        }
    }

    frame_map.insert("image_id".to_string(), json!(image_id));
    frame_map.insert("oci_runtime".to_string(), json!(settings.oci_runtime));
    frame_map.insert("timeout_seconds".to_string(), json!(timeout));
    frame_map.insert("duration_ms".to_string(), json!(duration_ms));
    frame_map.insert("output_artifacts".to_string(), Value::Array(outputs));
    Value::Object(frame_map)
}

// ── Air-gapped WASM Plugin Sandbox (`wasmi`) ─────────────────────────────────

struct WasmHostState {
    limits: StoreLimits,
}

fn execute_wasm_sandbox(
    wasm_bytes: &[u8],
    input: &Value,
    fuel_limit: u64,
    max_memory_bytes: usize,
) -> Result<(Value, u64), String> {
    let input_json = serde_json::to_string(input).map_err(|e| format!("invalid_input_json: {e}"))?;
    let mut cfg = WasmConfig::default();
    cfg.consume_fuel(true);
    let engine = WasmEngine::new(&cfg);
    let module = Module::new(&engine, wasm_bytes).map_err(|e| format!("wasm_invalid_module: {e}"))?;
    let limits = StoreLimitsBuilder::new()
        .memory_size(max_memory_bytes.clamp(65536, MAX_WASM_MEM))
        .instances(1)
        .memories(1)
        .build();
    let mut store = Store::new(&engine, WasmHostState { limits });
    store.limiter(|s| &mut s.limits);
    let capped_fuel = fuel_limit.clamp(1, MAX_WASM_FUEL);
    store
        .set_fuel(capped_fuel)
        .map_err(|e| format!("wasm_set_fuel_failed: {e}"))?;

    let linker = <Linker<WasmHostState>>::new(&engine);
    let instance = linker
        .instantiate(&mut store, &module)
        .map_err(|e| format!("wasm_instantiate_failed: {e}"))?
        .start(&mut store)
        .map_err(|e| format!("wasm_start_failed: {e}"))?;

    let memory = instance
        .get_memory(&store, "memory")
        .ok_or_else(|| "abi_missing_export:memory".to_string())?;
    let alloc = instance
        .get_typed_func::<i32, i32>(&store, "alloc")
        .map_err(|_| "abi_missing_export:alloc".to_string())?;
    let run = instance
        .get_typed_func::<(i32, i32), i64>(&store, "run")
        .map_err(|_| "abi_missing_export:run".to_string())?;

    let in_bytes = input_json.as_bytes();
    let in_len = i32::try_from(in_bytes.len()).map_err(|_| "input_too_large".to_string())?;
    let in_ptr = alloc
        .call(&mut store, in_len)
        .map_err(|e| format!("wasm_trap:alloc:{e}"))?;
    memory
        .write(&mut store, in_ptr as usize, in_bytes)
        .map_err(|e| format!("wasm_memory_write_failed: {e}"))?;

    let packed = run
        .call(&mut store, (in_ptr, in_len))
        .map_err(|e| {
            let msg = e.to_string();
            if msg.to_ascii_lowercase().contains("fuel") {
                "fuel_exhausted".to_string()
            } else {
                format!("wasm_trap:run:{msg}")
            }
        })?;
    let out_ptr = ((packed as u64) >> 32) as usize;
    let out_len = ((packed as u64) & 0xFFFF_FFFF) as usize;
    if out_len > 4 * 1024 * 1024 {
        return Err("wasm_output_too_large".to_string());
    }
    let mut out_bytes = vec![0u8; out_len];
    memory
        .read(&store, out_ptr, &mut out_bytes)
        .map_err(|e| format!("wasm_memory_read_failed: {e}"))?;
    let output: Value =
        serde_json::from_slice(&out_bytes).map_err(|e| format!("invalid_output_json: {e}"))?;
    let fuel_consumed = capped_fuel.saturating_sub(store.get_fuel().unwrap_or(0));
    Ok((output, fuel_consumed))
}

// ── HTTP Handlers ────────────────────────────────────────────────────────────

async fn health_handler() -> Json<Value> {
    let settings = load_settings();
    let problem = environment_problem(&settings).await;
    let mut runtimes = serde_json::Map::new();
    for name in settings.runtimes.keys() {
        let st = match resolve_image(&settings, name).await {
            Ok(_) => "ok".to_string(),
            Err(err) => err,
        };
        runtimes.insert(name.clone(), Value::String(st));
    }
    Json(json!({
        "ok": problem.is_none(),
        "problem": problem,
        "runtimes": Value::Object(runtimes),
        "wasm_engine": "wasmi",
    }))
}

async fn create_run_handler(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>, (StatusCode, Json<Value>)> {
    let settings = load_settings();
    let sig = headers.get("x-aiw-signature").and_then(|v| v.to_str().ok());
    verify_hmac(&settings.key, &body, sig)?;

    let req: RunRequest = serde_json::from_slice(&body).map_err(|e| {
        (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({"detail": format!("Invalid run request: {e}")})),
        )
    })?;
    if req.run_id.len() < 8 || req.run_id.len() > 80 || req.owner_key.is_empty() {
        return Err((
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({"detail": "Invalid run_id or owner_key"})),
        ));
    }
    if req.expires_at < now_unix() {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "Run request expired"})),
        ));
    }

    {
        let mut guard = state.runs.lock().unwrap();
        if let Some(prev) = guard.get(&req.run_id) {
            if prev.owner_key != req.owner_key {
                return Err((StatusCode::NOT_FOUND, Json(json!({"detail": "Run not found"}))));
            }
            let mut merged = prev.result.as_object().cloned().unwrap_or_default();
            merged.insert("run_id".to_string(), json!(req.run_id));
            return Ok(Json(Value::Object(merged)));
        }
        guard.insert(
            req.run_id.clone(),
            RunRecord {
                owner_key: req.owner_key.clone(),
                result: json!({"status": "running"}),
                canceled: false,
            },
        );
    }

    let mut result = execute_container_run(&state, &settings, &req).await;
    {
        let mut guard = state.runs.lock().unwrap();
        if let Some(entry) = guard.get_mut(&req.run_id) {
            if entry.canceled {
                if let Some(map) = result.as_object_mut() {
                    map.insert("status".to_string(), json!("canceled"));
                }
            }
            entry.result = result.clone();
        }
    }
    let mut merged = result.as_object().cloned().unwrap_or_default();
    merged.insert("run_id".to_string(), json!(req.run_id));
    Ok(Json(Value::Object(merged)))
}

async fn get_run_handler(
    State(state): State<AppState>,
    Path(run_id): Path<String>,
    Query(q): Query<OwnerQuery>,
    headers: HeaderMap,
) -> Result<Json<Value>, (StatusCode, Json<Value>)> {
    let settings = load_settings();
    let sig = headers.get("x-aiw-signature").and_then(|v| v.to_str().ok());
    verify_hmac(&settings.key, format!("{run_id}:{}", q.owner_key).as_bytes(), sig)?;

    let guard = state.runs.lock().unwrap();
    let Some(entry) = guard.get(&run_id) else {
        return Err((StatusCode::NOT_FOUND, Json(json!({"detail": "Run not found"}))));
    };
    if entry.owner_key != q.owner_key {
        return Err((StatusCode::NOT_FOUND, Json(json!({"detail": "Run not found"}))));
    }
    let mut merged = entry.result.as_object().cloned().unwrap_or_default();
    merged.insert("run_id".to_string(), json!(run_id));
    Ok(Json(Value::Object(merged)))
}

async fn cancel_run_handler(
    State(state): State<AppState>,
    Path(run_id): Path<String>,
    Query(q): Query<OwnerQuery>,
    headers: HeaderMap,
) -> Result<Json<Value>, (StatusCode, Json<Value>)> {
    let settings = load_settings();
    let sig = headers.get("x-aiw-signature").and_then(|v| v.to_str().ok());
    verify_hmac(&settings.key, format!("cancel:{run_id}:{}", q.owner_key).as_bytes(), sig)?;

    {
        let mut guard = state.runs.lock().unwrap();
        let entry = guard.entry(run_id.clone()).or_insert_with(|| RunRecord {
            owner_key: q.owner_key.clone(),
            result: json!({"status": "canceled"}),
            canceled: true,
        });
        if entry.owner_key != q.owner_key {
            return Err((StatusCode::NOT_FOUND, Json(json!({"detail": "Run not found"}))));
        }
        entry.canceled = true;
    }

    let filters = url_encode_simple(&json!({"label": [format!("{LABEL}={run_id}")]}).to_string());
    let mut killed = 0u64;
    if let Ok(resp) = docker_request(
        &settings.docker_sock,
        "GET",
        &format!("/containers/json?all=1&filters={filters}"),
        None,
        Duration::from_secs(5),
    )
    .await
    {
        if let Ok(Value::Array(items)) = serde_json::from_slice::<Value>(&resp.body) {
            for item in items {
                if let Some(id) = item.get("Id").and_then(|v| v.as_str()) {
                    if docker_request(
                        &settings.docker_sock,
                        "POST",
                        &format!("/containers/{id}/kill"),
                        None,
                        Duration::from_secs(5),
                    )
                    .await
                    .is_ok()
                    {
                        killed += 1;
                    }
                }
            }
        }
    }

    let mut guard = state.runs.lock().unwrap();
    let entry = guard.get_mut(&run_id).unwrap();
    if entry.result.get("status").and_then(|v| v.as_str()) == Some("running") {
        entry.result = json!({"status": "canceled"});
    }
    let mut merged = entry.result.as_object().cloned().unwrap_or_default();
    merged.insert("run_id".to_string(), json!(run_id));
    merged.insert("killed".to_string(), json!(killed));
    Ok(Json(Value::Object(merged)))
}

async fn wasm_execute_handler(
    headers: HeaderMap,
    body: Bytes,
) -> Result<Json<Value>, (StatusCode, Json<Value>)> {
    let settings = load_settings();
    let sig = headers.get("x-aiw-signature").and_then(|v| v.to_str().ok());
    verify_hmac(&settings.key, &body, sig)?;

    let req: WasmExecuteRequest = serde_json::from_slice(&body).map_err(|e| {
        (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({"detail": format!("Invalid wasm execute request: {e}")})),
        )
    })?;
    if req.expires_at < now_unix() {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "Wasm request expired"})),
        ));
    }
    let wasm_bytes = B64.decode(req.wasm_b64.as_bytes()).map_err(|_| {
        (
            StatusCode::UNPROCESSABLE_ENTITY,
            Json(json!({"detail": "Invalid base64 wasm_b64"})),
        )
    })?;

    let started = Instant::now();
    let input = req.input;
    let fuel = req.fuel_limit;
    let mem = req.max_memory_bytes;
    let res = tokio::task::spawn_blocking(move || execute_wasm_sandbox(&wasm_bytes, &input, fuel, mem))
        .await
        .map_err(|e| {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"detail": format!("wasm worker panic: {e}")})),
            )
        })?;
    let duration_ms = started.elapsed().as_millis() as u64;

    match res {
        Ok((output, fuel_consumed)) => Ok(Json(json!({
            "status": "succeeded",
            "output": output,
            "fuel_consumed": fuel_consumed,
            "duration_ms": duration_ms,
        }))),
        Err(reason) => Ok(Json(json!({
            "status": "failed",
            "reason": reason,
            "duration_ms": duration_ms,
        }))),
    }
}

fn run_healthcheck(port: u16) -> i32 {
    let addr = format!("127.0.0.1:{port}");
    let Ok(mut stream) = StdTcpStream::connect(&addr) else {
        return 1;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(3)));
    if stream
        .write_all(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return 1;
    }
    let mut buf = [0u8; 64];
    match stream.read(&mut buf) {
        Ok(n) if n > 0 => {
            let head = String::from_utf8_lossy(&buf[..n]);
            if head.starts_with("HTTP/1.1 200") || head.starts_with("HTTP/1.0 200") {
                0
            } else {
                1
            }
        }
        _ => 1,
    }
}

#[tokio::main]
async fn main() {
    let port: u16 = env::var("LISTEN_PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8078);

    if env::args().any(|a| a == "--healthcheck") {
        std::process::exit(run_healthcheck(port));
    }

    let settings = load_settings();
    cleanup_orphans(&settings).await;

    let app = Router::new()
        .route("/health", get(health_handler))
        .route("/runs", post(create_run_handler))
        .route("/runs/{run_id}", get(get_run_handler))
        .route("/runs/{run_id}/cancel", post(cancel_run_handler))
        .route("/wasm/execute", post(wasm_execute_handler))
        .with_state(AppState::new());

    let listener = TcpListener::bind(format!("0.0.0.0:{port}"))
        .await
        .expect("bind agent-script-supervisor");
    axum::serve(listener, app)
        .await
        .expect("serve agent-script-supervisor");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_hmac_verification() {
        let mut mac = HmacSha256::new_from_slice(b"secret-key").unwrap();
        mac.update(b"payload");
        let sig = hex::encode(mac.finalize().into_bytes());
        assert!(verify_hmac("secret-key", b"payload", Some(&sig)).is_ok());
        assert!(verify_hmac("secret-key", b"tampered", Some(&sig)).is_err());
        assert!(verify_hmac("", b"payload", Some(&sig)).is_err());
    }

    #[test]
    fn test_demux_docker_stdout() {
        let msg = b"hello\n";
        let mut frame = vec![1, 0, 0, 0];
        frame.extend_from_slice(&(msg.len() as u32).to_be_bytes());
        frame.extend_from_slice(msg);
        assert_eq!(demux_docker_stdout(&frame), "hello\n");
    }
}
