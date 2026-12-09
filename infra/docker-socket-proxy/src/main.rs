//! Least-privilege static Rust HTTP/TCP-to-Unix-socket proxy for Docker Engine API (Package R3a).
//!
//! Bit-exact ACL parity with `proxy.py`, compiled to a static musl binary inside `FROM scratch`.
//! Supports `--healthcheck` CLI probe so Docker healthchecks require zero shell/Python.

use std::collections::HashSet;
use std::env;
use std::io::{Read, Write};
use std::net::TcpStream as StdTcpStream;
use std::sync::OnceLock;
use std::time::Duration;

use regex::Regex;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UnixStream};

const MAX_HEADER_BYTES: usize = 64 * 1024;
const MAX_CREATE_BODY_BYTES: usize = 2 * 1024 * 1024;

const BLOCKED_ADMIN_PREFIXES: &[&str] = &[
    "/swarm",
    "/nodes",
    "/secrets",
    "/configs",
    "/plugins",
    "/distribution",
    "/auth",
];

const READ_PREFIXES: &[&str] = &[
    "/_ping",
    "/version",
    "/info",
    "/containers",
    "/images",
    "/volumes",
    "/networks",
    "/events",
    "/exec",
];

const FORBIDDEN_CAPS: &[&str] = &[
    "SYS_ADMIN",
    "SYS_MODULE",
    "SYS_PTRACE",
    "SYS_RAWIO",
    "DAC_READ_SEARCH",
    "ALL",
];

const ALLOWED_HOST_BINDS: &[&str] = &["/root/.cache/huggingface", "/mnt/scratch-nvme"];

fn version_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^/v\d+\.\d+(?:/|$)").expect("valid version regex"))
}

fn normalize_docker_path(raw_path: &str) -> String {
    let path_only = raw_path
        .split('?')
        .next()
        .unwrap_or("/")
        .split('#')
        .next()
        .unwrap_or("/");
    let path = if path_only.is_empty() { "/" } else { path_only };
    let stripped = if let Some(m) = version_prefix_re().find(path) {
        let rest = &path[m.end()..];
        if rest.is_empty() {
            "/".to_string()
        } else if m.as_str().ends_with('/') {
            format!("/{rest}")
        } else {
            rest.to_string()
        }
    } else {
        path.to_string()
    };
    if stripped.is_empty() {
        "/".to_string()
    } else {
        stripped
    }
}

fn normalize_posix_path(src: &str) -> String {
    let mut parts: Vec<&str> = Vec::new();
    for seg in src.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    format!("/{}", parts.join("/"))
}

fn is_host_bind_allowed(src: &str) -> bool {
    if src.contains("docker.sock") {
        return false;
    }
    if !src.starts_with('/') {
        return true;
    }
    let norm = normalize_posix_path(src);
    ALLOWED_HOST_BINDS.iter().any(|allowed| *allowed == norm)
}

pub fn check_docker_acl(method: &str, raw_path: &str, body: &[u8]) -> (bool, String) {
    let method_u = method.trim().to_ascii_uppercase();
    let norm_path = normalize_docker_path(raw_path);

    if BLOCKED_ADMIN_PREFIXES
        .iter()
        .any(|p| norm_path.starts_with(p))
    {
        return (false, "blocked_admin_endpoint".to_string());
    }

    if method_u == "DELETE"
        && (norm_path.starts_with("/volumes") || norm_path.starts_with("/networks"))
    {
        return (false, "blocked_volume_or_network_delete".to_string());
    }

    if method_u == "GET" || method_u == "HEAD" {
        if READ_PREFIXES
            .iter()
            .any(|p| norm_path == *p || norm_path.starts_with(&format!("{p}/")))
        {
            return (true, "ok".to_string());
        }
        return (false, "endpoint_not_allowed".to_string());
    }

    if method_u == "POST" && norm_path == "/containers/create" {
        let payload: serde_json::Value = match serde_json::from_slice(body) {
            Ok(v) => v,
            Err(_) => return (false, "invalid_json".to_string()),
        };
        let Some(obj) = payload.as_object() else {
            return (false, "invalid_json".to_string());
        };
        let empty_map = serde_json::Map::new();
        let hc = match obj.get("HostConfig") {
            None | Some(serde_json::Value::Null) => &empty_map,
            Some(serde_json::Value::Object(m)) => m,
            Some(_) => return (false, "invalid_json".to_string()),
        };

        if hc.get("Privileged").and_then(|v| v.as_bool()) == Some(true) {
            return (false, "privileged_forbidden".to_string());
        }

        for key in ["PidMode", "NetworkMode", "IpcMode", "UsernsMode"] {
            if hc.get(key).and_then(|v| v.as_str()) == Some("host") {
                return (false, "host_namespace_forbidden".to_string());
            }
        }

        if let Some(arr) = hc.get("CapAdd").and_then(|v| v.as_array()) {
            let forbidden: HashSet<&str> = FORBIDDEN_CAPS.iter().copied().collect();
            for c in arr {
                let raw = c.as_str().unwrap_or_default().to_ascii_uppercase();
                let stripped = raw.strip_prefix("CAP_").unwrap_or(&raw);
                if forbidden.contains(stripped) {
                    return (false, "dangerous_capability_forbidden".to_string());
                }
            }
        }

        if let Some(binds) = hc.get("Binds").and_then(|v| v.as_array()) {
            for b in binds {
                if let Some(s) = b.as_str() {
                    let src = s.split(':').next().unwrap_or("");
                    if !is_host_bind_allowed(src) {
                        return (false, format!("host_bind_forbidden:{src}"));
                    }
                }
            }
        }

        if let Some(mounts) = hc.get("Mounts").and_then(|v| v.as_array()) {
            for m in mounts {
                if let Some(mo) = m.as_object() {
                    let mtype = mo
                        .get("Type")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_ascii_lowercase();
                    if mtype == "bind" {
                        let src = mo.get("Source").and_then(|v| v.as_str()).unwrap_or("");
                        if src.is_empty() || !is_host_bind_allowed(src) {
                            return (false, format!("host_bind_forbidden:{src}"));
                        }
                    }
                }
            }
        }

        return (true, "ok".to_string());
    }

    if method_u == "POST"
        && (norm_path == "/session" || norm_path == "/grpc" || norm_path.starts_with("/grpc/"))
    {
        return (true, "allow_buildkit_session".to_string());
    }

    if (method_u == "POST" || method_u == "DELETE")
        && (norm_path == "/build"
            || norm_path.starts_with("/containers/")
            || norm_path.starts_with("/exec/")
            || norm_path.starts_with("/images/")
            || norm_path.starts_with("/build/"))
    {
        return (true, "ok".to_string());
    }

    (false, "endpoint_not_allowed".to_string())
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

async fn read_headers<R: AsyncReadExt + Unpin>(reader: &mut R) -> Result<(Vec<u8>, Vec<u8>), &'static str> {
    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 8192];
    loop {
        if let Some(idx) = find_subslice(&buf, b"\r\n\r\n") {
            let rest = buf[idx + 4..].to_vec();
            buf.truncate(idx);
            return Ok((buf, rest));
        }
        if buf.len() >= MAX_HEADER_BYTES {
            return Err("header_too_large");
        }
        let n = reader.read(&mut tmp).await.map_err(|_| "io_error")?;
        if n == 0 {
            return Err("eof_before_headers");
        }
        buf.extend_from_slice(&tmp[..n]);
    }
}

async fn read_exact_body<R: AsyncReadExt + Unpin>(
    reader: &mut R,
    initial: Vec<u8>,
    content_length: usize,
) -> Result<(Vec<u8>, Vec<u8>), &'static str> {
    if content_length > MAX_CREATE_BODY_BYTES {
        return Err("body_too_large");
    }
    let mut raw = initial;
    let mut tmp = [0u8; 16384];
    while raw.len() < content_length {
        let want = (content_length - raw.len()).min(tmp.len());
        let n = reader.read(&mut tmp[..want]).await.map_err(|_| "io_error")?;
        if n == 0 {
            return Err("eof_in_body");
        }
        raw.extend_from_slice(&tmp[..n]);
    }
    let decoded = raw[..content_length].to_vec();
    Ok((decoded, raw))
}

async fn read_chunked_body<R: AsyncReadExt + Unpin>(
    reader: &mut R,
    initial: Vec<u8>,
) -> Result<(Vec<u8>, Vec<u8>), &'static str> {
    let mut raw = initial;
    let mut decoded = Vec::new();
    let mut pos = 0usize;
    let mut tmp = [0u8; 16384];

    loop {
        let line_end = loop {
            if let Some(rel) = find_subslice(&raw[pos..], b"\r\n") {
                break pos + rel;
            }
            let n = reader.read(&mut tmp).await.map_err(|_| "io_error")?;
            if n == 0 {
                return Err("eof_in_chunk_header");
            }
            raw.extend_from_slice(&tmp[..n]);
            if raw.len() > MAX_CREATE_BODY_BYTES * 2 {
                return Err("body_too_large");
            }
        };

        let size_line = std::str::from_utf8(&raw[pos..line_end]).map_err(|_| "bad_chunk")?;
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_hex, 16).map_err(|_| "bad_chunk_size")?;
        pos = line_end + 2;

        if size == 0 {
            loop {
                let trailer_end = loop {
                    if let Some(rel) = find_subslice(&raw[pos..], b"\r\n") {
                        break pos + rel;
                    }
                    let n = reader.read(&mut tmp).await.map_err(|_| "io_error")?;
                    if n == 0 {
                        return Err("eof_in_chunk_trailer");
                    }
                    raw.extend_from_slice(&tmp[..n]);
                    if raw.len() > MAX_CREATE_BODY_BYTES * 2 {
                        return Err("body_too_large");
                    }
                };
                if trailer_end == pos {
                    return Ok((decoded, raw));
                }
                pos = trailer_end + 2;
            }
        }

        if decoded.len() + size > MAX_CREATE_BODY_BYTES {
            return Err("body_too_large");
        }
        let needed = pos + size + 2;
        while raw.len() < needed {
            let n = reader.read(&mut tmp).await.map_err(|_| "io_error")?;
            if n == 0 {
                return Err("eof_in_chunk_body");
            }
            raw.extend_from_slice(&tmp[..n]);
            if raw.len() > MAX_CREATE_BODY_BYTES * 2 {
                return Err("body_too_large");
            }
        }
        decoded.extend_from_slice(&raw[pos..pos + size]);
        pos += size + 2;
    }
}

fn rewrite_connection_close(header_bytes: &[u8]) -> Vec<u8> {
    let text = String::from_utf8_lossy(header_bytes);
    let mut lines = text.split("\r\n");
    let request_line = lines.next().unwrap_or("");
    let mut out = vec![request_line.to_string()];
    let mut is_upgrade = false;

    for line in lines {
        let lower = line.to_ascii_lowercase();
        if lower.starts_with("connection:") {
            if lower.contains("upgrade") {
                is_upgrade = true;
                out.push(line.to_string());
            }
        } else {
            out.push(line.to_string());
        }
    }
    if !is_upgrade {
        out.push("Connection: close".to_string());
    }
    out.join("\r\n").into_bytes()
}

async fn send_error(stream: &mut TcpStream, status: u16, message: &str) {
    let reason = match status {
        400 => "Bad Request",
        403 => "Forbidden",
        413 => "Payload Too Large",
        502 => "Bad Gateway",
        _ => "Error",
    };
    let body = serde_json::json!({ "message": message }).to_string();
    let resp = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(resp.as_bytes()).await;
    let _ = stream.shutdown().await;
}

async fn handle_client(mut client: TcpStream, docker_sock: String) {
    let (header_bytes, rest) = match read_headers(&mut client).await {
        Ok(v) => v,
        Err(_) => return,
    };

    let header_str = String::from_utf8_lossy(&header_bytes);
    let mut lines = header_str.split("\r\n");
    let first_line = lines.next().unwrap_or("");
    let parts: Vec<&str> = first_line.split(' ').collect();
    if parts.len() < 2 {
        send_error(&mut client, 400, "Malformed HTTP request line").await;
        return;
    }
    let method = parts[0];
    let raw_path = parts[1];

    let mut transfer_encoding = String::new();
    let mut content_length: usize = 0;
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            let kl = k.trim().to_ascii_lowercase();
            let vl = v.trim();
            if kl == "transfer-encoding" {
                transfer_encoding = vl.to_ascii_lowercase();
            } else if kl == "content-length" {
                if let Ok(n) = vl.parse::<usize>() {
                    content_length = n;
                }
            }
        }
    }

    let norm_path = normalize_docker_path(raw_path);
    let (body, raw_body) = if method.eq_ignore_ascii_case("POST") && norm_path == "/containers/create" {
        if transfer_encoding.contains("chunked") {
            match read_chunked_body(&mut client, rest).await {
                Ok(v) => v,
                Err("body_too_large") => {
                    send_error(&mut client, 413, "Container create payload exceeds 2 MiB limit").await;
                    return;
                }
                Err(_) => {
                    send_error(&mut client, 400, "Malformed container create request body").await;
                    return;
                }
            }
        } else if content_length > 0 {
            match read_exact_body(&mut client, rest, content_length).await {
                Ok(v) => v,
                Err("body_too_large") => {
                    send_error(&mut client, 413, "Container create payload exceeds 2 MiB limit").await;
                    return;
                }
                Err(_) => {
                    send_error(&mut client, 400, "Malformed container create request body").await;
                    return;
                }
            }
        } else {
            (Vec::new(), rest)
        }
    } else {
        (Vec::new(), rest)
    };

    let (allowed, reason) = check_docker_acl(method, raw_path, &body);
    if !allowed {
        send_error(
            &mut client,
            403,
            &format!("Forbidden by docker-socket-proxy: {reason}"),
        )
        .await;
        return;
    }

    let mut upstream = match UnixStream::connect(&docker_sock).await {
        Ok(u) => u,
        Err(e) => {
            send_error(&mut client, 502, &format!("Docker socket connect failed: {e}")).await;
            return;
        }
    };

    let forwarded = rewrite_connection_close(&header_bytes);
    if upstream.write_all(&forwarded).await.is_err()
        || upstream.write_all(b"\r\n\r\n").await.is_err()
        || upstream.write_all(&raw_body).await.is_err()
    {
        return;
    }

    let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
}

fn run_healthcheck(port: u16) -> i32 {
    let addr = format!("127.0.0.1:{port}");
    let Ok(mut stream) = StdTcpStream::connect(&addr) else {
        return 1;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(3)));
    if stream
        .write_all(b"GET /_ping HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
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
        .unwrap_or(2375);

    if env::args().any(|a| a == "--healthcheck") {
        std::process::exit(run_healthcheck(port));
    }

    let host = env::var("LISTEN_HOST").unwrap_or_else(|_| "0.0.0.0".to_string());
    let docker_sock =
        env::var("DOCKER_SOCK").unwrap_or_else(|_| "/var/run/docker.sock".to_string());

    let listener = TcpListener::bind(format!("{host}:{port}"))
        .await
        .expect("bind docker-socket-proxy");

    loop {
        if let Ok((stream, _)) = listener.accept().await {
            let sock = docker_sock.clone();
            tokio::spawn(async move {
                handle_client(stream, sock).await;
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_read_and_lifecycle_endpoints_allowed() {
        assert!(check_docker_acl("GET", "/_ping", b"").0);
        assert!(check_docker_acl("HEAD", "/_ping", b"").0);
        assert!(check_docker_acl("GET", "/v1.45/containers/json", b"").0);
        assert!(check_docker_acl("POST", "/v1.45/containers/infra-strata-1/start", b"").0);
        assert!(check_docker_acl("POST", "/v1.45/exec/exec123/start", b"").0);
        assert!(check_docker_acl("POST", "/v1.45/images/create?fromImage=foo", b"").0);
        assert!(check_docker_acl("POST", "/build", b"").0);
        assert!(check_docker_acl("POST", "/v1.52/session", b"").0);
        assert!(check_docker_acl("POST", "/v1.52/grpc", b"").0);
        assert!(!check_docker_acl("GET", "/v1.52/session", b"").0);
    }

    #[test]
    fn test_admin_and_destructive_blocked() {
        assert_eq!(
            check_docker_acl("POST", "/swarm/init", b"{}"),
            (false, "blocked_admin_endpoint".to_string())
        );
        assert_eq!(
            check_docker_acl("GET", "/v1.45/secrets", b""),
            (false, "blocked_admin_endpoint".to_string())
        );
        assert_eq!(
            check_docker_acl("DELETE", "/volumes/postgres_data", b""),
            (false, "blocked_volume_or_network_delete".to_string())
        );
        assert_eq!(
            check_docker_acl("DELETE", "/networks/app", b""),
            (false, "blocked_volume_or_network_delete".to_string())
        );
    }

    #[test]
    fn test_container_create_inspection() {
        let ok_named = br#"{"HostConfig":{"Binds":["llama_models:/models:ro"]}}"#;
        assert_eq!(
            check_docker_acl("POST", "/v1.45/containers/create", ok_named),
            (true, "ok".to_string())
        );
        let ok_hf = br#"{"HostConfig":{"Binds":["/root/.cache/huggingface:/cache:ro"]}}"#;
        assert_eq!(
            check_docker_acl("POST", "/containers/create", ok_hf),
            (true, "ok".to_string())
        );
        let priv_body = br#"{"HostConfig":{"Privileged":true}}"#;
        assert_eq!(
            check_docker_acl("POST", "/containers/create", priv_body),
            (false, "privileged_forbidden".to_string())
        );
        let ns_body = br#"{"HostConfig":{"PidMode":"host"}}"#;
        assert_eq!(
            check_docker_acl("POST", "/containers/create", ns_body),
            (false, "host_namespace_forbidden".to_string())
        );
        let bind_root = br#"{"HostConfig":{"Binds":["/:/host:rw"]}}"#;
        assert!(!check_docker_acl("POST", "/containers/create", bind_root).0);
        let bind_sock = br#"{"HostConfig":{"Binds":["/var/run/docker.sock:/var/run/docker.sock"]}}"#;
        assert!(!check_docker_acl("POST", "/containers/create", bind_sock).0);
        let mount_etc = br#"{"HostConfig":{"Mounts":[{"Type":"bind","Source":"/etc","Target":"/etc"}]}}"#;
        assert!(!check_docker_acl("POST", "/containers/create", mount_etc).0);
        let cap_body = br#"{"HostConfig":{"CapAdd":["CAP_SYS_ADMIN"]}}"#;
        assert_eq!(
            check_docker_acl("POST", "/containers/create", cap_body),
            (false, "dangerous_capability_forbidden".to_string())
        );
        assert_eq!(
            check_docker_acl("POST", "/containers/create", b"{bad json"),
            (false, "invalid_json".to_string())
        );
    }
}
