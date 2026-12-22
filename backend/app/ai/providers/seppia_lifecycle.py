"""Seppia container lifecycle: prebuilt/source build, update, uninstall, side downloads.

Seppia (https://github.com/sfumato-ai/seppia) is a bare-metal C++20/CUDA LLM
inference engine (zero Python runtime) supporting Qwen4-35B-A3B, Qwen3.6-35B-A3B,
NemoChonk-Nano-95B-A7B, Inkling-2-Mini, and DeepSeek-V4.1-Flash in GGUF and
Safetensors/NVFP4/FP8 formats with SealKV, DFlash2/MTP/DSpark drafting, and
Vision.

It shares the ``strata_data`` volume (and optional ``/mnt/scratch-nvme``) with
Strata and Project Maya:
- ``/data/Strata-data/models/`` — shared weights (zero duplicate downloads for
  compatible GGUF / mmproj checkpoints already downloaded by Strata or Maya);
- ``/data/seppia/configs/``, ``/data/seppia/qcache/``, ``/data/seppia/kv/`` —
  Seppia-specific run configs, quantized weight cache, and NVMe KV parking.

Seppia, Strata, and Project Maya are mutually exclusive on the GPU (and with
GPU-Ollama) and share the same published LAN port (8090). Only one GPU engine
container runs at a time.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import httpx
import structlog

from app.ai import gpu_runtime
from app.ai.providers import strata_lifecycle, strata_manager
from app.ai.providers.strata_manager import StrataError
from app.config import settings

logger = structlog.get_logger()

REPO = "sfumato-ai/seppia"
IMAGE_REPO = "ai-workspace/seppia"
CURRENT_TAG = "current"
BUILDER_IMAGE = "docker:29-cli"

LABEL_ROLE = "aiw.seppia.role"  # server | builder | installer
LABEL_VERSION = "aiw.seppia.version"
LABEL_COMMIT = "aiw.seppia.commit"
LABEL_TARGET_IMAGE = "aiw.seppia.target_image"
LABEL_THEN = "aiw.seppia.then"  # apply | create | prepare
LABEL_ARCHS = "aiw.seppia.archs"
LABEL_METHOD = "aiw.seppia.method"  # prebuilt | source
LABEL_VARIANT = "aiw.seppia.variant"

_RELEASE_KEY = "seppia:latest_release"
_RELEASE_TTL_S = 6 * 3600
_RELEASE_ERROR_TTL_S = 1800
_JOB_ERROR_KEY = "seppia:job_error"
_APPLY_LOCK_KEY = "seppia:apply_lock"
_UNSET = object()

SHM_BYTES = 2 * 1024**3
STOP_TIMEOUT_S = 120

NOT_INSTALLED = (
    "Seppia не установлена: контейнера нет. Установите её на вкладке «Движки» "
    "в «Модели → Провайдеры»."
)


def _cuda_major() -> str:
    m = re.search(r"(\d+)", settings.strata_image_flavor or "cuda13")
    return m.group(1) if m and m.group(1) in ("12", "13") else "13"


def _prebuilt_asset_name(cuda_major: str | None = None) -> str:
    major = cuda_major or _cuda_major()
    return (
        "seppia-linux-x86_64-cu134.tar.gz" if major == "13" else "seppia-linux-x86_64-cu128.tar.gz"
    )


def _runtime_base_image(cuda_major: str | None = None) -> str:
    major = cuda_major or _cuda_major()
    return (
        "nvidia/cuda:13.0.0-runtime-ubuntu24.04"
        if major == "13"
        else "nvidia/cuda:12.8.1-runtime-ubuntu24.04"
    )


def _devel_base_image(cuda_major: str | None = None) -> str:
    major = cuda_major or _cuda_major()
    return (
        "nvidia/cuda:13.0.0-devel-ubuntu24.04"
        if major == "13"
        else "nvidia/cuda:12.8.1-devel-ubuntu24.04"
    )


def render_prebuilt_dockerfile(
    *,
    runtime_base: str,
    version: str,
    commit: str,
    cuda_tag: str,
) -> str:
    """Build a minimal CUDA runtime image wrapping the verified official Seppia binary."""
    return (
        f"FROM {runtime_base}\n"
        "ENV DEBIAN_FRONTEND=noninteractive\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
        "    ca-certificates curl python3 libstdc++6 \\\n"
        "    && rm -rf /var/lib/apt/lists/* \\\n"
        "    && (getent group 10001 >/dev/null || groupadd -g 10001 seppia)\n"
        "COPY seppia /usr/local/bin/seppia\n"
        "RUN chmod 0755 /usr/local/bin/seppia && /usr/local/bin/seppia --version\n"
        f'LABEL {LABEL_VERSION}="{version}" {LABEL_COMMIT}="{commit}" '
        f'{LABEL_METHOD}="prebuilt" {LABEL_ARCHS}="86;89;120" aiw.seppia.cuda="{cuda_tag}"\n'
        "EXPOSE 8080\n"
    )


def render_source_dockerfile(
    *,
    devel_base: str,
    runtime_base: str,
    version: str,
    commit: str,
    cuda_archs: str,
) -> str:
    """Multi-stage C++20/CUDA source build with BuildKit ccache mount -> minimal runtime."""
    return (
        "# syntax=docker/dockerfile:1.7\n"
        f"FROM {devel_base} AS builder\n"
        "ENV DEBIAN_FRONTEND=noninteractive\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
        "    build-essential cmake ninja-build ccache git ca-certificates pkg-config curl \\\n"
        "    && rm -rf /var/lib/apt/lists/*\n"
        "WORKDIR /src\n"
        "COPY . .\n"
        "RUN --mount=type=cache,id=seppia-src-ccache,target=/ccache \\\n"
        "    CCACHE_DIR=/ccache \\\n"
        f"    cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release \\\n"
        "        -DSEPPIA_BUILD_TESTS=OFF \\\n"
        f'        -DCMAKE_CUDA_ARCHITECTURES="{cuda_archs}" \\\n'
        "        -DCMAKE_CXX_COMPILER_LAUNCHER=ccache \\\n"
        "        -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache \\\n"
        '    && CCACHE_DIR=/ccache cmake --build /build --target seppia -j "$(nproc)" \\\n'
        "    && mkdir -p /out && cp /build/seppia /out/seppia && rm -rf /build\n"
        f"FROM {runtime_base}\n"
        "ENV DEBIAN_FRONTEND=noninteractive\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
        "    ca-certificates curl python3 libstdc++6 \\\n"
        "    && rm -rf /var/lib/apt/lists/* \\\n"
        "    && (getent group 10001 >/dev/null || groupadd -g 10001 seppia)\n"
        "COPY --from=builder /out/seppia /usr/local/bin/seppia\n"
        "RUN chmod 0755 /usr/local/bin/seppia && /usr/local/bin/seppia --version\n"
        f'LABEL {LABEL_VERSION}="{version}" {LABEL_COMMIT}="{commit}" '
        f'{LABEL_METHOD}="source" {LABEL_ARCHS}="{cuda_archs}"\n'
        "EXPOSE 8080\n"
    )


# Package prebuilt Seppia release binary (verified against official SHA256SUMS.txt).
# $0 tag (vX.Y.Z), $1 asset filename, $2 runtime_base, $3 target image, $4 version, $5 commit, $6 cuda_tag
BUILD_PREBUILT_SCRIPT = (
    "set -eu; trap 'rm -rf /src' EXIT; "
    "apk add --no-cache curl tar gzip coreutils >/dev/null; "
    "mkdir -p /src/ctx /src/extract; "
    'base_url="https://github.com/' + REPO + '/releases/download/$0"; '
    'echo "[seppia] Downloading $1 and SHA256SUMS.txt from $0..."; '
    'curl -fsSL --retry 5 "$base_url/$1" -o "/src/$1"; '
    'curl -fsSL --retry 5 "$base_url/SHA256SUMS.txt" -o /src/SHA256SUMS.txt; '
    'expected=$(awk -v f="$1" \'$2 == f || $2 == ("*" f) {print $1; exit}\' /src/SHA256SUMS.txt); '
    '[ -n "$expected" ] || { echo "[seppia] SHA256 entry not found for $1" >&2; exit 1; }; '
    "actual=$(sha256sum \"/src/$1\" | awk '{print $1}'); "
    '[ "$expected" = "$actual" ] || { echo "[seppia] SHA256 mismatch: expected $expected got $actual" >&2; exit 1; }; '
    'echo "[seppia] SHA256 verified ($actual)"; '
    'tar -xzf "/src/$1" -C /src/extract; '
    "bin=$(find /src/extract -type f -name seppia -perm -u+x | head -n 1); "
    '[ -n "$bin" ] || bin=$(find /src/extract -type f -name seppia | head -n 1); '
    '[ -n "$bin" ] || { echo "[seppia] seppia binary not found in archive" >&2; exit 1; }; '
    'cp "$bin" /src/ctx/seppia; chmod 0755 /src/ctx/seppia; '
    "cat > /src/ctx/Dockerfile <<EOF\n"
    "FROM $2\n"
    "ENV DEBIAN_FRONTEND=noninteractive\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl python3 libstdc++6 \\\n"
    "    && rm -rf /var/lib/apt/lists/* \\\n"
    "    && (getent group 10001 >/dev/null || groupadd -g 10001 seppia)\n"
    "COPY seppia /usr/local/bin/seppia\n"
    "RUN chmod 0755 /usr/local/bin/seppia && /usr/local/bin/seppia --version\n"
    "LABEL "
    + LABEL_VERSION
    + '="$4" '
    + LABEL_COMMIT
    + '="$5" '
    + LABEL_METHOD
    + '="prebuilt" '
    + LABEL_ARCHS
    + '="86;89;120" aiw.seppia.cuda="$6"\n'
    "EXPOSE 8080\n"
    "EOF\n"
    'DOCKER_BUILDKIT=1 docker build -t "$3" /src/ctx'
)

# Compile Seppia from GitHub release tag with BuildKit ccache mount.
# $0 tag (vX.Y.Z), $1 devel_base, $2 runtime_base, $3 cuda_archs, $4 target image, $5 version, $6 commit
BUILD_FROM_SOURCE_SCRIPT = (
    "set -eu; trap 'rm -rf /src' EXIT; "
    "apk add --no-cache git >/dev/null; "
    'echo "[seppia] Cloning ' + REPO + ' @ $0..."; '
    'git clone -q --depth 1 --branch "$0" https://github.com/' + REPO + " /src; "
    "cat > /src/Dockerfile.aiw-src <<EOF\n"
    "# syntax=docker/dockerfile:1.7\n"
    "FROM $1 AS builder\n"
    "ENV DEBIAN_FRONTEND=noninteractive\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends \\\n"
    "    build-essential cmake ninja-build ccache git ca-certificates pkg-config curl \\\n"
    "    && rm -rf /var/lib/apt/lists/*\n"
    "WORKDIR /src\n"
    "COPY . .\n"
    "RUN --mount=type=cache,id=seppia-src-ccache,target=/ccache \\\n"
    "    CCACHE_DIR=/ccache \\\n"
    "    cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release -DSEPPIA_BUILD_TESTS=OFF \\\n"
    '        -DCMAKE_CUDA_ARCHITECTURES="$3" \\\n'
    "        -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache \\\n"
    '    && CCACHE_DIR=/ccache cmake --build /build --target seppia -j "\\$(nproc)" \\\n'
    "    && mkdir -p /out && cp /build/seppia /out/seppia && rm -rf /build\n"
    "FROM $2\n"
    "ENV DEBIAN_FRONTEND=noninteractive\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl python3 libstdc++6 \\\n"
    "    && rm -rf /var/lib/apt/lists/* \\\n"
    "    && (getent group 10001 >/dev/null || groupadd -g 10001 seppia)\n"
    "COPY --from=builder /out/seppia /usr/local/bin/seppia\n"
    "RUN chmod 0755 /usr/local/bin/seppia && /usr/local/bin/seppia --version\n"
    "LABEL "
    + LABEL_VERSION
    + '="$5" '
    + LABEL_COMMIT
    + '="$6" '
    + LABEL_METHOD
    + '="source" '
    + LABEL_ARCHS
    + '="$3"\n'
    "EXPOSE 8080\n"
    "EOF\n"
    'DOCKER_BUILDKIT=1 docker build -f /src/Dockerfile.aiw-src -t "$4" /src'
)


SEPPIA_ENTRYPOINT_SCRIPT = r"""gid="${STRATA_SHARED_GID:-10001}"
mkdir -p /data/Strata-data/models /data/seppia/configs /data/seppia/qcache /data/seppia/kv
chgrp "$gid" /data /data/aiw*.env /data/aiw-runtime.json 2>/dev/null || true
chmod g+rw /data/aiw*.env /data/aiw-runtime.json 2>/dev/null || true
for d in /data/seppia /data/seppia/configs /data/seppia/qcache /data/seppia/kv /data/Strata-data/models; do
  chgrp -R "$gid" "$d" 2>/dev/null || true
  chmod -R g+rwX "$d" 2>/dev/null || true
  find "$d" -type d -exec chmod g+s {} + 2>/dev/null || true
done
if [ -d /mnt/scratch-nvme/strata ]; then
  mkdir -p /mnt/scratch-nvme/strata/Strata-data/models /mnt/scratch-nvme/strata/seppia/qcache /mnt/scratch-nvme/strata/seppia/kv 2>/dev/null || true
  chgrp -R "$gid" /mnt/scratch-nvme/strata 2>/dev/null || true
  chmod -R g+rwX /mnt/scratch-nvme/strata 2>/dev/null || true
  find /mnt/scratch-nvme/strata -type d -exec chmod g+s {} + 2>/dev/null || true
fi
umask 002
envfile="${AIW_ENV_FILE:-/data/aiw.env}"
set -a
[ -f "$envfile" ] && . "$envfile"
set +a
[ -f "$envfile" ] && sed -i '/^REINSTALL=/d' "$envfile"

python3 - "$envfile" <<'PY'
import fnmatch
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

envfile = sys.argv[1]
setup_id = (os.environ.get("SETUP_ID") or os.environ.get("MODEL") or "").strip()
variant_id = (os.environ.get("VARIANT_ID") or setup_id).strip()
family = (os.environ.get("FAMILY") or "seppia_qwen4").strip()
context = int(os.environ.get("CONTEXT") or "131072")
vision_on = str(os.environ.get("VISION") or "yes").strip().lower() not in ("no", "off", "false", "0")
install_only = str(os.environ.get("INSTALL_ONLY") or "0") == "1"
refresh_files = str(os.environ.get("REFRESH_MODEL_FILES") or "0") == "1"
raw_data_dir = (os.environ.get("DATA_DIR") or "").strip()
served_name = (os.environ.get("SERVED_NAME") or "qwen4-35b-a3b").strip()
tag = setup_id.lower().replace("/", "-")
cfg_path = pathlib.Path("/data/seppia/configs") / f"seppia-{tag}.json"
cfg = {}
if cfg_path.is_file():
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}

if not raw_data_dir and isinstance(cfg.get("model_path"), str) and "/mnt/scratch-nvme/strata/" in cfg["model_path"]:
    raw_data_dir = "/mnt/scratch-nvme/strata/Strata-data"
base_data = raw_data_dir or "/data/Strata-data"
models_root = pathlib.Path(base_data) / "models"
models_root.mkdir(parents=True, exist_ok=True)

hf_token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
if not hf_token:
    for tok_file in ("/data/seppia/hf.token", "/data/hf.token"):
        p = pathlib.Path(tok_file)
        if p.is_file():
            hf_token = p.read_text(encoding="utf-8", errors="ignore").strip()
            if hf_token:
                break

def _hf_api_files(repo: str) -> list[dict]:
    url = f"https://huggingface.co/api/models/{repo}?blobs=true"
    headers = {"User-Agent": "ai-workspace-seppia/1.0"}
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("siblings") or []

def _download_file(repo: str, rfilename: str, dst: pathlib.Path, expected_size: int | None, expected_sha: str | None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and not refresh_files:
        sz = dst.stat().st_size
        if sz > 0 and (expected_size is None or sz == expected_size):
            print(f"[seppia] reusing existing file: {dst}", flush=True)
            return
    part = dst.with_name(dst.name + ".part")
    url = f"https://huggingface.co/{repo}/resolve/main/{urllib.parse.quote(rfilename, safe='/')}"
    cmd = ["curl", "-fL", "--retry", "5", "--retry-delay", "5", "-C", "-", "-o", str(part)]
    if hf_token:
        cmd += ["-H", f"Authorization: Bearer {hf_token}"]
    cmd.append(url)
    print(f"[seppia] curl -o {dst} ({repo}/{rfilename})", flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    last_pct = -1
    while proc.poll() is None:
        if part.is_file() and expected_size and expected_size > 0:
            cur = part.stat().st_size
            pct = min(99, int((cur * 100) / expected_size))
            if pct != last_pct:
                print(
                    f"  {dst.name}: {cur / 1e9:.2f} / {expected_size / 1e9:.2f} GB ({pct}%)",
                    flush=True,
                )
                last_pct = pct
        import time
        time.sleep(2)
    out = proc.stdout.read() if proc.stdout else ""
    if proc.returncode != 0:
        raise RuntimeError(f"curl failed ({proc.returncode}) for {rfilename}: {out[-300:]}")
    if expected_sha and len(expected_sha) == 64:
        print(f"[seppia] verifying sha256 for {dst.name}...", flush=True)
        h = hashlib.sha256()
        with part.open("rb") as fh:
            for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
                h.update(chunk)
        got = h.hexdigest()
        if got != expected_sha.lower():
            part.unlink(missing_ok=True)
            raise RuntimeError(f"SHA256 mismatch for {dst.name}: expected {expected_sha}, got {got}")
    part.replace(dst)
    if expected_size:
        print(f"  {dst.name}: {expected_size / 1e9:.2f} / {expected_size / 1e9:.2f} GB (100%)", flush=True)

def _download_repo_subset(repo: str, patterns: list[str], target_dir: pathlib.Path) -> list[pathlib.Path]:
    siblings = _hf_api_files(repo)
    selected = []
    for s in siblings:
        rf = str(s.get("rfilename") or "")
        if not rf:
            continue
        if not patterns:
            if (
                rf == ".gitattributes"
                or rf.startswith(("imgs/", "images/", "assets/", "docs/", "original/", "gguf/"))
                or rf.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".pdf"))
            ):
                continue
            selected.append(s)
        elif any(fnmatch.fnmatch(rf, p) or fnmatch.fnmatch(os.path.basename(rf), p) for p in patterns):
            selected.append(s)
    if not selected:
        raise RuntimeError(f"No files in {repo} matched patterns {patterns}")
    total_gb = sum(int(s.get("size") or (s.get("lfs") or {}).get("size") or 0) for s in selected) / 1e9
    if total_gb > 0:
        print(f"The model is {total_gb:.1f} GB", flush=True)
    saved: list[pathlib.Path] = []
    for s in selected:
        rf = str(s["rfilename"])
        lfs = s.get("lfs") or {}
        sz = int(s.get("size") or lfs.get("size") or 0) or None
        sha = str(lfs.get("oid") or "").strip() or None
        dst = target_dir / (os.path.basename(rf) if len(patterns) > 0 and all("/" not in p for p in patterns) else rf)
        _download_file(repo, rf, dst, sz, sha)
        saved.append(dst)
    return saved

# Load variant download/path specification written by backend in env/config
spec_json = os.environ.get("SEPPIA_SPEC_JSON") or ""
spec = json.loads(spec_json) if spec_json else (cfg.get("spec") or {})
model_path_str = str(cfg.get("model_path") or spec.get("model_path") or "").strip()
mmproj_path_str = str(cfg.get("mmproj_path") or spec.get("mmproj_path") or "").strip()
drafter_path_str = str(cfg.get("drafter_path") or spec.get("drafter_path") or "").strip()

def _exists_complete(p_str: str) -> bool:
    if not p_str:
        return False
    p = pathlib.Path(p_str)
    if p.is_file():
        return p.stat().st_size > 0 and not p.with_name(p.name + ".part").exists()
    if p.is_dir():
        if not ((p / "config.json").is_file() or (p / "params.json").is_file()):
            return False
        if any(p.rglob("*.part")):
            return False
        idxs = [
            idx
            for idx in (p / "model.safetensors.index.json", p / "consolidated.safetensors.index.json")
            if idx.is_file()
        ]
        if idxs:
            for idx in idxs:
                try:
                    wm = (json.loads(idx.read_text(encoding="utf-8")) or {}).get("weight_map") or {}
                except Exception:
                    return False
                shards = {str(v) for v in wm.values() if isinstance(v, str) and v}
                if not shards or any(not (p / s).is_file() or (p / s).stat().st_size <= 0 for s in shards):
                    return False
            return True
        return any(f.is_file() and f.stat().st_size > 0 for f in p.glob("*.safetensors"))
    return False

if install_only or refresh_files or not _exists_complete(model_path_str):
    hf_repo = str(spec.get("hf_repo") or "").strip()
    hf_patterns = list(spec.get("hf_patterns") or [])
    rel_dir = str(spec.get("rel_dir") or f"seppia/{tag}").strip("/")
    target_dir = models_root / rel_dir
    if not _exists_complete(model_path_str) or refresh_files:
        if not hf_repo:
            raise RuntimeError(f"Model files not found at {model_path_str} and no hf_repo configured")
        saved = _download_repo_subset(hf_repo, hf_patterns, target_dir)
        if spec.get("format") == "safetensors":
            model_path_str = str(target_dir)
        else:
            ggufs = sorted(p for p in saved if p.suffix.lower() == ".gguf" and not p.name.lower().startswith("mmproj"))
            if ggufs:
                model_path_str = str(ggufs[0])
    if vision_on and not _exists_complete(mmproj_path_str) and spec.get("mmproj_repo"):
        mm_dir = models_root / str(spec.get("mmproj_rel_dir") or rel_dir).strip("/")
        saved_mm = _download_repo_subset(str(spec["mmproj_repo"]), list(spec.get("mmproj_patterns") or ["mmproj*BF16*.gguf"]), mm_dir)
        if saved_mm:
            mmproj_path_str = str(saved_mm[0])
    if spec.get("drafter_repo") and not _exists_complete(drafter_path_str):
        dr_dir = models_root / str(spec.get("drafter_rel_dir") or f"{rel_dir}/DFlash2").strip("/")
        _download_repo_subset(str(spec["drafter_repo"]), [], dr_dir)
        drafter_path_str = str(dr_dir)

    cfg.update({
        "engine": "seppia",
        "variant_id": variant_id,
        "setup_id": setup_id,
        "family": family,
        "model_name": served_name,
        "context": context,
        "vision": vision_on,
        "model_path": model_path_str,
        "mmproj_path": mmproj_path_str or None,
        "drafter_path": drafter_path_str or None,
        "spec": spec,
    })
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print(f"[seppia] config saved to {cfg_path}", flush=True)
    if install_only:
        sys.exit(0)
PY
rc=$?
[ "$rc" -ne 0 ] && exit "$rc"
[ "${INSTALL_ONLY:-0}" = "1" ] && exit 0

exec python3 - <<'PY'
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import urllib.request

setup_id = (os.environ.get("SETUP_ID") or os.environ.get("MODEL") or "").strip()
tag = setup_id.lower().replace("/", "-")
cfg_path = pathlib.Path("/data/seppia/configs") / f"seppia-{tag}.json"
rt_path = pathlib.Path("/data/aiw-runtime.json")
cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
rt = json.loads(rt_path.read_text(encoding="utf-8")) if rt_path.is_file() else {}
seppia_tag = (rt.get("seppia_by_tag") or {}).get(tag) or {}
keys = seppia_tag.get("config_keys") or {}
flag_args = seppia_tag.get("config_args") or {}

# Best-effort ComfyUI VRAM handoff before loading model
if rt.get("free_comfyui_before_load", True):
    try:
        req = urllib.request.Request(
            "http://host-gateway:8188/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass

model_path = str(cfg.get("model_path") or "").strip()
if not model_path:
    print("[seppia] ERROR: missing model_path in config", file=sys.stderr, flush=True)
    sys.exit(1)
model_p = pathlib.Path(model_path)
if not model_p.exists():
    print(f"[seppia] ERROR: model files not found at {model_path}", file=sys.stderr, flush=True)
    sys.exit(1)
if model_p.is_dir():
    jinja_p = model_p / "chat_template.jinja"
    tok_cfg_p = model_p / "tokenizer_config.json"
    if not jinja_p.is_file() and tok_cfg_p.is_file():
        try:
            tok_cfg = json.loads(tok_cfg_p.read_text(encoding="utf-8"))
            tmpl = tok_cfg.get("chat_template") if isinstance(tok_cfg, dict) else None
            if isinstance(tmpl, str) and "**{" in tmpl:
                sanitized = tmpl.replace(
                    '{%- set schema.d = dict(schema.d, **{k: v}) -%}',
                    '{%- set _ = schema.d.update({k: v}) -%}',
                )
                if "**{" not in sanitized:
                    jinja_p.write_text(sanitized, encoding="utf-8")
                    print(f"[seppia] wrote llama-jinja compatible {jinja_p}", flush=True)
        except Exception:
            pass

port = str(os.environ.get("PORT") or "8080")
api_key = (os.environ.get("API_KEY") or "").strip()
served_name = str(cfg.get("model_name") or os.environ.get("SERVED_NAME") or setup_id).strip()
context = int(keys.get("context") or os.environ.get("CONTEXT") or cfg.get("context") or 131072)
vision_on = str(os.environ.get("VISION") or ("yes" if cfg.get("vision", True) else "no")).strip().lower() not in ("no", "off", "false", "0")
mmproj_path = str(cfg.get("mmproj_path") or "").strip()
drafter_path = str(cfg.get("drafter_path") or "").strip()
use_extra = "/mnt/scratch-nvme/strata/" in model_path
seppia_root = pathlib.Path("/mnt/scratch-nvme/strata/seppia") if use_extra else pathlib.Path("/data/seppia")
qcache_dir = seppia_root / "qcache"
kv_dir = seppia_root / "kv"
qcache_dir.mkdir(parents=True, exist_ok=True)
kv_dir.mkdir(parents=True, exist_ok=True)

cmd = [
    "/usr/local/bin/seppia",
    "serve",
    model_path,
    "--host", "0.0.0.0",
    "--port", port,
    "--admin-host", "0.0.0.0",
    "--admin-port", "0",
    "--model-id", served_name,
    "--ctx", str(context),
    "--vram-budget", "auto",
    "--qcache", "on",
    "--qcache-dir", str(qcache_dir),
    "--kv-disk", str(kv_dir),
    "--kv-disk-budget", "8gb",
    "--structured-outputs", "on",
    "--thinking-answer-reserve", "512",
    "--thinking-loop-guard", "on",
    "--no-banner",
]
if api_key:
    cmd += ["--api-key", api_key, "--admin-api-key", api_key]
else:
    cmd += ["--unsafe-admin-no-auth"]

# Critical for RTX 3090: profile 3090 defaults vision=off unless explicitly enabled.
if vision_on:
    vmode = str(keys.get("vision_mode") or "on").strip().lower()
    if vmode not in ("auto", "on", "dynamic", "resident"):
        vmode = "on"
    if mmproj_path and pathlib.Path(mmproj_path).is_file():
        cmd += ["--vision", vmode, "--vision-path", mmproj_path]
    elif pathlib.Path(model_path).is_dir():
        cmd += ["--vision", vmode]
else:
    cmd += ["--vision", "off"]

kv_fmt = str(keys.get("kv_type") or "").strip().lower()
if kv_fmt:
    cmd += ["--quant", f"kv={kv_fmt}"]

drafter = str(keys.get("drafter") or "").strip().lower()
if drafter:
    cmd += ["--drafter", drafter]
    if drafter in ("dflash2", "hybrid") and drafter_path and pathlib.Path(drafter_path).exists():
        cmd += ["--drafter-path", drafter_path]
elif drafter_path and pathlib.Path(drafter_path).exists():
    cmd += ["--drafter-path", drafter_path]

parallel = int(keys.get("parallel") or 0)
if parallel > 0:
    cmd += ["--max-batch", str(parallel)]

vram_reserve_gb = keys.get("vram_reserve_gb")
if vram_reserve_gb is not None and float(vram_reserve_gb) > 0:
    mib = int(round(float(vram_reserve_gb) * 1024))
    cmd += ["--vram-reserve", f"{mib}mib"]

effort = str(keys.get("reasoning_effort") or "").strip().lower()
if effort in ("none", "off", "minimal", "low", "medium", "high", "xhigh", "max"):
    cmd += ["--default-effort", effort]

t_budget = keys.get("thinking_budget")
if isinstance(t_budget, int) and t_budget > 0:
    cmd += ["--thinking-max-tokens", str(t_budget)]

sampling = keys.get("sampling") or {}
if isinstance(sampling, dict):
    if sampling.get("temperature") is not None:
        cmd += ["--temperature", str(sampling["temperature"])]
    if sampling.get("top_p") is not None:
        cmd += ["--top-p", str(sampling["top_p"])]
    if sampling.get("top_k") is not None and int(sampling["top_k"]) > 0:
        cmd += ["--top-k", str(int(sampling["top_k"]))]
    if sampling.get("min_p") is not None and float(sampling["min_p"]) > 0:
        cmd += ["--min-p", str(sampling["min_p"])]

for flag, val in flag_args.items():
    if val is True:
        cmd.append(str(flag))
    elif val not in (None, False):
        cmd += [str(flag), str(val)]

idle_unload_s = int(rt.get("idle_unload_s") or 0)
print(f"[seppia] exec: {' '.join(cmd)}", flush=True)
proc = subprocess.Popen(cmd)

def _forward_sig(signum, _frame):
    try:
        proc.send_signal(signum)
    except Exception:
        pass

signal.signal(signal.SIGTERM, _forward_sig)
signal.signal(signal.SIGINT, _forward_sig)

if idle_unload_s > 0:
    def _idle_watchdog() -> None:
        last_activity = time.monotonic()
        last_total_reqs = -1
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["X-Admin-Key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"
        while proc.poll() is None:
            time.sleep(15)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
                    h = json.loads(r.read().decode("utf-8"))
                if not h.get("ready"):
                    last_activity = time.monotonic()
                    continue
                if int(h.get("running") or 0) > 0 or int(h.get("waiting") or 0) > 0:
                    last_activity = time.monotonic()
                    continue
                try:
                    req_s = urllib.request.Request(f"http://127.0.0.1:{port}/v1/stats", headers=headers)
                    with urllib.request.urlopen(req_s, timeout=3) as rs:
                        st = json.loads(rs.read().decode("utf-8"))
                    cur_reqs = int(st.get("requests_completed") or st.get("total_requests") or 0)
                    if cur_reqs != last_total_reqs:
                        last_total_reqs = cur_reqs
                        last_activity = time.monotonic()
                        continue
                except Exception:
                    pass
                if (time.monotonic() - last_activity) >= idle_unload_s:
                    u_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/admin/models/unload",
                        data=b"{}",
                        headers=headers,
                        method="POST",
                    )
                    urllib.request.urlopen(u_req, timeout=15).read()
                    print(f"[seppia] idle unload triggered after {idle_unload_s}s", flush=True)
                    last_activity = time.monotonic()
            except Exception:
                pass

    t = threading.Thread(target=_idle_watchdog, daemon=True)
    t.start()

sys.exit(proc.wait())
PY
"""


def _redis():
    from app.utils.redis_client import get_sync_redis

    return get_sync_redis()


async def _by_role(role: str) -> dict | None:
    from app.utils.docker_http import docker_socket_available

    if not docker_socket_available(strata_manager._DOCKER_SOCK):
        return None
    filters = json.dumps({"label": [f"{LABEL_ROLE}={role}"]})
    r = await strata_lifecycle._get("/containers/json", all="true", filters=filters)
    if r.status_code != 200:
        return None
    rows = r.json()
    return rows[0] if rows else None


async def find_container() -> dict | None:
    from app.utils.docker_http import docker_socket_available

    if not docker_socket_available(strata_manager._DOCKER_SOCK):
        return None
    filters = json.dumps({"label": [f"com.docker.compose.service={settings.seppia_service_name}"]})
    async with strata_manager._docker() as client:
        if not hasattr(client, "get"):
            return None
        r = await client.get("/containers/json", params={"filters": filters, "all": "true"})
        r.raise_for_status()
        rows = [
            row for row in r.json() if not any("-retired-" in n for n in row.get("Names") or [])
        ]
        if rows:
            return rows[0]
    return await _by_role("server")


async def server_version(container: dict | None = None) -> dict | None:
    container = container or await find_container()
    if not container:
        return None
    image_id = container.get("ImageID") or ""
    info = await strata_lifecycle._image(image_id) if image_id else None
    labels = (info or {}).get("Config", {}).get("Labels") or {}
    c_labels = container.get("Labels") or {}
    version = (
        c_labels.get(LABEL_VERSION)
        or labels.get(LABEL_VERSION)
        or labels.get(strata_lifecycle.OCI_VERSION_LABEL)
    )
    commit = c_labels.get(LABEL_COMMIT) or labels.get(LABEL_COMMIT)
    method = c_labels.get(LABEL_METHOD) or labels.get(LABEL_METHOD) or "prebuilt"
    archs = c_labels.get(LABEL_ARCHS) or labels.get(LABEL_ARCHS)
    image = container.get("Image") or ""
    if not version and ":" in image:
        tag = image.rsplit(":", 1)[1]
        if tag != CURRENT_TAG:
            version = tag.split("-", 1)[0]
    return {
        "version": version,
        "commit": commit,
        "build_method": method,
        "archs": archs,
        "image": image,
        "image_id": image_id,
        "created": (info or {}).get("Created"),
    }


async def latest_release(*, force: bool = False) -> dict:
    """Newest Seppia release on GitHub (cached for 6 hours)."""
    if not force:
        try:
            raw = _redis().get(_RELEASE_KEY)
            if raw:
                return json.loads(raw)
        except Exception:  # noqa: BLE001
            pass
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-workspace-seppia"}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            r = await client.get(f"https://api.github.com/repos/{REPO}/releases/latest")
            r.raise_for_status()
            rel = r.json()
            tag = rel["tag_name"]
            c = await client.get(f"https://api.github.com/repos/{REPO}/commits/{tag}")
            c.raise_for_status()
            version = tag.lstrip("v")
            assets = {a.get("name") for a in (rel.get("assets") or []) if a.get("name")}
            wanted_asset = _prebuilt_asset_name()
            fallback_asset = "seppia-linux-x86_64.tar.gz"
            chosen_asset = (
                wanted_asset
                if wanted_asset in assets
                else (fallback_asset if fallback_asset in assets else None)
            )
            has_prebuilt = bool(chosen_asset and "SHA256SUMS.txt" in assets)
            out = {
                "version": version,
                "tag": tag,
                "commit": c.json()["sha"],
                "published_at": rel.get("published_at"),
                "name": rel.get("name") or tag,
                "notes": (rel.get("body") or "")[:4000],
                "url": rel.get("html_url"),
                "checked_at": int(time.time()),
                "flavor": settings.strata_image_flavor,
                "image_version": version,
                "install_method": "prebuilt" if has_prebuilt else "build",
                "prebuilt_asset": chosen_asset,
                "image_commit": c.json()["sha"],
                "supported": True,
            }
        ttl = _RELEASE_TTL_S
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"GitHub недоступен: {str(exc)[:200]}", "checked_at": int(time.time())}
        ttl = _RELEASE_ERROR_TTL_S
    try:
        _redis().set(_RELEASE_KEY, json.dumps(out), ex=ttl)
    except Exception:  # noqa: BLE001
        pass
    return out


def target_image(version: str, *, from_source: bool = False) -> str:
    suffix = "-src" if from_source else ""
    return f"{IMAGE_REPO}:{version}{suffix}"


def _clear_job_error() -> None:
    try:
        _redis().delete(_JOB_ERROR_KEY)
    except Exception:  # noqa: BLE001
        pass


def _job_error() -> str | None:
    try:
        raw = _redis().get(_JOB_ERROR_KEY)
        return raw.decode() if isinstance(raw, bytes) else raw
    except Exception:  # noqa: BLE001
        return None


async def job_status() -> dict | None:
    c = await _by_role("builder")
    if not c:
        return None
    labels = c.get("Labels") or {}
    info = await strata_lifecycle._inspect(c["Id"])
    state = info.get("State") or {}
    if state.get("Running"):
        stage = "building"
    elif state.get("ExitCode") == 0 and state.get("FinishedAt", "").startswith("0001"):
        stage = "building"
    elif state.get("ExitCode") == 0:
        stage = "built"
    else:
        stage = "failed"
    error = _job_error()
    if stage == "built" and error:
        stage = "apply_failed"
    try:
        logs = await strata_manager.log_tail(30 if stage != "building" else 12, c["Id"])
    except Exception:  # noqa: BLE001
        logs = []
    return {
        "stage": stage,
        "version": labels.get(LABEL_VERSION),
        "commit": labels.get(LABEL_COMMIT),
        "image": labels.get(LABEL_TARGET_IMAGE),
        "then": labels.get(LABEL_THEN),
        "method": labels.get(LABEL_METHOD) or "prebuilt",
        "archs": labels.get(LABEL_ARCHS),
        "started_at": state.get("StartedAt"),
        "exit_code": state.get("ExitCode"),
        "error": error,
        "log_tail": logs,
    }


async def update_info() -> dict:
    container = await find_container()
    current = await server_version(container) if container else None
    latest = await latest_release()
    job = await job_status()
    if job and job["stage"] in ("building", "built"):
        watch()
    target = latest.get("image_version")
    available = bool(
        current
        and current.get("version")
        and target
        and strata_lifecycle.version_tuple(target)
        > strata_lifecycle.version_tuple(current["version"])
    )
    return {
        "installed": container is not None,
        "container_state": container.get("State") if container else None,
        "current": current,
        "latest": latest,
        "update_available": available,
        "update_blocked": None,
        "job": job,
        "cuda_archs": settings.seppia_cuda_archs,
        "default_archs": settings.seppia_cuda_archs,
    }


async def start_build(
    *,
    version: str,
    commit: str,
    then: str,
    from_source: bool = False,
    archs: str | None = None,
    prebuilt_asset: str | None = None,
    force: bool = False,
) -> dict:
    current = await _by_role("builder")
    if current and current.get("State") == "running":
        raise StrataError("Образ Seppia уже собирается")
    if current:
        await strata_lifecycle._remove(current["Id"])
    _clear_job_error()
    cuda_archs = (archs or settings.seppia_cuda_archs or "86").strip()
    if not re.fullmatch(r"[0-9]+(?:;[0-9]+)*", cuda_archs):
        raise StrataError(f"Некорректный список CUDA-архитектур: {cuda_archs}")
    method = "source" if from_source else "prebuilt"
    image = target_image(version, from_source=from_source)
    if not force and await strata_lifecycle._image(image):
        if then != "prepare":
            await _finish(
                image, then, version=version, commit=commit, method=method, archs=cuda_archs
            )
        return {"image": image, "built": True}
    await strata_lifecycle._ensure_builder_image()
    try:
        project = strata_lifecycle._project_name(await strata_lifecycle._self())
    except StrataError:
        project = "infra"
    tag = f"v{version.lstrip('v')}"
    cuda_major = _cuda_major()
    runtime_base = _runtime_base_image(cuda_major)
    if from_source:
        devel_base = _devel_base_image(cuda_major)
        cmd = [
            "sh",
            "-c",
            BUILD_FROM_SOURCE_SCRIPT,
            tag,
            devel_base,
            runtime_base,
            cuda_archs,
            image,
            version,
            commit,
        ]
    else:
        asset = prebuilt_asset or _prebuilt_asset_name(cuda_major)
        cuda_tag = "cu134" if "cu134" in asset else "cu128"
        cmd = [
            "sh",
            "-c",
            BUILD_PREBUILT_SCRIPT,
            tag,
            asset,
            runtime_base,
            image,
            version,
            commit,
            cuda_tag,
        ]
    docker_host = os.environ.get("DOCKER_HOST", "").strip()
    body = {
        "Image": BUILDER_IMAGE,
        "Cmd": cmd,
        "Labels": {
            LABEL_ROLE: "builder",
            LABEL_VERSION: version,
            LABEL_COMMIT: commit,
            LABEL_TARGET_IMAGE: image,
            LABEL_THEN: then,
            LABEL_METHOD: method,
            LABEL_ARCHS: cuda_archs,
        },
        **(
            {
                "Env": [f"DOCKER_HOST={docker_host}"],
                "HostConfig": {"NetworkMode": f"{project}_app"},
                "NetworkingConfig": {
                    "EndpointsConfig": {
                        f"{project}_app": {},
                        f"{project}_docker_control": {},
                    }
                },
            }
            if docker_host.startswith(("tcp://", "http://"))
            else {"HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]}}
        ),
    }
    created = strata_lifecycle._ok(
        await strata_lifecycle._post(
            "/containers/create", json_body=body, name=f"{project}-seppia-builder"
        ),
        "create seppia builder",
    ).json()
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/containers/{created['Id']}/start"),
        "start seppia builder",
        204,
        304,
    )
    logger.info(
        "seppia_image_build_started",
        version=version,
        method=method,
        archs=cuda_archs,
        then=then,
    )
    watch()
    return {"image": image, "built": False}


async def _prune_old_images(keep: str | None = None) -> list[str]:
    container = await find_container()
    return await strata_lifecycle.prune_repo_images(
        IMAGE_REPO, keep_image=keep, active_container=container, version_label=LABEL_VERSION
    )


async def _finish(
    image: str,
    then: str,
    *,
    version: str | None = None,
    commit: str | None = None,
    method: str | None = None,
    archs: str | None = None,
) -> None:
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/images/{image}/tag", repo=IMAGE_REPO, tag=CURRENT_TAG),
        "tag seppia",
        201,
        200,
    )
    if await find_container() is None:
        await create_server(
            f"{IMAGE_REPO}:{CURRENT_TAG}",
            version=version,
            commit=commit,
            method=method,
            archs=archs,
        )
    else:
        await recreate_server(
            image=f"{IMAGE_REPO}:{CURRENT_TAG}",
            version=version,
            commit=commit,
            method=method,
            archs=archs,
        )
    builder = await _by_role("builder")
    if builder:
        await strata_lifecycle._remove(builder["Id"])
    await _prune_old_images(image)
    await strata_lifecycle.prune_build_artifacts(prune_regular_cache=True)
    _clear_job_error()
    logger.info("seppia_image_applied", image=image, then=then)


async def advance_job() -> dict | None:
    job = await job_status()
    if not job or job["stage"] != "built":
        return job
    if job["then"] == "prepare":
        builder = await _by_role("builder")
        if builder:
            await strata_lifecycle._remove(builder["Id"])
        await strata_lifecycle.prune_build_artifacts(prune_regular_cache=True)
        return None
    try:
        got = _redis().set(_APPLY_LOCK_KEY, "1", nx=True, ex=900)
    except Exception:  # noqa: BLE001
        got = True
    if not got:
        return job
    try:
        await _finish(
            job["image"],
            job["then"] or "apply",
            version=job.get("version"),
            commit=job.get("commit"),
            method=job.get("method"),
            archs=job.get("archs"),
        )
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)[:400]
        logger.warning("seppia_apply_failed", image=job["image"], error=msg)
        try:
            _redis().set(_JOB_ERROR_KEY, msg)
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            _redis().delete(_APPLY_LOCK_KEY)
        except Exception:  # noqa: BLE001
            pass
    return await job_status()


async def retry_apply() -> dict | None:
    _clear_job_error()
    return await advance_job()


async def dismiss_job() -> None:
    c = await _by_role("builder")
    if c and c.get("State") == "running":
        await strata_lifecycle._post(f"/containers/{c['Id']}/stop", t="5")
    if c:
        await strata_lifecycle._remove(c["Id"])
    _clear_job_error()
    await strata_lifecycle.prune_build_artifacts(prune_regular_cache=True)


_watcher: asyncio.Task | None = None


def watch() -> None:
    global _watcher
    if _watcher and not _watcher.done():
        return

    async def _loop() -> None:
        while True:
            try:
                job = await job_status()
                if not job or job["stage"] != "building":
                    await advance_job()
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("seppia_build_watch_failed", error=str(exc)[:200])
            await asyncio.sleep(10)

    try:
        _watcher = asyncio.get_running_loop().create_task(_loop())
    except RuntimeError:
        _watcher = None


async def resume() -> None:
    try:
        if await _by_role("builder"):
            watch()
        else:
            await _prune_old_images()
    except Exception as exc:  # noqa: BLE001
        logger.warning("seppia_build_resume_failed", error=str(exc)[:200])


async def install_server(*, from_source: bool = False, archs: str | None = None) -> dict:
    if await find_container():
        raise StrataError("Seppia уже установлена")
    if not from_source:
        existing = await strata_lifecycle._image(f"{IMAGE_REPO}:{CURRENT_TAG}")
        if existing:
            await create_server(f"{IMAGE_REPO}:{CURRENT_TAG}")
            return {"built": True}
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    target = latest.get("image_version")
    if not target:
        raise StrataError("Не удалось определить последний релиз Seppia")
    use_source = from_source or latest.get("install_method") != "prebuilt"
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="create",
        from_source=use_source,
        archs=archs,
        prebuilt_asset=latest.get("prebuilt_asset"),
    )


async def start_update(
    *, from_source: bool = False, archs: str | None = None, force: bool = False
) -> dict:
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    container = await find_container()
    if container is None:
        raise StrataError(NOT_INSTALLED)
    target = latest.get("image_version")
    if not target:
        raise StrataError("Не удалось определить последний релиз Seppia")
    current = await server_version(container)
    if (
        not force
        and not from_source
        and current
        and current.get("version")
        and strata_lifecycle.version_tuple(current["version"])
        >= strata_lifecycle.version_tuple(target)
    ):
        raise StrataError(f"Уже установлена последняя версия Seppia {current['version']}")
    use_source = from_source or latest.get("install_method") != "prebuilt"
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="apply",
        from_source=use_source,
        archs=archs,
        prebuilt_asset=latest.get("prebuilt_asset"),
        force=force or from_source,
    )


async def create_server(
    image: str,
    *,
    version: str | None = None,
    commit: str | None = None,
    method: str | None = None,
    archs: str | None = None,
) -> None:
    me = await strata_lifecycle._self()
    project = strata_lifecycle._project_name(me)
    mounts = me.get("Mounts") or []
    volume = next(
        (
            m.get("Name")
            for m in mounts
            if m.get("Destination") == settings.strata_data_dir and m.get("Name")
        ),
        None,
    )
    if not volume:
        raise StrataError(
            f"У бэкенда нет тома Strata ({settings.strata_data_dir}). Пересоберите стек."
        )
    llamacpp_vol = next(
        (
            m.get("Name")
            for m in mounts
            if m.get("Destination") == "/llamacpp-models" and m.get("Name")
        ),
        None,
    )
    nets = list(((me.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    network = next((n for n in nets if n.endswith("_app")), nets[0] if nets else None)
    name = f"{project}-seppia-1"
    labels = {
        "com.docker.compose.project": project,
        "com.docker.compose.service": settings.seppia_service_name,
        "com.docker.compose.container-number": "1",
        "com.docker.compose.oneoff": "False",
        LABEL_ROLE: "server",
    }
    if version:
        labels[LABEL_VERSION] = version
    if commit:
        labels[LABEL_COMMIT] = commit
    if method:
        labels[LABEL_METHOD] = method
    if archs:
        labels[LABEL_ARCHS] = archs
    key = settings.strata_api_key or ""
    bind = settings.strata_bind if key else "127.0.0.1"
    env = [
        "NVIDIA_VISIBLE_DEVICES=all",
        "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
        "PORT=8080",
        f"API_KEY={key}",
    ]
    extra_bind = strata_lifecycle._extra_bind_from_self(me)
    binds = [f"{volume}:/data"]
    if extra_bind:
        binds.append(extra_bind)
    if llamacpp_vol:
        binds.append(f"{llamacpp_vol}:/llamacpp-models:ro")
    host = {
        "Binds": binds,
        "Runtime": "nvidia",
        "Ulimits": [{"Name": "memlock", "Soft": -1, "Hard": -1}],
        "ShmSize": SHM_BYTES,
        "PortBindings": {
            "8080/tcp": [{"HostIp": bind, "HostPort": str(settings.seppia_host_port)}]
        },
        "ExtraHosts": ["host-gateway:host-gateway"],
        "RestartPolicy": {"Name": "no"},
        **({"NetworkMode": network} if network else {}),
    }
    spec = {
        "Image": image,
        "Env": env,
        "Labels": labels,
        "ExposedPorts": {"8080/tcp": {}},
        "Entrypoint": ["/bin/sh", "-c"],
        "Cmd": [SEPPIA_ENTRYPOINT_SCRIPT],
        "StopTimeout": STOP_TIMEOUT_S,
        "HostConfig": strata_lifecycle._memory(host, strata_lifecycle.wanted_memory_bytes()),
        "NetworkingConfig": {
            "EndpointsConfig": {network: {"Aliases": [settings.seppia_service_name, name]}}
            if network
            else {}
        },
    }
    strata_lifecycle._ok(
        await strata_lifecycle._post("/containers/create", json_body=spec, name=name),
        "create seppia server",
    )
    logger.info("seppia_server_created", image=image, name=name, volume=volume)


async def recreate_server(
    *,
    image: str | None = None,
    memory=_UNSET,
    start: bool | None = None,
    version: str | None = None,
    commit: str | None = None,
    method: str | None = None,
    archs: str | None = None,
) -> None:
    c = await find_container()
    if c is None:
        raise StrataError(NOT_INSTALLED)
    info = await strata_lifecycle._inspect(c["Id"])
    was_running = bool((info.get("State") or {}).get("Running"))
    run = was_running if start is None else start
    if was_running:
        await stop_server()
    target = image or (info.get("Config") or {}).get("Image") or f"{IMAGE_REPO}:{CURRENT_TAG}"
    old_labels = (info.get("Config") or {}).get("Labels") or {}
    old_name = info["Name"].lstrip("/")
    retired = f"{old_name}-retired-{int(time.time())}"
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/containers/{c['Id']}/rename", name=retired),
        "rename seppia",
        204,
    )
    try:
        await create_server(
            target,
            version=version or old_labels.get(LABEL_VERSION),
            commit=commit or old_labels.get(LABEL_COMMIT),
            method=method or old_labels.get(LABEL_METHOD),
            archs=archs or old_labels.get(LABEL_ARCHS),
        )
        if run:
            await start_server()
    except Exception:
        new_c = await find_container()
        if new_c and new_c["Id"] != c["Id"]:
            await strata_lifecycle._remove(new_c["Id"])
        await strata_lifecycle._post(f"/containers/{c['Id']}/rename", name=old_name)
        if was_running:
            await start_server()
        raise
    await strata_lifecycle._remove(c["Id"])


async def start_server() -> None:
    from app.ai.providers import maya_lifecycle

    c = await find_container()
    if c is None:
        raise StrataError(NOT_INSTALLED)
    # Strata, Project Maya, and Seppia share GPU 0 and published LAN port (8090).
    sc = await strata_manager._find_container()
    if sc and sc.get("State") == "running":
        await strata_manager._container_action("stop", timeout=60)
    await maya_lifecycle.stop_server()
    async with strata_manager._docker() as client:
        r = await client.post(f"/containers/{c['Id']}/start", timeout=30.0)
        if r.status_code not in (204, 304):
            raise StrataError(f"docker start seppia: HTTP {r.status_code} {r.text[:200]}")


async def stop_server() -> None:
    c = await find_container()
    if c and c.get("State") == "running":
        async with strata_manager._docker() as client:
            r = await client.post(f"/containers/{c['Id']}/stop", params={"t": "60"}, timeout=70.0)
            if r.status_code not in (204, 304):
                raise StrataError(f"docker stop seppia: HTTP {r.status_code} {r.text[:200]}")


async def restart_server() -> None:
    c = await find_container()
    if c is None:
        raise StrataError(NOT_INSTALLED)
    async with strata_manager._docker() as client:
        r = await client.post(f"/containers/{c['Id']}/restart", params={"t": "60"}, timeout=70.0)
        if r.status_code not in (204, 304):
            raise StrataError(f"docker restart seppia: HTTP {r.status_code} {r.text[:200]}")


async def run_installer(vid: str, env_file: str) -> None:
    server = await find_container()
    if server is None:
        raise StrataError(NOT_INSTALLED)
    old = await _by_role("installer")
    if old:
        if old.get("State") == "running":
            raise StrataError("Скачивание модели Seppia уже идёт")
        await strata_lifecycle._remove(old["Id"])
    info = await strata_lifecycle._inspect(server["Id"])
    cfg = info.get("Config") or {}
    hc = info.get("HostConfig") or {}
    nets = list(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    name = info["Name"].lstrip("/").rsplit("-", 1)[0] + "-installer"
    try:
        extra_bind = strata_lifecycle._extra_bind_from_self(await strata_lifecycle._self())
    except StrataError:
        extra_bind = strata_lifecycle._extra_bind_from_self(None)
    installer_host = strata_lifecycle._ensure_extra_bind(
        {
            "Binds": hc.get("Binds"),
            "Mounts": hc.get("Mounts"),
            "NetworkMode": nets[0] if nets else "bridge",
        },
        extra_bind,
    )
    env_list = [f"AIW_ENV_FILE={env_file}"]
    hf_tok = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    if not hf_tok:
        try:
            from app.utils.redis_client import get_sync_redis

            raw_tok = get_sync_redis().get("local_models:hf_token")
            if raw_tok:
                hf_tok = raw_tok.decode() if isinstance(raw_tok, bytes) else str(raw_tok)
        except Exception:  # noqa: BLE001
            pass
    if hf_tok:
        env_list.append(f"HF_TOKEN={hf_tok}")
    spec = {
        "Image": cfg.get("Image"),
        "Env": env_list,
        "Labels": {LABEL_ROLE: "installer", LABEL_VARIANT: vid},
        "Entrypoint": ["/bin/sh", "-c"],
        "Cmd": [SEPPIA_ENTRYPOINT_SCRIPT],
        "HostConfig": installer_host,
    }
    created = strata_lifecycle._ok(
        await strata_lifecycle._post("/containers/create", json_body=spec, name=name),
        "create seppia installer",
    ).json()
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/containers/{created['Id']}/start"),
        "start seppia installer",
        204,
        304,
    )


_TARGET_FILE_RE = re.compile(r"(?:^|\s)-o\s+(/data/\S+|/mnt/scratch-nvme/\S+)")
_TOTAL_GB_RE = re.compile(r"The model is\s+([0-9]+(?:\.[0-9]+)?)\s+GB", re.IGNORECASE)
_FILE_PROGRESS_RE = re.compile(
    r"^\s*(\S+?):\s+([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*GB\s*\((\d+)%\)"
)


def _parse_seppia_installer_log(lines: list[str]) -> dict[str, Any]:
    target_files: list[str] = []
    seen_targets: set[str] = set()
    total_gb: float | None = None
    files_progress: dict[str, tuple[float, float, int]] = {}
    last_file_pct: float | None = None
    substage = "downloading"

    for line in lines:
        for m in _TARGET_FILE_RE.finditer(line):
            raw = m.group(1).rstrip("\"'")
            if raw and raw not in seen_targets:
                seen_targets.add(raw)
                target_files.append(raw)
        if m_total := _TOTAL_GB_RE.search(line):
            total_gb = float(m_total.group(1))
        if m_prog := _FILE_PROGRESS_RE.match(line):
            fname = m_prog.group(1)
            done = float(m_prog.group(2))
            tot = float(m_prog.group(3))
            pct = int(m_prog.group(4))
            files_progress[fname] = (done, tot, pct)
            last_file_pct = float(pct)
            substage = "downloading"
        elif re.search(r"verifying\s+sha256", line, re.IGNORECASE):
            substage = "verifying"
        elif re.search(r"config saved", line, re.IGNORECASE):
            substage = "configuring"

    parsed_downloaded_gb = (
        round(sum(v[0] for v in files_progress.values()), 1) if files_progress else None
    )
    parsed_total_gb = (
        round(sum(v[1] for v in files_progress.values()), 1) if files_progress else None
    )
    return {
        "target_files": target_files,
        "total_gb": total_gb,
        "parsed_downloaded_gb": parsed_downloaded_gb,
        "parsed_total_gb": parsed_total_gb,
        "last_file_pct": last_file_pct,
        "substage": substage,
    }


def _measure_target_files_gb(target_files: list[str]) -> float | None:
    total = 0
    seen: set[Path] = set()
    for raw in target_files:
        bp = strata_manager._container_to_backend_path(raw)
        if bp is None:
            continue
        rp = bp.resolve(strict=False)
        if rp in seen:
            continue
        seen.add(rp)
        part = bp.with_name(bp.name + ".part")
        if bp.is_file():
            try:
                total += os.path.getsize(bp)
            except OSError:
                pass
        elif part.is_file():
            try:
                total += os.path.getsize(part)
            except OSError:
                pass
    if total <= 0:
        return None
    return round(total / 1e9, 1)


async def installer_status() -> dict | None:
    c = await _by_role("installer")
    if not c:
        return None
    vid = (c.get("Labels") or {}).get(LABEL_VARIANT)
    info = await strata_lifecycle._inspect(c["Id"])
    state = info.get("State") or {}
    if state.get("Running"):
        stage = "downloading"
    elif state.get("ExitCode") == 0 and vid in strata_manager.installed_quants():
        try:
            sv = await server_version()
            ver = (sv or {}).get("version")
            if ver and vid:
                strata_manager.mark_model_files_refreshed(
                    vid, strata_manager.current_engine_revision(vid, seppia_ver=ver)
                )
        except Exception:  # noqa: BLE001
            pass
        await strata_lifecycle._remove(c["Id"])
        return None
    else:
        stage = "failed"
    try:
        raw_logs = await strata_manager.log_tail(120, c["Id"])
    except Exception:  # noqa: BLE001
        raw_logs = []
    tail_limit = 14 if stage == "downloading" else 30
    logs = raw_logs[-tail_limit:]
    if stage == "failed" and state.get("ExitCode") == 0:
        logs = [
            *logs,
            "[seppia] ERROR: installer exited 0, but downloaded model files failed completeness verification on disk",
        ]
    parsed = _parse_seppia_installer_log(raw_logs)

    size_gb = _measure_target_files_gb(parsed["target_files"])
    if size_gb is None and vid in strata_manager.QUANTS:
        size_gb = strata_manager._size_on_disk_gb(vid, include_shared=False)
    if size_gb is None:
        size_gb = parsed["parsed_downloaded_gb"]

    need_gb = (
        (strata_manager.disk_need_gb(vid) if vid in strata_manager.QUANTS else None)
        or parsed["total_gb"]
        or parsed["parsed_total_gb"]
    )
    metrics = (
        strata_manager.installer_progress_metrics(
            size_gb, need_gb, state.get("StartedAt"), sample_key=f"seppia:{c['Id']}"
        )
        if stage == "downloading"
        else {"progress_pct": None, "speed_mb_s": None, "eta_s": None}
    )
    if (
        stage == "downloading"
        and metrics["progress_pct"] is None
        and parsed["last_file_pct"] is not None
    ):
        metrics["progress_pct"] = float(parsed["last_file_pct"])
    substage = parsed["substage"] if stage == "downloading" else None
    if stage == "downloading" and substage in ("verifying", "configuring"):
        metrics["speed_mb_s"] = None
        metrics["eta_s"] = None
    return {
        "variant": vid,
        "engine": "seppia",
        "stage": stage,
        "substage": substage,
        "exit_code": state.get("ExitCode"),
        "size_on_disk_gb": size_gb,
        "disk_need_gb": need_gb,
        **metrics,
        "log_tail": logs,
    }


async def installer_variant() -> str | None:
    try:
        c = await _by_role("installer")
    except Exception:  # noqa: BLE001
        return None
    if not c or c.get("State") != "running":
        return None
    return (c.get("Labels") or {}).get(LABEL_VARIANT)


async def stop_installer() -> None:
    c = await _by_role("installer")
    if not c:
        return
    if c.get("State") == "running":
        await strata_lifecycle._post(f"/containers/{c['Id']}/stop", t="10")
    await strata_lifecycle._remove(c["Id"])


async def uninstall(*, wipe_models: bool) -> dict:
    for role in ("installer", "builder"):
        c = await _by_role(role)
        if c:
            await strata_lifecycle._remove(c["Id"])
    server = await find_container()
    if server:
        if server.get("State") == "running":
            await stop_server()
        await strata_lifecycle._remove(server["Id"])
    if gpu_runtime.strata_engine() == "seppia":
        gpu_runtime.set_strata_engine("strata")
        gpu_runtime.set_owner(gpu_runtime.OLLAMA)
    removed_images = []
    filters = json.dumps({"reference": [IMAGE_REPO]})
    r = await strata_lifecycle._get("/images/json", filters=filters)
    for img in r.json() if r.status_code == 200 else []:
        d = await strata_lifecycle._delete(f"/images/{img['Id']}", force="true")
        if d.status_code == 200:
            removed_images += img.get("RepoTags") or [img["Id"][:19]]
    await strata_lifecycle.prune_build_artifacts(prune_regular_cache=True)
    freed = 0.0
    if wipe_models:
        # Remove only Seppia-specific configs, qcache, kv-disk, and Seppia-only models dir.
        # Shared GGUFs in /data/Strata-data/models/ owned by Strata/Maya are never touched.
        for seppia_dir in (
            strata_manager.data_dir() / "seppia",
            strata_manager.extra_root() / "seppia",
            strata_manager.data_dir() / "Strata-data" / "models" / "seppia",
            strata_manager.extra_root() / "Strata-data" / "models" / "seppia",
        ):
            if seppia_dir.is_dir():
                freed += strata_manager._dir_size_gb(seppia_dir) or 0.0
                try:
                    shutil.rmtree(seppia_dir)
                except PermissionError as exc:
                    raise StrataError(f"Нет прав на удаление {seppia_dir}") from exc
                except OSError:
                    pass
    logger.info(
        "seppia_uninstalled", images=removed_images, wipe_models=wipe_models, freed_gb=freed
    )
    return {"removed_images": removed_images, "freed_gb": round(freed, 1)}
