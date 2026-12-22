"""Project Maya container lifecycle: build from release, update, uninstall, side downloads.

Project Maya (https://github.com/mw00/project-maya) is a fork of Strata adding
engines for DeepSeek-V4.1-Flash (maya-ds4), GLM-5.3-Flash (maya) and
MiniMax-M3.1-Flash (maya-mm3). It shares the ``strata_data`` volume with Strata:
- ``/data/Strata-data/models/`` — shared weights (no duplicate downloads);
- ``/data/maya/configs/`` and ``/data/maya/packs/`` — Maya-specific configs/packs.

Maya and Strata are mutually exclusive on the GPU (and with GPU-Ollama). Only
one GPU engine container runs at a time.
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

REPO = "mw00/project-maya"
IMAGE_REPO = "ai-workspace/project-maya"
CURRENT_TAG = "current"
BUILDER_IMAGE = "docker:29-cli"

LABEL_ROLE = "aiw.maya.role"  # server | builder | installer
LABEL_VERSION = "aiw.maya.version"
LABEL_COMMIT = "aiw.maya.commit"
LABEL_TARGET_IMAGE = "aiw.maya.target_image"
LABEL_THEN = "aiw.maya.then"  # apply | create | prepare
LABEL_ARCHS = "aiw.maya.archs"
LABEL_VARIANT = "aiw.maya.variant"

_RELEASE_KEY = "maya:latest_release"
_RELEASE_TTL_S = 6 * 3600
_RELEASE_ERROR_TTL_S = 1800
_JOB_ERROR_KEY = "maya:job_error"
_APPLY_LOCK_KEY = "maya:apply_lock"
_UNSET = object()

SHM_BYTES = 2 * 1024**3
STOP_TIMEOUT_S = 120

NOT_INSTALLED = (
    "Project Maya не установлена: контейнера нет. Установите её на вкладке «Движки» "
    "в «Модели → Провайдеры»."
)


def _ensure_curl_in_dockerfile(txt: str) -> str:
    """Ensure curl is installed in the final runtime stage of a Maya Dockerfile."""
    matches = list(re.finditer(r"(?im)^FROM\s+", txt))
    start = matches[-1].start() if matches else 0
    final_stage = txt[start:]
    if "curl" in final_stage:
        return txt
    install_line = (
        "RUN apt-get update && apt-get install -y --no-install-recommends curl "
        "&& rm -rf /var/lib/apt/lists/*\n"
    )
    m = re.search(r"(?im)^(?:ENTRYPOINT|CMD|USER)\b", final_stage)
    if m:
        pos = start + m.start()
        return txt[:pos] + install_line + txt[pos:]
    if txt and not txt.endswith("\n"):
        txt += "\n"
    return txt + install_line


def _patch_maya_dockerfile_text(txt: str, extras: list[str] | None = None) -> str:
    """Patch Maya upstream Dockerfile text for CUDA archs, extra engines, cleanup, and curl."""
    if "-DQ4_CUDA_ARCHITECTURES" not in txt and "CMAKE_CUDA_ARCHITECTURES=" in txt:
        txt = txt.replace(
            '-DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}"',
            '-DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}" -DQ4_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}" -DNC_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}"',
        )
    if extras and "for opt in" not in txt:
        ex = " ".join(extras)
        txt = txt.replace(
            'for t in maya maya-ds4 maya-mm3; do cmake --build /build --target "$t" -j "$jobs" || exit 1; done;',
            'for t in maya maya-ds4 maya-mm3; do cmake --build /build --target "$t" -j "$jobs" || exit 1; done; '
            f'for opt in {ex}; do cmake --build /build --target "$opt" -j "$jobs" || true; done;',
        )
        txt = txt.replace(
            'for t in maya maya-ds4 maya-mm3; do cp "/build/$t" "/out/bin/$t" || exit 1; done',
            'for t in maya maya-ds4 maya-mm3; do cp "/build/$t" "/out/bin/$t" || exit 1; done && '
            f'for opt in {ex}; do [ -f "/build/$opt" ] && cp "/build/$opt" "/out/bin/$opt" || true; done',
        )
    arch_line = "sed -n 's/^CMAKE_CUDA_ARCHITECTURES:[A-Z]*=//p' /build/CMakeCache.txt > /out/cuda-architectures.txt"
    if arch_line in txt and "rm -rf /build" not in txt:
        txt = txt.replace(arch_line, arch_line + " && rm -rf /build /llama.cpp/build")
    return _ensure_curl_in_dockerfile(txt)


# Build Project Maya from a release tag using its official docker/build.sh.
# DOCKER_BUILDKIT=1 enables the Dockerfile's ccache cache mount so rebuilds on
# new releases recompile only changed kernels. Optional CUDA engines (maya-hy4,
# maya-ik2, maya-ling) are also compiled when present in CMakeLists.txt.
# $0 release tag (vX.Y.Z), $1 cuda major (13|12), $2 cuda archs (e.g. "86"), $3 target image
BUILD_FROM_RELEASE = (
    "set -e; trap 'rm -rf /src' EXIT; "
    "apk add --no-cache bash git python3 tar coreutils >/dev/null; "
    'git clone -q --depth 1 --branch "$0" https://github.com/' + REPO + " /src; "
    "python3 - <<'PY'\n"
    "# Auto-discovers optional engines (maya-hy4, maya-ik2, maya-ling, maya-qwen4moe, maya-nemochonk, ...)\n"
    "import pathlib, re\n"
    "df = pathlib.Path('/src/docker/Dockerfile')\n"
    "cm = pathlib.Path('/src/CMakeLists.txt')\n"
    "if df.is_file() and cm.is_file():\n"
    "    txt = df.read_text(encoding='utf-8')\n"
    "    cmake_texts = [cm.read_text(encoding='utf-8', errors='ignore')]\n"
    "    cmake_dir = pathlib.Path('/src/cmake')\n"
    "    if cmake_dir.is_dir():\n"
    "        for p in sorted(cmake_dir.glob('*.cmake')):\n"
    "            if p.name == 'metal_backend.cmake':\n"
    "                continue\n"
    "            cmake_texts.append(p.read_text(encoding='utf-8', errors='ignore'))\n"
    "    core = {'maya', 'maya-ds4', 'maya-mm3'}\n"
    "    extras = []\n"
    "    for src_txt in cmake_texts:\n"
    "        for name in re.findall(r'add_executable\\(\\s*(maya-[A-Za-z0-9_-]+)', src_txt):\n"
    "            if name in core or name.startswith('maya-metal') or name in extras:\n"
    "                continue\n"
    "            extras.append(name)\n"
    "    if '-DQ4_CUDA_ARCHITECTURES' not in txt and 'CMAKE_CUDA_ARCHITECTURES=' in txt:\n"
    "        txt = txt.replace(\n"
    "            '-DCMAKE_CUDA_ARCHITECTURES=\"${CUDA_ARCHITECTURES}\"',\n"
    '            \'-DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}" -DQ4_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}" -DNC_CUDA_ARCHITECTURES="${CUDA_ARCHITECTURES}"\',\n'
    "        )\n"
    "    if extras and 'for opt in' not in txt:\n"
    "        ex = ' '.join(extras)\n"
    "        txt = txt.replace(\n"
    '            \'for t in maya maya-ds4 maya-mm3; do cmake --build /build --target "$t" -j "$jobs" || exit 1; done;\',\n'
    '            \'for t in maya maya-ds4 maya-mm3; do cmake --build /build --target "$t" -j "$jobs" || exit 1; done; \'\n'
    '            f\'for opt in {ex}; do cmake --build /build --target "$opt" -j "$jobs" || true; done;\'\n'
    "        )\n"
    "        txt = txt.replace(\n"
    '            \'for t in maya maya-ds4 maya-mm3; do cp "/build/$t" "/out/bin/$t" || exit 1; done\',\n'
    '            \'for t in maya maya-ds4 maya-mm3; do cp "/build/$t" "/out/bin/$t" || exit 1; done && \'\n'
    '            f\'for opt in {ex}; do [ -f "/build/$opt" ] && cp "/build/$opt" "/out/bin/$opt" || true; done\'\n'
    "        )\n"
    "    arch_line = 'sed -n \\'s/^CMAKE_CUDA_ARCHITECTURES:[A-Z]*=//p\\' /build/CMakeCache.txt > /out/cuda-architectures.txt'\n"
    "    if arch_line in txt and 'rm -rf /build' not in txt:\n"
    "        txt = txt.replace(arch_line, arch_line + ' && rm -rf /build /llama.cpp/build')\n"
    "    from_matches = list(re.finditer(r'(?im)^FROM\\s+', txt))\n"
    "    stage_start = from_matches[-1].start() if from_matches else 0\n"
    "    if 'curl' not in txt[stage_start:]:\n"
    "        curl_cmd = 'RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*\\n'\n"
    "        m_ent = re.search(r'(?im)^(?:ENTRYPOINT|CMD|USER)\\b', txt[stage_start:])\n"
    "        if m_ent:\n"
    "            pos = stage_start + m_ent.start()\n"
    "            txt = txt[:pos] + curl_cmd + txt[pos:]\n"
    "        else:\n"
    "            txt = (txt if not txt or txt.endswith('\\n') else txt + '\\n') + curl_cmd\n"
    "    df.write_text(txt, encoding='utf-8')\n"
    "PY\n"
    'v="${0#v}"; built="' + IMAGE_REPO + ':$v-cuda$1"; '
    'DOCKER_BUILDKIT=1 bash /src/docker/build.sh --ref "$0" --cuda "$1" --archs "$2" '
    "--image " + IMAGE_REPO + "; "
    'docker tag "$built" "$3"; [ "$built" = "$3" ] || docker rmi "$built" >/dev/null'
)

MAYA_ENTRYPOINT_SCRIPT = r"""gid="${STRATA_SHARED_GID:-10001}"
mkdir -p /data/Strata-data/models /data/maya/configs /data/maya/packs
chgrp "$gid" /data /data/aiw*.env /data/aiw-runtime.json 2>/dev/null || true
chmod g+rw /data/aiw*.env /data/aiw-runtime.json 2>/dev/null || true
for d in /data/maya /data/maya/configs /data/maya/packs /data/Strata-data/models; do
  chgrp -R "$gid" "$d" 2>/dev/null || true
  chmod -R g+rwX "$d" 2>/dev/null || true
  find "$d" -type d -exec chmod g+s {} + 2>/dev/null || true
done
if [ -d /mnt/scratch-nvme/strata ]; then
  mkdir -p /mnt/scratch-nvme/strata/Strata-data/models /mnt/scratch-nvme/strata/maya/packs 2>/dev/null || true
  chgrp -R "$gid" /mnt/scratch-nvme/strata 2>/dev/null || true
  chmod -R g+rwX /mnt/scratch-nvme/strata 2>/dev/null || true
  find /mnt/scratch-nvme/strata -type d -exec chmod g+s {} + 2>/dev/null || true
fi
umask 002
# Optimal agent & multi-turn session caching defaults (overridable via envfile):
export MAYA_GLM_SLOTS="${MAYA_GLM_SLOTS:-4}"
export MAYA_GLM_PREFIX_CUT="${MAYA_GLM_PREFIX_CUT:-1}"
export MAYA_GLM_ROLE_STOP="${MAYA_GLM_ROLE_STOP:-1}"
export MAYA_DS4_SLOT_KEEP="${MAYA_DS4_SLOT_KEEP:-1}"
export IK2_CHECKPOINTS="${IK2_CHECKPOINTS:-2048}"
export IK2_SESSION_CACHE_GB="${IK2_SESSION_CACHE_GB:-4}"
envfile="${AIW_ENV_FILE:-/data/aiw.env}"
set -a
[ -f "$envfile" ] && . "$envfile"
set +a
[ -f "$envfile" ] && sed -i '/^REINSTALL=/d' "$envfile"
PY=/opt/maya/.venv/bin/python
SETUP_ID="${SETUP_ID:-${MODEL:-glm-maya-xs}}"
FAMILY="${FAMILY:-glm53_flash}"
CONTEXT="${CONTEXT:-65536}"
VISION="${VISION:-yes}"
PARALLEL="${PARALLEL:-1}"
case "$FAMILY" in
  deepseek41) MAYA_ENGINE="maya-ds4" ;;
  minimax_m31) MAYA_ENGINE="maya-mm3" ;;
  maya_hy4) MAYA_ENGINE="maya-hy4" ;;
  maya_ik2) MAYA_ENGINE="maya-ik2" ;;
  maya_ling) MAYA_ENGINE="maya-ling" ;;
  maya_qwen4) MAYA_ENGINE="maya-qwen4moe" ;;
  maya_nemochonk) MAYA_ENGINE="maya-nemochonk" ;;
  maya_qwen) MAYA_ENGINE="maya" ;;
  *) MAYA_ENGINE="maya" ;;
esac
cfg="/data/maya/configs/maya-$(printf '%s' "$SETUP_ID" | tr 'A-Z' 'a-z').json"
if [ "${INSTALL_ONLY:-0}" = "1" ] || [ "${REFRESH_MODEL_FILES:-0}" = "1" ] || [ "${REINSTALL:-0}" = "1" ] || [ ! -f "$cfg" ]; then
  attempt=0
  max_attempts=20
  rc=1
  trap 'exit 143' TERM INT
  while [ "$attempt" -lt "$max_attempts" ]; do
    attempt=$((attempt + 1))
    "$PY" - "$SETUP_ID" "$FAMILY" "$MAYA_ENGINE" "$CONTEXT" "$VISION" "$cfg" "${DATA_DIR:-}" <<'PY'
import glob, json, os, pathlib, shutil, sys
setup_id, family, engine, context, vision, cfg_path, raw_data_dir = sys.argv[1:8]
cfg_file = pathlib.Path(cfg_path)
if not raw_data_dir and cfg_file.is_file():
    try:
        if "/mnt/scratch-nvme/strata/" in cfg_file.read_text(encoding="utf-8", errors="ignore"):
            raw_data_dir = "/mnt/scratch-nvme/strata/Strata-data"
    except OSError:
        pass
base_data = raw_data_dir or "/data/Strata-data"
models_dir = pathlib.Path(base_data) / "models"
models_dir.mkdir(parents=True, exist_ok=True)
pack_root = (
    pathlib.Path("/mnt/scratch-nvme/strata/maya/packs")
    if base_data.startswith("/mnt/scratch-nvme/")
    else pathlib.Path("/data/maya/packs")
)
pack_dir = pack_root / setup_id.lower()
pack_dir.mkdir(parents=True, exist_ok=True)
cfg_file.parent.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, "/opt/maya")
os.chdir("/opt/maya")
import maya  # type: ignore[import-not-found]

# Engines (/opt/maya/build/maya, maya-ds4, maya-mm3, optional maya-hy4/ik2/ling)
# and .venv are pre-built in this Docker image; bypass host compiler checks so
# setup runs official download, SHA-256 verification, packing, and config write.
_orig_which = shutil.which
def _fake_which(cmd, *args, **kwargs):
    if cmd in ("g++", "nvcc"):
        return f"/usr/bin/{cmd}"
    return _orig_which(cmd, *args, **kwargs)

_orig_out = maya.S.out
def _fake_out(cmd, *args, **kwargs):
    if cmd and cmd[0] in ("g++", "/usr/bin/g++"):
        return "g++ (prebuilt in Docker image) 13.3.0"
    if cmd and ("nvcc" in str(cmd[0])):
        return "Cuda compilation tools, release 13.0, V13.0.0"
    return _orig_out(cmd, *args, **kwargs)

_orig_tool_ver = getattr(maya, "tool_version", None)
def _fake_tool_ver(path, *args, **kwargs):
    if path and "nvcc" in str(path):
        return (13, 0)
    return _orig_tool_ver(path, *args, **kwargs) if _orig_tool_ver else (0, 0)

maya.shutil.which = _fake_which
if hasattr(maya.S, "find_nvcc"):
    maya.S.find_nvcc = lambda *a, **kw: ("/usr/local/cuda/bin/nvcc", (13, 0))
if hasattr(maya, "find_nvcc"):
    maya.find_nvcc = lambda *a, **kw: ("/usr/local/cuda/bin/nvcc", (13, 0))
maya.S.out = _fake_out
if hasattr(maya, "tool_version"):
    maya.tool_version = _fake_tool_ver
if hasattr(maya.S, "tool_version"):
    maya.S.tool_version = _fake_tool_ver
maya.tools_step = lambda a, packages=None: pathlib.Path("/opt/maya/third_party/llama.cpp")
built_targets = sorted(
    p.name
    for p in pathlib.Path("/opt/maya/build").glob("maya*")
    if p.is_file() and os.access(p, os.X_OK)
) or ["maya", "maya-ds4", "maya-mm3"]
maya.build_step = lambda a, pc, llama, target="maya": {
    "backend": "cuda",
    "archs": pc.get("archs", ["86"]),
    "targets": built_targets,
}
if hasattr(maya, "compile_vision"):
    maya.compile_vision = lambda *a, **kw: False

prev_cal = None
if cfg_file.is_file():
    try:
        _prev_txt = cfg_file.read_text(encoding="utf-8")
        _prev_obj = json.loads(_prev_txt)
        if isinstance(_prev_obj, dict):
            _cal = (_prev_obj.get("installer") or {}).get("speed_calibration")
            if isinstance(_cal, dict) and _cal.get("kept"):
                prev_cal = dict(_cal)
        (pathlib.Path("/opt/maya") / cfg_file.name).write_text(_prev_txt, encoding="utf-8")
    except Exception:
        pass

before = set(glob.glob("/opt/maya/*.json"))
argv = [
    "/opt/maya/maya.py",
    "--setup", "--plain", "--yes",
    "--model", setup_id,
    "--context", str(context),
    "--models-dir", str(models_dir),
    "--download-model",
    "--no-start",
]
if isinstance(prev_cal, dict) and prev_cal.get("kept"):
    _kept = str(prev_cal.get("kept") or "").strip().lower()
    argv += ["--drafting", "off" if _kept in ("none", "off", "") else "on"]
if str(vision).lower() in ("no", "off", "false", "0"):
    argv.append("--no-vision")
sys.argv = argv
rc = maya.main()
if rc:
    sys.exit(rc)
after = set(glob.glob("/opt/maya/*.json"))
created = sorted(after - before, key=lambda p: os.path.getmtime(p), reverse=True)
candidate = pathlib.Path("/opt/maya") / cfg_file.name
if candidate.is_file():
    cfg_file.write_text(candidate.read_text(encoding="utf-8"), encoding="utf-8")
elif created:
    cfg_file.write_text(pathlib.Path(created[0]).read_text(encoding="utf-8"), encoding="utf-8")
if cfg_file.is_file():
    try:
        sys.path.insert(0, "/opt/maya/tools")
        import maya_quants as _mq  # type: ignore[import-not-found]

        _c = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(prev_cal, dict) and not prev_cal.get("skipped"):
            _c.setdefault("installer", {})["speed_calibration"] = prev_cal
        _rec_s, _rec_e = _mq.model_defaults(_c)
        if not isinstance(_c.get("sampling"), dict) and isinstance(_rec_s, dict):
            _c["sampling"] = dict(_rec_s)
        if not _c.get("reasoning_effort") and _rec_e:
            _c["reasoning_effort"] = _rec_e
        if _c.get("thinking_budget") is None and hasattr(_mq, "default_thinking_budget"):
            _tb = _mq.default_thinking_budget(_c)
            if isinstance(_tb, int) and _tb > 0 and _tb != getattr(_mq, "OLD_THINK_BUDGET", 32768):
                _c["thinking_budget"] = _tb
        cfg_file.write_text(json.dumps(_c, indent=1), encoding="utf-8")
    except Exception:
        pass
PY
    rc=$?
    [ "$rc" -eq 0 ] && break
    if [ "$attempt" -lt "$max_attempts" ]; then
      echo "[aiw] download/setup interrupted (exit $rc); auto-resuming in 15s (attempt $((attempt + 1))/$max_attempts)..."
      sleep 15
    fi
  done
  [ "$rc" -ne 0 ] && exit "$rc"
  [ "${INSTALL_ONLY:-0}" = "1" ] && exit 0
fi
"$PY" - "$cfg" "$FAMILY" "$SETUP_ID" <<'PY'
import json, pathlib, sys
cfg = pathlib.Path(sys.argv[1])
family = sys.argv[2] if len(sys.argv) > 2 else ""
setup_id = (sys.argv[3] if len(sys.argv) > 3 else "").lower()
rt = pathlib.Path("/data/aiw-runtime.json")
if cfg.exists():
    c = json.loads(cfg.read_text(encoding="utf-8"))
    if rt.exists():
        body = json.loads(rt.read_text(encoding="utf-8"))
        tag_entry = (body.get("maya_by_tag") or {}).get(setup_id) or {}
        keys = tag_entry.get("config_keys") or body.get("maya_config_keys") or body.get("config_keys") or {}
        flag_args = tag_entry.get("config_args") or {}
        for k, v in keys.items():
            if k in ("parallel", "env_to_user", "effort_position", "anthropic_thinking", "slot_cache_mib", "conversation_cache_gb", "effort", "qwen4_mtp_mode", "loop_direct_t1"):
                continue
            if v is None:
                c.pop(k, None)
            else:
                c[k] = v
        if "thinking_budget" in keys and keys["thinking_budget"] is not None and isinstance(c.get("installer"), dict):
            c["installer"]["thinking_budget_set"] = True
        if isinstance(flag_args, dict) and flag_args:
            argv = [str(a) for a in (c.get("args") or [])]
            for flag, value in flag_args.items():
                while flag in argv:
                    i = argv.index(flag)
                    has_val = i + 1 < len(argv) and not str(argv[i + 1]).startswith("--")
                    del argv[i : i + (2 if has_val else 1)]
                if value is True:
                    argv.append(flag)
                elif value not in (None, False):
                    argv += [flag, str(value)]
            c["args"] = argv
    args = [str(a) for a in (c.get("args") or [])]
    # GLM-5.3-Flash: ensure --kv-streaming on for fast long-context prefill on <=24 GB GPUs
    if family == "glm53_flash" and "--kv-streaming" not in args:
        args += ["--kv-streaming", "on"]
        c["args"] = args
    # NemoChonk: guarantee GPU vision VRAM headroom (~800 MiB VisGpuArena + CUDA graphs)
    # so on-demand GPU vision never OOMs and falls back to 10-minute CPU encoding.
    if family == "maya_nemochonk" and "--mmproj" in args and "--vision-cpu" not in args:
        if "--reserve-gb" not in args:
            args += ["--reserve-gb", "2.5"]
            c["args"] = args
        if isinstance(c.get("env"), dict):
            c["env"].pop("MAYA_NC_VISION_CPU", None)
    cfg.write_text(json.dumps(c, indent=1), encoding="utf-8")
PY
unset MAYA_NC_VISION_CPU
unset REINSTALL REFRESH_MODEL_FILES INSTALL_ONLY AIW_ENV_FILE DATA_DIR
set -- "$PY" /opt/maya/serve/server.py --engine maya --config "$cfg" --host 0.0.0.0 --port "${PORT:-8080}"
[ -n "${API_KEY:-}" ] && set -- "$@" --api-key "$API_KEY"
exec "$@"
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
    filters = json.dumps({"label": [f"com.docker.compose.service={settings.maya_service_name}"]})
    async with strata_manager._docker() as client:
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
    image = container.get("Image") or ""
    if not version and ":" in image:
        tag = image.rsplit(":", 1)[1]
        if tag != CURRENT_TAG:
            version = tag.split("-", 1)[0]
    return {
        "version": version,
        "commit": commit,
        "image": image,
        "image_id": image_id,
        "created": (info or {}).get("Created"),
    }


async def latest_release(*, force: bool = False) -> dict:
    """Newest Project Maya release on GitHub (cached for 6 hours)."""
    if not force:
        try:
            raw = _redis().get(_RELEASE_KEY)
            if raw:
                return json.loads(raw)
        except Exception:  # noqa: BLE001
            pass
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-workspace-maya"}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            r = await client.get(f"https://api.github.com/repos/{REPO}/releases/latest")
            r.raise_for_status()
            rel = r.json()
            tag = rel["tag_name"]
            c = await client.get(f"https://api.github.com/repos/{REPO}/commits/{tag}")
            c.raise_for_status()
            version = tag.lstrip("v")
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
                "install_method": "build",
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


def _cuda_major() -> str:
    m = re.search(r"(\d+)", settings.strata_image_flavor or "cuda13")
    return m.group(1) if m and m.group(1) in ("12", "13") else "13"


def target_image(version: str) -> str:
    return f"{IMAGE_REPO}:{version}"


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
        "method": "build",
        "archs": labels.get(LABEL_ARCHS),
        "started_at": state.get("StartedAt"),
        "exit_code": state.get("ExitCode"),
        "error": error,
        "log_tail": logs,
    }


_MISSING_ENGINES_KEY_PREFIX = "maya:missing_engines:"
_MISSING_ENGINES_PROBE_CODE = (
    "import json, pathlib, re\n"
    "cmake_texts = []\n"
    "cm = pathlib.Path('/opt/maya/CMakeLists.txt')\n"
    "if cm.is_file():\n"
    "    cmake_texts.append(cm.read_text(encoding='utf-8', errors='ignore'))\n"
    "cdir = pathlib.Path('/opt/maya/cmake')\n"
    "if cdir.is_dir():\n"
    "    for p in sorted(cdir.glob('*.cmake')):\n"
    "        if p.name == 'metal_backend.cmake':\n"
    "            continue\n"
    "        cmake_texts.append(p.read_text(encoding='utf-8', errors='ignore'))\n"
    "expected = []\n"
    "for txt in cmake_texts:\n"
    "    for name in re.findall(r'add_executable\\(\\s*(maya-[A-Za-z0-9_-]+)', txt):\n"
    "        if name.startswith('maya-metal') or name == 'maya-glm-helper' or name in expected:\n"
    "            continue\n"
    "        expected.append(name)\n"
    "bdir = pathlib.Path('/opt/maya/build')\n"
    "built = {p.name for p in bdir.glob('maya*') if p.is_file()} if bdir.is_dir() else set()\n"
    "missing = [t for t in expected if t not in built]\n"
    "print(json.dumps({'missing': missing}))\n"
)


async def probe_missing_engines(container: dict | None = None) -> list[str]:
    """Return engine binaries defined in the Maya image's CMake files but absent from /opt/maya/build."""
    container = container or await find_container()
    if not container:
        return []
    image_id = container.get("ImageID") or ""
    cache_key = f"{_MISSING_ENGINES_KEY_PREFIX}{image_id}" if image_id else ""
    if cache_key:
        try:
            raw = _redis().get(cache_key)
            if raw is not None:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
        except Exception:  # noqa: BLE001
            pass
    try:
        from app.ai.providers.strata_catalog_source import _run_maya_python_json

        res = await _run_maya_python_json(_MISSING_ENGINES_PROBE_CODE)
        missing = (
            [str(x) for x in (res or {}).get("missing") or []] if isinstance(res, dict) else []
        )
    except Exception:  # noqa: BLE001
        return []
    if cache_key:
        try:
            _redis().set(cache_key, json.dumps(missing), ex=86400)
        except Exception:  # noqa: BLE001
            pass
    return missing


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
    missing = await probe_missing_engines(container) if container else []
    return {
        "installed": container is not None,
        "container_state": container.get("State") if container else None,
        "current": current,
        "latest": latest,
        "update_available": available,
        "update_blocked": None,
        "missing_engines": missing,
        "rebuild_needed": bool(missing),
        "job": job,
        "cuda_archs": settings.maya_cuda_archs,
    }


async def start_build(
    *, version: str, commit: str, then: str, archs: str | None = None, force: bool = False
) -> dict:
    current = await _by_role("builder")
    if current and current.get("State") == "running":
        raise StrataError("Образ Project Maya уже собирается")
    if current:
        await strata_lifecycle._remove(current["Id"])
    _clear_job_error()
    cuda_archs = (archs or settings.maya_cuda_archs or "86").strip()
    if not re.fullmatch(r"[0-9]+(?:;[0-9]+)*", cuda_archs):
        raise StrataError(f"Некорректный список CUDA-архитектур: {cuda_archs}")
    image = target_image(version)
    if not force and await strata_lifecycle._image(image):
        if then != "prepare":
            await _finish(image, then, version=version, commit=commit)
        return {"image": image, "built": True}
    await strata_lifecycle._ensure_builder_image()
    try:
        project = strata_lifecycle._project_name(await strata_lifecycle._self())
    except StrataError:
        project = "infra"
    tag = f"v{version.lstrip('v')}"
    cmd = ["sh", "-c", BUILD_FROM_RELEASE, tag, _cuda_major(), cuda_archs, image]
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
            LABEL_ARCHS: cuda_archs,
        },
        **(
            {
                "Env": [f"DOCKER_HOST={docker_host}"],
                # Attach both project_app (internet + DNS for apk/git/pip) and
                # project_docker_control (access to docker-socket-proxy:2375).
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
            "/containers/create", json_body=body, name=f"{project}-maya-builder"
        ),
        "create maya builder",
    ).json()
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/containers/{created['Id']}/start"),
        "start maya builder",
        204,
        304,
    )
    logger.info("maya_image_build_started", version=version, archs=cuda_archs, then=then)
    watch()
    return {"image": image, "built": False}


async def _prune_old_images(keep: str | None = None) -> list[str]:
    """Remove previous ai-workspace/project-maya:* tags while protecting the active image."""
    container = await find_container()
    return await strata_lifecycle.prune_repo_images(
        IMAGE_REPO, keep_image=keep, active_container=container, version_label=LABEL_VERSION
    )


async def _finish(
    image: str, then: str, *, version: str | None = None, commit: str | None = None
) -> None:
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/images/{image}/tag", repo=IMAGE_REPO, tag=CURRENT_TAG),
        "tag maya",
        201,
        200,
    )
    if await find_container() is None:
        await create_server(f"{IMAGE_REPO}:{CURRENT_TAG}", version=version, commit=commit)
    else:
        await recreate_server(image=f"{IMAGE_REPO}:{CURRENT_TAG}", version=version, commit=commit)
    builder = await _by_role("builder")
    if builder:
        await strata_lifecycle._remove(builder["Id"])
    await _prune_old_images(image)
    await strata_lifecycle.prune_build_artifacts(prune_regular_cache=True)
    _clear_job_error()
    logger.info("maya_image_applied", image=image, then=then)
    # Best-effort dynamic catalog refresh so newly published Maya quants appear immediately.
    try:
        from app.ai.providers import strata_catalog_source

        await strata_catalog_source.refresh_catalog_best_effort()
    except Exception as exc:  # noqa: BLE001
        logger.warning("maya_post_update_catalog_refresh_failed", error=str(exc))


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
        )
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)[:400]
        logger.warning("maya_apply_failed", image=job["image"], error=msg)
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
                logger.warning("maya_build_watch_failed", error=str(exc)[:200])
            await asyncio.sleep(20)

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
        logger.warning("maya_build_resume_failed", error=str(exc)[:200])


async def install_server(*, archs: str | None = None) -> dict:
    if await find_container():
        raise StrataError("Project Maya уже установлена")
    existing = await strata_lifecycle._image(f"{IMAGE_REPO}:{CURRENT_TAG}")
    if existing:
        await create_server(f"{IMAGE_REPO}:{CURRENT_TAG}")
        return {"built": True}
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    target = latest.get("image_version")
    if not target:
        raise StrataError("Не удалось определить последний релиз Project Maya")
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="create",
        archs=archs,
    )


async def start_update(*, archs: str | None = None, force: bool = False) -> dict:
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    container = await find_container()
    if container is None:
        raise StrataError(NOT_INSTALLED)
    target = latest.get("image_version")
    if not target:
        raise StrataError("Не удалось определить последний релиз Project Maya")
    current = await server_version(container)
    missing = await probe_missing_engines(container)
    if (
        not force
        and not missing
        and current
        and current.get("version")
        and strata_lifecycle.version_tuple(current["version"])
        >= strata_lifecycle.version_tuple(target)
    ):
        raise StrataError(f"Уже установлена последняя версия Project Maya {current['version']}")
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="apply",
        archs=archs,
        force=force or bool(missing),
    )


async def create_server(
    image: str, *, version: str | None = None, commit: str | None = None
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
    nets = list(((me.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    network = next((n for n in nets if n.endswith("_app")), nets[0] if nets else None)
    name = f"{project}-maya-1"
    labels = {
        "com.docker.compose.project": project,
        "com.docker.compose.service": settings.maya_service_name,
        "com.docker.compose.container-number": "1",
        "com.docker.compose.oneoff": "False",
        LABEL_ROLE: "server",
    }
    if version:
        labels[LABEL_VERSION] = version
    if commit:
        labels[LABEL_COMMIT] = commit
    key = settings.strata_api_key or ""
    bind = settings.strata_bind if key else "127.0.0.1"
    env = [
        "NVIDIA_VISIBLE_DEVICES=all",
        "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
        "PORT=8080",
        f"API_KEY={key}",
    ]
    extra_bind = strata_lifecycle._extra_bind_from_self(me)
    host = {
        "Binds": [f"{volume}:/data", *([extra_bind] if extra_bind else [])],
        "Runtime": "nvidia",
        "Ulimits": [{"Name": "memlock", "Soft": -1, "Hard": -1}],
        "ShmSize": SHM_BYTES,
        "PortBindings": {"8080/tcp": [{"HostIp": bind, "HostPort": str(settings.maya_host_port)}]},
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
        "Cmd": [MAYA_ENTRYPOINT_SCRIPT],
        "StopTimeout": STOP_TIMEOUT_S,
        "HostConfig": strata_lifecycle._memory(host, strata_lifecycle.wanted_memory_bytes()),
        "NetworkingConfig": {
            "EndpointsConfig": {network: {"Aliases": [settings.maya_service_name, name]}}
            if network
            else {}
        },
    }
    strata_lifecycle._ok(
        await strata_lifecycle._post("/containers/create", json_body=spec, name=name),
        "create maya server",
    )
    logger.info("maya_server_created", image=image, name=name, volume=volume)


async def recreate_server(
    *,
    image: str | None = None,
    memory=_UNSET,
    start: bool | None = None,
    version: str | None = None,
    commit: str | None = None,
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
        "rename maya",
        204,
    )
    try:
        await create_server(
            target,
            version=version or old_labels.get(LABEL_VERSION),
            commit=commit or old_labels.get(LABEL_COMMIT),
        )
        if run:
            await start_server()
    except Exception:
        # Roll back to the previous container so a failed update never leaves Maya deleted.
        new_c = await find_container()
        if new_c and new_c["Id"] != c["Id"]:
            await strata_lifecycle._remove(new_c["Id"])
        await strata_lifecycle._post(f"/containers/{c['Id']}/rename", name=old_name)
        if was_running:
            await start_server()
        raise
    await strata_lifecycle._remove(c["Id"])


async def start_server() -> None:
    from app.ai.providers import seppia_lifecycle

    c = await find_container()
    if c is None:
        raise StrataError(NOT_INSTALLED)
    # Strata, Project Maya, and Seppia share the GPU and published LAN port (8090).
    sc = await strata_manager._find_container()
    if sc and sc.get("State") == "running":
        await strata_manager._container_action("stop", timeout=60)
    await seppia_lifecycle.stop_server()
    async with strata_manager._docker() as client:
        r = await client.post(f"/containers/{c['Id']}/start", timeout=30.0)
        if r.status_code not in (204, 304):
            raise StrataError(f"docker start maya: HTTP {r.status_code} {r.text[:200]}")


async def stop_server() -> None:
    c = await find_container()
    if c and c.get("State") == "running":
        async with strata_manager._docker() as client:
            r = await client.post(f"/containers/{c['Id']}/stop", params={"t": "60"}, timeout=70.0)
            if r.status_code not in (204, 304):
                raise StrataError(f"docker stop maya: HTTP {r.status_code} {r.text[:200]}")


async def restart_server() -> None:
    c = await find_container()
    if c is None:
        raise StrataError(NOT_INSTALLED)
    async with strata_manager._docker() as client:
        r = await client.post(f"/containers/{c['Id']}/restart", params={"t": "60"}, timeout=70.0)
        if r.status_code not in (204, 304):
            raise StrataError(f"docker restart maya: HTTP {r.status_code} {r.text[:200]}")


async def run_installer(vid: str, env_file: str) -> None:
    server = await find_container()
    if server is None:
        raise StrataError(NOT_INSTALLED)
    old = await _by_role("installer")
    if old:
        if old.get("State") == "running":
            raise StrataError("Скачивание модели Project Maya уже идёт")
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
            "Runtime": hc.get("Runtime"),
            "DeviceRequests": hc.get("DeviceRequests"),
            "NetworkMode": nets[0] if nets else "bridge",
        },
        extra_bind,
    )
    spec = {
        "Image": cfg.get("Image"),
        "Env": [
            "NVIDIA_VISIBLE_DEVICES=all",
            "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
            f"AIW_ENV_FILE={env_file}",
        ],
        "Labels": {LABEL_ROLE: "installer", LABEL_VARIANT: vid},
        "Entrypoint": ["/bin/sh", "-c"],
        "Cmd": [MAYA_ENTRYPOINT_SCRIPT],
        "HostConfig": installer_host,
    }
    created = strata_lifecycle._ok(
        await strata_lifecycle._post("/containers/create", json_body=spec, name=name),
        "create maya installer",
    ).json()
    strata_lifecycle._ok(
        await strata_lifecycle._post(f"/containers/{created['Id']}/start"),
        "start maya installer",
        204,
        304,
    )


_TARGET_FILE_RE = re.compile(r"(?:^|\s)-o\s+(/data/\S+)")
_DOWNLOAD_DIR_RE = re.compile(r"^\s*(/data/\S+)\s+\(\d+")
_TOTAL_GB_RE = re.compile(r"The model is\s+([0-9]+(?:\.[0-9]+)?)\s+GB", re.IGNORECASE)
_FILE_PROGRESS_RE = re.compile(
    r"^\s*(\S+?):\s+([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*GB\s*\((\d+)%\)"
)


def _parse_maya_installer_log(lines: list[str]) -> dict[str, Any]:
    """Extract target files, destination directory, substage, and progress from Maya logs."""
    target_files: list[str] = []
    seen_targets: set[str] = set()
    download_dir: str | None = None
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
        if m_dir := _DOWNLOAD_DIR_RE.match(line):
            download_dir = m_dir.group(1)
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
        elif re.search(r"checking\s+.*sha256|verifying", line, re.IGNORECASE):
            substage = "verifying"
        elif re.search(
            r"===\s*Step\s+[6789]\b|writing\s+.*config|building\s+.*pack|saving\s+.*config",
            line,
            re.IGNORECASE,
        ):
            substage = "configuring"

    parsed_downloaded_gb = (
        round(sum(v[0] for v in files_progress.values()), 1) if files_progress else None
    )
    parsed_total_gb = (
        round(sum(v[1] for v in files_progress.values()), 1) if files_progress else None
    )
    return {
        "target_files": target_files,
        "download_dir": download_dir,
        "total_gb": total_gb,
        "parsed_downloaded_gb": parsed_downloaded_gb,
        "parsed_total_gb": parsed_total_gb,
        "last_file_pct": last_file_pct,
        "substage": substage,
    }


def _measure_maya_target_files_gb(target_files: list[str]) -> float | None:
    """Measure exact bytes on disk for curl -o target files (including active .part files)."""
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
            mv = await server_version()
            ver = (mv or {}).get("version")
            if ver and vid:
                strata_manager.mark_model_files_refreshed(
                    vid, strata_manager.current_engine_revision(vid, maya_ver=ver)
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
    parsed = _parse_maya_installer_log(raw_logs)

    size_gb = _measure_maya_target_files_gb(parsed["target_files"])
    if size_gb is None and vid in strata_manager.QUANTS:
        size_gb = strata_manager._size_on_disk_gb(vid, include_shared=False)
    if size_gb is None and parsed["download_dir"]:
        bp = strata_manager._container_to_backend_path(parsed["download_dir"])
        if (
            bp is not None
            and bp.resolve(strict=False) != strata_manager.models_dir().resolve(strict=False)
            and bp.is_dir()
        ):
            size_gb = strata_manager._dir_size_gb(bp)
    if size_gb is None:
        size_gb = parsed["parsed_downloaded_gb"]

    need_gb = (
        (strata_manager.disk_need_gb(vid) if vid in strata_manager.QUANTS else None)
        or parsed["total_gb"]
        or parsed["parsed_total_gb"]
    )
    metrics = (
        strata_manager.installer_progress_metrics(
            size_gb, need_gb, state.get("StartedAt"), sample_key=f"maya:{c['Id']}"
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
        "engine": "maya",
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
    if gpu_runtime.strata_engine() == "maya":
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
        maya_dir = strata_manager.data_dir() / "maya"
        if maya_dir.is_dir():
            freed += strata_manager._dir_size_gb(maya_dir) or 0.0
            try:
                shutil.rmtree(maya_dir)
            except PermissionError as exc:
                raise StrataError(f"Нет прав на удаление {maya_dir}") from exc
        extra_maya = strata_manager.extra_root() / "maya"
        if extra_maya.is_dir():
            freed += strata_manager._dir_size_gb(extra_maya) or 0.0
            try:
                shutil.rmtree(extra_maya)
            except OSError:
                pass
    logger.info("maya_uninstalled", images=removed_images, wipe_models=wipe_models, freed_gb=freed)
    return {"removed_images": removed_images, "freed_gb": round(freed, 1)}
