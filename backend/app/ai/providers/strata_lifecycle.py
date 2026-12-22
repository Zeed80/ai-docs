"""Strata's container lifecycle: install, update, uninstall, side downloads.

The server container (strata_manager) used to be created once by hand with
``docker compose --profile strata up``, and a new Strata release meant
editing the pinned commit in compose and rebuilding on the host. Now the
panel does it over the Docker socket:

* **Update check** — the newest GitHub release (cached for hours) against the
  version of the image the server runs (its OCI version label).
* **Download** — from 0.2.1 Strata publishes ready images
  (ghcr.io/niko1221/strata:<version>-<flavor>). A one-shot ``docker:cli``
  container pulls the release's image and tags it ``ai-workspace/strata:<version>``.
  It is a container of its own, so a backend restart does not cut the pull;
  its labels say what it fetches and what to do with the result, so the job
  survives a restart too.
* **Apply** — the server container is recreated on the new image with its
  own settings (env, ports, volume, network aliases, GPU), keeping whether it
  was running. Model files live on the volume and are not touched.
* **Install / uninstall** — the same spec from scratch (the backend's own
  compose project, network and the strata_data volume), and the reverse.
* **Side download** — another one-shot container runs ``strata install`` for a
  variant from its own env file while the server keeps serving; switching to
  it afterwards is a restart, not an hour of download.
* **Memory limit** — the RAM reserve (strata_manager.ram_plan) is the server
  container's cgroup limit; a container whose limit differs is recreated
  before it starts.

The server's command is ENTRYPOINT_SCRIPT below; infra/docker-compose.yml
carries the same text for the compose path (test_strata_lifecycle keeps them
equal).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import tarfile
import time

import httpx
import structlog

from app.ai import gpu_runtime
from app.ai.providers import strata_manager
from app.ai.providers.strata_manager import StrataError
from app.config import settings

logger = structlog.get_logger()

REPO = "Niko1221/Strata"
IMAGE_REPO = "ai-workspace/strata"
CURRENT_TAG = "current"
BUILDER_IMAGE = "docker:29-cli"

# Ready-made images, from 0.2.1 on: <version>-cuda13 needs NVIDIA driver 580+,
# <version>-cuda12 575+ (docs/DOCKER.md, "Which image for which card").
IMAGE_SOURCE = "ghcr.io/niko1221/strata"
MIN_VERSION = "0.2.1"

# The 0.2 image starts through tini + /opt/strata/entrypoint.sh (`strata launch`).
# ENTRYPOINT_SCRIPT drives that layout; an image started otherwise (0.1.x:
# ./docker-entrypoint.sh + setup.py, or whatever a later release changes to) is
# neither fetched nor applied — the server it was put on would exit at once.
SUPPORTED_ENTRYPOINT = ["/usr/bin/tini", "--", "/opt/strata/entrypoint.sh"]
SERVER_ENTRYPOINT = ["/usr/bin/tini", "--", "/bin/sh", "-c"]
# docs/DOCKER.md: --shm-size 2g --stop-timeout 120 (the engine drains, then
# releases tens of GB of pinned RAM).
SHM_BYTES = 2 * 1024**3
STOP_TIMEOUT_S = 120
OCI_VERSION_LABEL = "org.opencontainers.image.version"
UNSUPPORTED_LAYOUT = (
    "Strata {version} запускается иначе, чем ожидает панель; установленная версия остаётся"
)
TOO_OLD = "Готовые образы Strata выходят с {min}; {version} панель не ставит"
# Settings of the 0.1.x image the 0.2 entrypoint warns about and ignores.
LEGACY_ENV = ("HOST", "LOW_RAM", "RESIDENT_BUDGET_GIB", "REINSTALL", "KV_STREAMING", "CONFIG")


# The image of a release that has no published one yet, built the way Strata
# publishes its own (docker/publish.sh, since 0.2.1): fetch-engines.py checks
# the engine package against the signed feed, build.sh puts it with the
# Terminal into the runtime image, then a start check. Nothing is pushed.
# $0 release tag, $1 flavor, $2 the image name to keep.
# build.sh copies only tools/*.py while package_terminal.py also needs
# tools/<sub>/*.py since 0.2.4 (tools/dsv41/tune.py: "installer tool missing",
# live 2026-10-27; upstream published no image for 0.2.4-0.2.6). The glob is
# widened to tools/**/*.py, which still matches tools/*.py; a build.sh that
# no longer has the line is left as it is.
_TOOLS_GLOB_FIX = "s#':(glob)tools/[*].py'#':(glob)tools/**/*.py'#"
# Build a Strata runtime image from a release's signed update feed (strata-feed.json).
# Supports both v0.2.25+ (tools/docker/) and legacy (<0.2.25, docker/), and fetches
# ALL shape engines listed in the signed feed (hy4, inkling2, ling32, q4_lite, ...).
# $0 release tag (vX.Y.Z), $1 flavor (cuda13|cuda12), $2 target image
BUILD_FROM_RELEASE = (
    "set -e; trap 'rm -rf /src /tmp/strata-pkgs /tmp/strata-docker-ctx.*' EXIT; "
    "export DOCKER_BUILDKIT=1; "
    "apk add --no-cache bash git python3 tar coreutils >/dev/null; "
    'git clone -q --depth 1 --branch "$0" https://github.com/' + REPO + " /src; "
    'v="${0#v}"; '
    'ddir="/src/tools/docker"; [ -d "$ddir" ] || ddir="/src/docker"; '
    '[ -f "$ddir/build.sh" ] && sed -i "' + _TOOLS_GLOB_FIX + '" "$ddir/build.sh" || true; '
    'if [ -f "$ddir/fetch-engines.py" ]; then '
    '  python3 - "$0" "$1" "$ddir" "$2" <<\'PY\'\n'
    "import concurrent.futures, importlib.util, pathlib, subprocess, sys\n"
    "tag, flavor, ddir, target_img = sys.argv[1:5]\n"
    "ddir_path = pathlib.Path(ddir)\n"
    "df = ddir_path / 'Dockerfile'\n"
    "if df.is_file():\n"
    "    txt = df.read_text(encoding='utf-8')\n"
    "    if 'syntax=docker/dockerfile' not in txt:\n"
    "        txt = '# syntax=docker/dockerfile:1\\n' + txt\n"
    "    txt = txt.replace(\n"
    "        'COPY terminal-src/tools/packaging/package_engine.py terminal-src/tools/packaging/binary_deps.py /opt/strata/terminal/packaging/',\n"
    "        'COPY terminal-src/tools/packaging/ /opt/strata/terminal/packaging/',\n"
    "    )\n"
    "    txt = txt.replace(\n"
    "        'RUN python3 /src/tools/packaging/package_terminal.py --out /out --cache /cache',\n"
    "        'RUN --mount=type=cache,id=strata-terminal-pkg-cache,target=/cache python3 /src/tools/packaging/package_terminal.py --out /out --cache /cache',\n"
    "    )\n"
    "    df.write_text(txt, encoding='utf-8')\n"
    "sys.path.insert(0, '/src/terminal')\n"
    "spec = importlib.util.spec_from_file_location('fetch_engines', ddir_path / 'fetch-engines.py')\n"
    "fe = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(fe)\n"
    "source = f'https://github.com/" + REPO + "/releases/download/{tag}'\n"
    "trusted = (getattr(fe.signing, 'load_trusted_keys', None) or fe.signing.trusted_keys)()\n"
    "feed = fe.feedmod.fetch(source, trusted) if hasattr(fe.feedmod, 'fetch') else fe.feedmod.load(source, trusted)[0]\n"
    "main_pkg = fe.pick(feed, flavor)\n"
    "if main_pkg is None:\n"
    "    raise SystemExit(f'fetch-engines: no engine package for {flavor} in {tag}')\n"
    "out = pathlib.Path('/tmp/strata-pkgs')\n"
    "shape_items = []\n"
    "for shape in sorted({p.shape for p in getattr(feed, 'shape_engines', []) if getattr(p, 'shape', None)}):\n"
    "    sp = fe.pick_shape(feed, shape, flavor, main_pkg)\n"
    "    if sp is not None:\n"
    "        shape_items.append((shape, sp, f'shapes/{shape}'))\n"
    "def _prefetch(item):\n"
    "    pkg, subdir = item\n"
    "    base = (out / subdir) if subdir else out\n"
    "    base.mkdir(parents=True, exist_ok=True)\n"
    "    folder = base / fe.updater.folder_name(pkg)\n"
    "    manifest = folder / fe.ec.MANIFEST\n"
    "    if folder.is_dir() and manifest.is_file() and fe.transfer.sha256_file(manifest) == pkg.manifest_sha256:\n"
    "        return\n"
    "    archive = out / '.partial' / pkg.url.rsplit('/', 1)[-1]\n"
    "    archive.parent.mkdir(parents=True, exist_ok=True)\n"
    "    fe.log(f'  downloading {pkg.url} ({pkg.size / (1 << 20):.0f} MiB)')\n"
    "    fe.transfer.download(feed.url(pkg.url), archive, size=pkg.size, sha256=pkg.sha256)\n"
    "    try:\n"
    "        fe.updater.extract(archive, folder, pkg.format, pkg.installed_bytes)\n"
    "    finally:\n"
    "        archive.unlink(missing_ok=True)\n"
    "with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:\n"
    "    list(pool.map(_prefetch, [(main_pkg, '')] + [(sp, sd) for _, sp, sd in shape_items]))\n"
    "main_dir = fe.fetch_one(feed, main_pkg, out, trusted)\n"
    "build_flavor = fe.FLAVORS[flavor][2]\n"
    "cmd = ['sh', str(ddir_path / 'build.sh'), '--flavor', build_flavor,\n"
    "       '--version', tag.lstrip('v'), '--tag', target_img, '--engine', str(main_dir)]\n"
    "for shape, sp, sd in shape_items:\n"
    "    sdir = fe.fetch_one(feed, sp, out, trusted, subdir=sd)\n"
    "    cmd += ['--shape-engine', f'{shape}:{sdir}']\n"
    "subprocess.run(cmd, check=True)\n"
    "PY\n"
    "else "
    '  built="' + IMAGE_REPO + ':$v-$1"; '
    '  sh "$ddir/publish.sh" --release-tag "$0" --flavors "$1" --image '
    + IMAGE_REPO
    + " --no-latest --keep-images; "
    '  docker tag "$built" "$2"; [ "$built" = "$2" ] || docker rmi "$built" >/dev/null; '
    "fi"
)

# Full C++/CUDA source build of Strata (without prebuilt GHCR images or binary packages).
# Compiles strata, strata-vision, strata-hy4, strata-inkling, strata-ling32, AND q4_lite
# (both strata at q4_lite geometry and standalone strata-q4-lite) from GitHub source.
# Uses BuildKit ccache cache mount (id=strata-src-ccache) and removes intermediate
# build/stage directories inside the same layer so multi-GB .o files are never kept.
# $0 release tag (vX.Y.Z), $1 flavor (cuda13|cuda12), $2 cuda archs (e.g. "86"), $3 target image
BUILD_FROM_SOURCE = (
    "set -e; trap 'rm -rf /src' EXIT; "
    "apk add --no-cache bash git python3 tar coreutils >/dev/null; "
    'git clone -q --depth 1 --branch "$0" https://github.com/' + REPO + " /src; "
    'v="${0#v}"; commit="$(git -C /src rev-parse HEAD)"; '
    'case "$1" in cuda12) cuda_img="nvidia/cuda:12.9.2-devel-ubuntu24.04" ;; *) cuda_img="nvidia/cuda:13.0.0-devel-ubuntu24.04" ;; esac; '
    'df="/src/tools/docker/Dockerfile.src"; [ -f "$df" ] || df="/src/docker/Dockerfile.src"; '
    '[ -f "$df" ] || { echo "Dockerfile.src not found in $0" >&2; exit 2; }; '
    'python3 - "$df" "$2" <<\'PY\'\n'
    "import pathlib, sys\n"
    "df = pathlib.Path(sys.argv[1])\n"
    "archs = sys.argv[2]\n"
    "txt = df.read_text(encoding='utf-8')\n"
    "if not txt.lstrip().startswith('# syntax='):\n"
    "    txt = '# syntax=docker/dockerfile:1\\n' + txt\n"
    "txt = txt.replace('build-essential ca-certificates', 'build-essential ccache patchelf binutils ca-certificates', 1)\n"
    "ccache_env = 'ENV CCACHE_DIR=/root/.cache/ccache CCACHE_MAXSIZE=20G CCACHE_COMPILERCHECK=content\\n'\n"
    "txt = txt.replace('WORKDIR /src\\n', ccache_env + 'WORKDIR /src\\n', 1)\n"
    "rpath_flags = \"-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON -DCMAKE_SKIP_BUILD_RPATH=OFF '-DCMAKE_INSTALL_RPATH=$ORIGIN' \"\n"
    "ccache_flags = '-DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache '\n"
    "txt = txt.replace('-DSTRATA_ENABLE_CUDA=ON ', '-DSTRATA_ENABLE_CUDA=ON -DLING32_VENDORED_ZSTD=ON ' + rpath_flags + ccache_flags)\n"
    "txt = txt.replace('-DSTRATA_VISION_CUDA=ON ', '-DSTRATA_VISION_CUDA=ON ' + rpath_flags + ccache_flags)\n"
    "txt = txt.replace('RUN set -e; \\\\\\n    real=\"\"', 'RUN --mount=type=cache,id=strata-src-ccache,target=/root/.cache/ccache set -e; \\\\\\n    real=\"\"', 1)\n"
    "old_ling_archs = 'ling_archs=\"\"; for a in $(echo \"$lingarch\" | tr \\';,\\' \\'  \\'); do a=${a%-real}; a=${a%-virtual}; ling_archs=\"$ling_archs --arch sm_$a\"; done;'\n"
    "new_ling_archs = 'ling_archs=\"\"; last=$(echo \"$CUDA_ARCHITECTURES\" | tr \\';,\\' \\'  \\' | awk \\'{print $NF}\\'); for a in $(echo \"$CUDA_ARCHITECTURES\" | tr \\';,\\' \\'  \\'); do if [ \"$a\" -ge 75 ]; then ling_archs=\"$ling_archs --arch sm_$a\"; fi; done; ling_archs=\"$ling_archs --arch compute_$last\";'\n"
    "txt = txt.replace(old_ling_archs, new_ling_archs, 1)\n"
    "q4_block = '''\n"
    "    if [ -f engine/src/q4lite/CMakeLists.txt ]; then \\\n"
    '      q4_real=""; for a in $(echo "$CUDA_ARCHITECTURES" | tr \';,\' \'  \'); do q4_real="$q4_real;${a}-real"; done; q4_real=${q4_real#;}; \\\n'
    "      q4_last=$(echo \"$CUDA_ARCHITECTURES\" | tr ';,' '  ' | awk '{print $NF}'); \\\n"
    "      q4_sm60=OFF; for a in $(echo \"$CUDA_ARCHITECTURES\" | tr ';,' '  '); do if [ \"$a\" -lt 75 ]; then q4_sm60=ON; fi; done; \\\n"
    "      /venv/bin/cmake -G Ninja -S engine -B build-q4geom -DCMAKE_BUILD_TYPE=Release -DSTRATA_ENABLE_CUDA=ON "
    + "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON -DCMAKE_SKIP_BUILD_RPATH=OFF '-DCMAKE_INSTALL_RPATH=$ORIGIN' "
    + "-DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache -DSTRATA_BUILD_TESTS=OFF \\\n"
    "          -DSTRATA_GEOMETRY=q4_lite -DSTRATA_EXPERIMENTAL_SM60=$q4_sm60 -DSTRATA_NATIVE_EXPERTS=ON -DSTRATA_PORTABLE=ON \\\n"
    '          -DSTRATA_Q6K_EXPERTS=ON "-DCMAKE_CUDA_ARCHITECTURES=${q4_real};${q4_last}-virtual"; \\\n'
    '      /venv/bin/cmake --build build-q4geom --target strata -j "$(nproc)"; \\\n'
    "      /venv/bin/cmake -G Ninja -S engine/src/q4lite -B build-q4lite -DCMAKE_BUILD_TYPE=Release \\\n"
    "          -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON -DCMAKE_SKIP_BUILD_RPATH=OFF '-DCMAKE_INSTALL_RPATH=$ORIGIN' \\\n"
    "          -DCMAKE_C_COMPILER_LAUNCHER=ccache -DCMAKE_CXX_COMPILER_LAUNCHER=ccache -DCMAKE_CUDA_COMPILER_LAUNCHER=ccache \\\n"
    '          "-DQ4LITE_CUDA_ARCH=${CUDA_ARCHITECTURES}" -DQ4LITE_VENDORED_ZSTD=ON -DCMAKE_CXX_FLAGS=-DSTRATA_GGUF_MAIN_DISABLED=1; \\\n'
    '      /venv/bin/cmake --build build-q4lite --target strata-q4-lite -j "$(nproc)"; \\\n'
    "      mkdir -p /stage-q4 /shapes/q4_lite/engine; \\\n"
    "      cp build-q4geom/strata /stage-q4/strata; \\\n"
    "      cp build-q4lite/strata-q4-lite /stage-q4/strata-q4-lite; \\\n"
    "      [ -f build-q4geom/libstrata_kq.so ] && cp build-q4geom/libstrata_kq.so /stage-q4/ || true; \\\n"
    "      [ -f build-vision/bin/strata-vision ] && cp build-vision/bin/strata-vision /stage-q4/ || true; \\\n"
    "      cp /stage/BUILD.json /stage-q4/BUILD.json; \\\n"
    "      python3 tools/packaging/collect_libs.py --binary build-q4geom/strata --search /usr/local/cuda/lib64 --out /stage-q4 --also 'libcublasLt.so*'; \\\n"
    "      python3 tools/packaging/collect_libs.py --binary build-q4lite/strata-q4-lite --search /usr/local/cuda/lib64 --out /stage-q4; \\\n"
    '      for f in /stage-q4/strata* /stage-q4/*.so /stage-q4/*.so.*; do [ -f "$f" ] && [ ! -L "$f" ] && head -c4 "$f" | grep -q ELF && patchelf --set-rpath \'$ORIGIN\' "$f" 2>/dev/null || true; done; \\\n'
    '      python3 tools/packaging/package_engine.py --src /stage-q4 --backend cuda --shape q4_lite --version "$ver" --out /shapes/q4_lite/engine $archs --arch "compute_$q4_last" \\\n'
    '          --min-driver nvidia=$mindriver --variant cuda$cudamajor --platform linux-x86_64 --build-id "docker-source-${ver}-cuda${cudafull}" \\\n'
    "          --include SYSTEM-LIBS.txt --include 'libstrata_kq*' --include strata-vision --include strata-q4-lite --include 'licenses/*'; \\\n"
    "    fi; \\\n"
    "'''\n"
    "joined_boundary = '    fi\\nRUN set -e; \\\\\\n    mkdir -p /stage /engine /shapes;'\n"
    "if joined_boundary in txt:\n"
    "    txt = txt.replace(joined_boundary, '    fi; \\\\\\n    mkdir -p /stage /engine /shapes;', 1)\n"
    "else:\n"
    "    txt = txt.replace('RUN set -e; \\\\\\n    mkdir -p /stage /engine /shapes;', 'RUN --mount=type=cache,id=strata-src-ccache,target=/root/.cache/ccache set -e; \\\\\\n    mkdir -p /stage /engine /shapes;', 1)\n"
    'rpath_sanitize = \'    for s in /stage /stage-hy4 /stage-inkling /stage-ling32 /stage-q4; do [ -d "$s" ] || continue; for f in "$s"/strata* "$s"/*.so "$s"/*.so.*; do [ -f "$f" ] && [ ! -L "$f" ] && head -c4 "$f" | grep -q ELF && patchelf --set-rpath \\\'$ORIGIN\\\' "$f" 2>/dev/null || true; done; done; \\\\\\n\'\n'
    "anchor = '    for d in /engine/*/ /shapes/*/engine/*/; do \\\\'\n"
    "if anchor in txt and 'build-q4lite' not in txt:\n"
    "    txt = txt.replace(anchor, q4_block.lstrip('\\n') + rpath_sanitize + anchor, 1)\n"
    "verify_done = '      python3 tools/packaging/binary_deps.py \"$d\"; \\\\\\n    done'\n"
    "if verify_done in txt:\n"
    "    txt = txt.replace(verify_done, verify_done + '; \\\\\\n    rm -rf /src/build /src/build-vision /src/build-q4geom /src/build-q4lite /stage /stage-*', 1)\n"
    'txt += f\'\\nLABEL aiw.strata.method="source" aiw.strata.archs="{archs}"\\n\'\n'
    "pathlib.Path('/src/Dockerfile.aiw-src').write_text(txt, encoding='utf-8')\n"
    "PY\n"
    "DOCKER_BUILDKIT=1 docker build -f /src/Dockerfile.aiw-src "
    '--build-arg "CUDA_IMAGE=$cuda_img" '
    '--build-arg "CUDA_ARCHITECTURES=$2" '
    '--build-arg "STRATA_COMMIT=$commit" '
    '--build-arg "STRATA_VERSION=$v" '
    '--build-arg "BUILD_VISION=1" '
    '--build-arg "BUILD_HY4=1" '
    '--build-arg "BUILD_INKLING=1" '
    '--build-arg "BUILD_LING32=1" '
    '-t "$3" /src'
)

DEFAULT_SOURCE_ARCHS = "86"
_ARCHS_RE = re.compile(r"^\d+(?:[;,]\d+)*$")


def _check_archs(archs: str | None) -> str:
    raw = (archs or "").strip() or DEFAULT_SOURCE_ARCHS
    if not _ARCHS_RE.match(raw):
        raise StrataError(f"Некорректный список CUDA arch: {raw!r} (пример: 86 или 86;89)")
    return raw.replace(",", ";")


def release_image(version: str) -> str:
    return f"{IMAGE_SOURCE}:{version}-{settings.strata_image_flavor}"


NO_IMAGE_YET = (
    "Вышла Strata {version}, но готового образа {flavor} к ней пока нет — "
    "обновление станет доступно, когда авторы его опубликуют"
)
NEWER_WITHOUT_IMAGE = "Strata {version} вышла без готового образа; доступна {image_version}"
_PUBLISHED_TAG = re.compile(r"^(\d+(?:\.\d+)+)-(.+)$")


async def published_versions(
    client: httpx.AsyncClient, flavor: str, *, check_version: str | None = None
) -> list[str]:
    """Versions with a ready image for ``flavor`` in ghcr, oldest first.

    A GitHub release is not an image: 0.2.4-0.2.6 and 0.2.25-0.2.26 came out
    with no GHCR image. When ``check_version`` is given and absent from the tag
    listing, a direct manifest HEAD check ensures newly pushed GHCR images are
    always pulled instead of rebuilt.
    """
    repo = IMAGE_SOURCE.removeprefix("ghcr.io/")
    t = await client.get("https://ghcr.io/token", params={"scope": f"repository:{repo}:pull"})
    t.raise_for_status()
    auth = {"Authorization": f"Bearer {t.json()['token']}"}
    found: set[str] = set()
    next_url: str | None = f"https://ghcr.io/v2/{repo}/tags/list?n=1000"
    for _ in range(5):
        if not next_url:
            break
        r = await client.get(next_url, headers=auth)
        r.raise_for_status()
        for tag in r.json().get("tags") or []:
            m = _PUBLISHED_TAG.match(tag)
            if m and m.group(2) == flavor:
                found.add(m.group(1))
        link = (r.headers.get("link") or "").strip() if hasattr(r, "headers") else ""
        m_link = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', link)
        if m_link:
            href = m_link.group(1)
            next_url = href if href.startswith("http") else f"https://ghcr.io{href}"
        else:
            next_url = None
    if check_version and check_version not in found:
        try:
            head = await client.head(
                f"https://ghcr.io/v2/{repo}/manifests/{check_version}-{flavor}",
                headers={
                    **auth,
                    "Accept": (
                        "application/vnd.oci.image.index.v1+json, "
                        "application/vnd.docker.distribution.manifest.v2+json, "
                        "application/vnd.oci.image.manifest.v1+json"
                    ),
                },
            )
            if head.status_code == 200:
                found.add(check_version)
        except Exception:  # noqa: BLE001 — best-effort direct manifest probe
            pass
    return sorted(found, key=version_tuple)


def has_engine_package(asset_names: list[str], flavor: str) -> bool:
    """Does the release carry a signed feed or Linux engine package for ``flavor``?

    Since v0.2.26, releases may ship a signed ``strata-feed.json`` +
    ``strata-feed.json.sig`` referencing verified engine packages (e.g. engine
    from 0.2.25 + new shape engine ``strata-q4-lite`` in 0.2.26) without
    re-uploading ``strata-engine-*.tar.gz`` on the same release tag.
    """
    if not flavor.startswith("cuda"):
        return False  # only the CUDA flavors map onto the setting today
    names = set(asset_names)
    if "strata-feed.json" in names and "strata-feed.json.sig" in names:
        return True
    pattern = re.compile(rf"^strata-engine-[\d.]+-linux-x86_64-cuda-{re.escape(flavor)}\.tar\.gz$")
    return any(pattern.match(name) for name in asset_names)


def install_plan(release: str, published: list[str], *, buildable: bool) -> tuple[str | None, str]:
    """(version to install, "pull" | "build"): the release itself when it can be had."""
    if release in published:
        return release, "pull"
    if buildable and release_supported(release):
        return release, "build"
    return newest_image_version(published, release), "pull"


def newest_image_version(published: list[str], release: str) -> str | None:
    """The newest published version not newer than the release."""
    ok = [v for v in published if version_tuple(v) <= version_tuple(release)]
    return max(ok, key=version_tuple) if ok else None


def release_supported(version: str | None) -> bool:
    return bool(version) and version_tuple(version) >= version_tuple(MIN_VERSION)


LABEL_ROLE = "aiw.strata.role"  # server | builder | installer
LABEL_VERSION = "aiw.strata.version"
LABEL_COMMIT = "aiw.strata.commit"
LABEL_TARGET_IMAGE = "aiw.strata.target_image"
# builder: apply (recreate the server) | create (install) | prepare (build only:
# the image waits, and "Обновить" later switches to it without compiling).
LABEL_THEN = "aiw.strata.then"
LABEL_VARIANT = "aiw.strata.variant"
# builder: pull (published GHCR image) | build (signed feed package) | source (CUDA source compile)
LABEL_METHOD = "aiw.strata.method"
LABEL_ARCHS = "aiw.strata.archs"

_RELEASE_KEY = "strata:latest_release"
_RELEASE_TTL_S = 6 * 3600
_RELEASE_ERROR_TTL_S = 1800
_JOB_ERROR_KEY = "strata:job_error"
_APPLY_LOCK_KEY = "strata:apply_lock"
_UNSET = object()

ENTRYPOINT_SCRIPT = r"""# The backend (uid/gid 10001, appuser) writes aiw.env, aiw-runtime.json
# and the run configs and deletes quants on this volume, while
# everything here is created as root: give what it touches to its group
# (setgid dirs + umask 002 keep new files writable for it too).
# Without it, saving Strata settings in the panel failed with a 500.
# Only that: Strata keeps its runtime directory, connections and API key
# owner-only and refuses to start otherwise ("runtime directory must be
# owner-only (mode 0700)" - live, on the first restart after 0.2.1).
gid="${STRATA_SHARED_GID:-10001}"
mkdir -p /data/Strata-data /data/install /data/slot-cache
chgrp "$gid" /data /data/aiw*.env /data/aiw-runtime.json /data/config /data/config/strata-*.json 2>/dev/null
chmod g+rw /data/aiw*.env /data/aiw-runtime.json /data/config/strata-*.json 2>/dev/null
chmod g+rwxs /data /data/config 2>/dev/null
for d in /data/install /data/Strata-data /data/slot-cache; do
  chgrp -R "$gid" "$d" 2>/dev/null
  chmod -R g+rwX "$d" 2>/dev/null
  find "$d" -type d -exec chmod g+s {} + 2>/dev/null
done
if [ -d /mnt/scratch-nvme/strata ]; then
  mkdir -p /mnt/scratch-nvme/strata/Strata-data 2>/dev/null
  chgrp -R "$gid" /mnt/scratch-nvme/strata 2>/dev/null
  chmod -R g+rwX /mnt/scratch-nvme/strata 2>/dev/null
  find /mnt/scratch-nvme/strata -type d -exec chmod g+s {} + 2>/dev/null
fi
chmod -R go-rwx /data/state /data/home /data/config/strata 2>/dev/null
umask 002
# The server reads /data/aiw.env; a side download (strata_lifecycle's
# installer container) names its own file, so it never changes what the
# server starts with.
envfile="${AIW_ENV_FILE:-/data/aiw.env}"
set -a
[ -f "$envfile" ] && . "$envfile"
set +a
# REINSTALL is one-shot: drop it so the next restart just serves.
[ -f "$envfile" ] && sed -i '/^REINSTALL=/d' "$envfile"
# The 0.1.x image kept models, MTP and packs in /data; 0.2 keeps them in
# /data/Strata-data (`strata launch --data-dir`). Same disk: a rename, and a
# link back so the older image still finds them.
for d in models mtp packs; do
  if [ -d "/data/$d" ] && [ ! -L "/data/$d" ] && [ ! -e "/data/Strata-data/$d" ]; then
    mv "/data/$d" "/data/Strata-data/$d" && ln -s "Strata-data/$d" "/data/$d"
  fi
done
PY=/opt/strata/terminal/python/bin/python3
FAMILY="${FAMILY:-qwen}"
MODEL="${MODEL:-IQ2_XS}"
case "$FAMILY" in qwen) prefix="" ;; ornith) prefix="ornith-1.5-35b-a3b-" ;; *) prefix="${FAMILY}-" ;; esac
tag="${prefix}$(printf '%s' "$MODEL" | tr 'A-Z' 'a-z')"
export PRESET="docker-$tag"
cfg="/data/install/strata-$tag.json"
data_dir="${DATA_DIR:-}"
if [ -z "$data_dir" ] && [ -f "$cfg" ] && grep -q '/mnt/scratch-nvme/strata/Strata-data' "$cfg" 2>/dev/null; then
  data_dir=/mnt/scratch-nvme/strata/Strata-data
fi
data_dir="${data_dir:-/data/Strata-data}"
mkdir -p "$data_dir" 2>/dev/null || true
case "$(printf '%s' "${VISION:-yes}" | tr 'A-Z' 'a-z')" in no|off|false|0) vis=no ;; *) vis=yes ;; esac
# setup.py the way `strata launch` runs it (strata_cli/launch/runner.py:
# ensure_model, setup_args), so the launch after it finds the model
# "already installed with these choices" and serves it as it is.
set -- --yes --no-start --family "$FAMILY" --model "$MODEL"
[ -n "${CONTEXT:-}" ] && set -- "$@" --context "$CONTEXT"
set -- "$@" --vision "$vis"
case "$FAMILY" in ling-3.2-air) ;; *) set -- "$@" --kv "${KV:-int8}" ;; esac
case "$FAMILY" in qwen|coder) set -- "$@" --experimental-speed-projection off ;; esac
if [ "$FAMILY" = "qwen4-35b-a3b" ]; then
  [ "${QWEN4_LOOP:-off}" = "on" ] && set -- "$@" --loop on || set -- "$@" --loop off
  if [ "${QWEN4_MTP_MODE:-auto}" = "off" ]; then
    set -- "$@" --mtp off
  elif [ "${QWEN4_MTP_MODE:-auto}" = "on" ] || [ "${REFRESH_MODEL_FILES:-0}" = "1" ]; then
    set -- "$@" --mtp on
  fi
elif [ "$FAMILY" = "ling-3.2-air" ]; then
  if [ "${REFRESH_MODEL_FILES:-0}" = "1" ] && [ "${LING32_MTP_MODE:-auto}" != "off" ]; then
    set -- "$@" --mtp on
  fi
elif [ "$FAMILY" = "nemochonk" ]; then
  if [ "${NEMOCHONK_MTP:-}" = "on" ]; then
    set -- "$@" --mtp on
  elif [ "${NEMOCHONK_MTP:-}" = "off" ]; then
    set -- "$@" --mtp off
  fi
fi
set -- "$@" --data-dir "$data_dir"
case "$FAMILY" in
  hy4-flash|inkling-2-mini|ling-3.2-air|qwen4-35b-a3b) ;;
  *)
    [ -n "${LOW_RAM:-}" ] && [ "$LOW_RAM" != auto ] && set -- "$@" --low-ram "$LOW_RAM"
    [ -n "${RESIDENT_BUDGET_GIB:-}" ] && set -- "$@" --resident-budget-gib "$RESIDENT_BUDGET_GIB"
    ;;
esac
setup_pass() {
  ( cd /opt/strata/terminal && env -u PYTHONHOME -u VIRTUAL_ENV STRATA_CONTROL_INSTALL=1 \
      STRATA_INSTALL_DIR=/data/install STRATA_NEED_ENGINE=1 PYTHONNOUSERSITE=1 \
      PYTHONPATH=/opt/strata/terminal "$PY" setup.py "$@" )
}
apply_runtime_json() {
  # Runtime settings from the backend's /data/aiw-runtime.json (same rules
  # as strata_manager.merge_run_config): "config_keys" are run-config keys
  # (idle unload, ComfyUI hand-off, parallel), "config_args" engine flags
  # (conversation cache); null removes. Setup keeps both on later passes
  # (keys it does not own; hand-added args as "user_args").
  "$PY" - "$cfg" "/data/state/strata/launch/${PRESET}.json" "$tag" <<'PY'
import json, pathlib, sys
launch_cfg = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else pathlib.Path("/data/state/strata/launch/docker.json")
tag = sys.argv[3] if len(sys.argv) > 3 else ""
for cfg in (pathlib.Path(sys.argv[1]), launch_cfg):
    rt = pathlib.Path("/data/aiw-runtime.json")
    if cfg.exists() and rt.exists():
        body = json.loads(rt.read_text())
        scoped = (body.get("by_tag") or {}).get(tag) or body
        keys = scoped.get("config_keys") or {}
        flags = scoped.get("config_args") or {}
        c = json.loads(cfg.read_text())
        for k, v in keys.items():
            if v is None:
                c.pop(k, None)
            else:
                c[k] = v
        if isinstance(c.get("vision"), dict) and "exe" in c["vision"]:
            vt = max(4096, int(c["vision"].get("max_tokens") or 0))
            c["vision"] = {**c["vision"], "max_tokens": vt}
        for field in ("args", "user_args", "args_written", "args_derived"):
            if field in ("args_written", "args_derived") and not isinstance(c.get(field), list):
                continue
            argv = list(c.get(field) or [])
            for flag, v in flags.items():
                while flag in argv:
                    i = argv.index(flag)
                    has_val = i + 1 < len(argv) and not str(argv[i + 1]).startswith("--")
                    del argv[i:i + (2 if has_val else 1)]
                # Managed values belong in args (and existing launch snapshots so
                # Strata's arg_layers does not re-capture them as user_args).
                if v is True and field != "user_args":
                    argv.append(flag)
                elif v not in (None, False) and field != "user_args":
                    argv += [flag, str(v)]
            # The launch state keeps old options in user_args and merges them
            # back into args. Clean both or a removed flag returns on next start.
            if field == "user_args" and not argv:
                c.pop(field, None)
            elif field in c or argv:
                c[field] = argv
        cfg.write_text(json.dumps(c, indent=1))
        print(f"[aiw] runtime settings applied to {cfg.name}: {sorted(keys) + sorted(flags)}")
PY
}
patch_nemochonk_vision() {
  # Strata 0.2.35 upstream bug: serve/server.py sends 1 [IMG] (id 10) per image,
  # while strata-nemochonk 0.1.85 requires the expanded Pixtral 2D [IMG]/[IMG_BREAK]/[IMG_END] grid.
  "$PY" - <<'PY'
import pathlib

MARKER = "# aiw-nemochonk-vision-grid"
serve_dir = pathlib.Path("/opt/strata/terminal/serve")
helper = serve_dir / "_aiw_nemochonk_vision.py"
sv = serve_dir / "server.py"
nd = serve_dir / "nemochonk_dialect.py"
if serve_dir.is_dir():
    helper.write_text(
        "# AIW hotfix for Strata 0.2.35 NemoChonk 2D [IMG] vision token grid.\n"
        "from __future__ import annotations\n\n"
        "import math\n\n"
        "def expand_image_ids(\n"
        "    ids: list[int],\n"
        "    paths: list[str],\n"
        "    *,\n"
        "    img_id: int = 10,\n"
        "    brk_id: int = 12,\n"
        "    end_id: int = 13,\n"
        "    max_size: int = 1540,\n"
        "    factor: int = 28,\n"
        ") -> list[int]:\n"
        "    if not paths:\n"
        "        return ids\n"
        "    from PIL import Image\n\n"
        "    spans: list[list[int]] = []\n"
        "    total_patches = 0\n"
        "    for p in paths:\n"
        "        with Image.open(p) as im:\n"
        "            w, h = im.size\n"
        "        ratio = max(w / float(max_size), h / float(max_size))\n"
        "        if ratio > 1.0:\n"
        "            w = max(1, int(math.floor(w / ratio + 0.5)))\n"
        "            h = max(1, int(math.floor(h / ratio + 0.5)))\n"
        "        ncols = (max(1, w) - 1) // factor + 1\n"
        "        nrows = (max(1, h) - 1) // factor + 1\n"
        "        total_patches += nrows * ncols\n"
        "        spans.append(([img_id] * ncols + [brk_id]) * (nrows - 1) + [img_id] * ncols + [end_id])\n"
        "    if ids.count(img_id) == total_patches:\n"
        "        return ids\n"
        "    out: list[int] = []\n"
        "    k = 0\n"
        "    for tok in ids:\n"
        "        if tok == img_id and k < len(spans):\n"
        "            out.extend(spans[k])\n"
        "            k += 1\n"
        "        else:\n"
        "            out.append(tok)\n"
        "    if k != len(spans):\n"
        '        raise ValueError(f"the prompt ({k} [IMG] slots) and its images ({len(spans)}) do not match")\n'
        "    return out\n\n"
        "def patch_template(out: str) -> str:\n"
        '    a_old = \'{%- elif part["type"] == "text" -%}\\n                    {{- part["text"] -}}\'\n'
        '    a_new = a_old + \'\\n                {%- elif part["type"] == "image" or part["type"] == "image_url" -%}\\n                    {{- "[IMG]" -}}\'\n'
        "    if a_old in out and a_new not in out:\n"
        "        out = out.replace(a_old, a_new, 1)\n"
        "    t_old = (\n"
        '        \'{%- elif msg["role"] == "tool" -%}\\n\'\n'
        '        \'        {{- "[TOOL_RESULTS]" -}}\\n\'\n'
        '        \'        {%- if msg["content"] is string -%}\\n\'\n'
        '        \'            {{- msg["content"] -}}\\n\'\n'
        '        \'        {%- else -%}\\n\'\n'
        '        \'            {{- msg["content"] | tojson -}}\\n\'\n'
        '        \'        {%- endif -%}\\n\'\n'
        '        \'        {{- "[/TOOL_RESULTS]" -}}\'\n'
        "    )\n"
        "    t_new = (\n"
        '        \'{%- elif msg["role"] == "tool" -%}\\n\'\n'
        '        \'        {{- "[TOOL_RESULTS]" -}}\\n\'\n'
        '        \'        {%- if msg["content"] is string -%}\\n\'\n'
        '        \'            {{- msg["content"] -}}\\n\'\n'
        '        \'        {%- elif msg["content"] is sequence -%}\\n\'\n'
        '        \'            {%- for part in msg["content"] -%}\\n\'\n'
        '        \'                {%- if part is mapping and part.get("type") == "text" -%}\\n\'\n'
        '        \'                    {{- part["text"] -}}\\n\'\n'
        '        \'                {%- elif part is mapping and (part.get("type") == "image" or part.get("type") == "image_url") -%}\\n\'\n'
        '        \'                    {{- "[IMG]" -}}\\n\'\n'
        '        \'                {%- else -%}\\n\'\n'
        '        \'                    {{- part | tojson -}}\\n\'\n'
        '        \'                {%- endif -%}\\n\'\n'
        '        \'            {%- endfor -%}\\n\'\n'
        '        \'        {%- else -%}\\n\'\n'
        '        \'            {{- msg["content"] | tojson -}}\\n\'\n'
        '        \'        {%- endif -%}\\n\'\n'
        '        \'        {{- "[/TOOL_RESULTS]" -}}\'\n'
        "    )\n"
        "    if t_old in out:\n"
        "        out = out.replace(t_old, t_new, 1)\n"
        "    return out\n",
        encoding="utf-8",
    )
if sv.is_file():
    sv_txt = sv.read_text(encoding="utf-8")
    sv_old = "            else:\n                self.embeddings.hy4 = written\n            images = []"
    sv_new = (
        "            else:\n"
        "                self.embeddings.hy4 = written\n"
        '                if getattr(self, "nemochonk", False):  ' + MARKER + "\n"
        "                    from serve import _aiw_nemochonk_vision\n"
        "                    ids = _aiw_nemochonk_vision.expand_image_ids(ids, written)\n"
        "            images = []"
    )
    if MARKER not in sv_txt and sv_txt.count(sv_old) == 1:
        sv.write_text(sv_txt.replace(sv_old, sv_new, 1), encoding="utf-8")
        print("[aiw] patched serve/server.py for NemoChonk 2D [IMG] vision grid")
if nd.is_file():
    nd_txt = nd.read_text(encoding="utf-8")
    nd_old = "    return text.replace(_SETTINGS_OLD, _SETTINGS_NEW)"
    nd_new = (
        "    from serve import _aiw_nemochonk_vision  " + MARKER + "\n"
        "    return _aiw_nemochonk_vision.patch_template(text.replace(_SETTINGS_OLD, _SETTINGS_NEW))"
    )
    if MARKER not in nd_txt and nd_txt.count(nd_old) == 1:
        nd.write_text(nd_txt.replace(nd_old, nd_new, 1), encoding="utf-8")
        print("[aiw] patched serve/nemochonk_dialect.py for multimodal tool/assistant [IMG] slots")
PY
}
if [ "${INSTALL_ONLY:-0}" = "1" ]; then
  # Download/setup only, then exit. The GPU stays with Ollama meanwhile.
  setup_pass "$@" || exit $?
  if [ "${REFRESH_MODEL_FILES:-0}" = "1" ] && [ -f "$cfg" ]; then
    ( cd /opt/strata/terminal && env -u PYTHONHOME -u VIRTUAL_ENV STRATA_CONTROL_INSTALL=1 \
        STRATA_INSTALL_DIR=/data/install STRATA_NEED_ENGINE=1 PYTHONNOUSERSITE=1 \
        PYTHONPATH=/opt/strata/terminal "$PY" setup.py --refresh-draft-layer "$cfg" ) || true
  fi
  [ -f "$cfg" ] && apply_runtime_json
  exit 0
fi
# A setup pass first when the variant has no run config yet (or REINSTALL,
# or a RAM mode `strata launch` cannot ask for): the residency keys below
# must be in the config before the first serve, not after a restart.
loop_needs_setup=0
if [ "$FAMILY" = "qwen4-35b-a3b" ] && [ -f "$cfg" ]; then
  if [ "${QWEN4_LOOP:-off}" = "on" ]; then
    if [ ! -f "$data_dir/models/qwen4-35b-a3b/Qwen4-35B-A3B-Loop.safetensors" ] || ! grep -q -- '--loop-adapter' "$cfg" 2>/dev/null; then
      loop_needs_setup=1
    fi
  elif grep -q -- '--loop-adapter' "$cfg" 2>/dev/null; then
    loop_needs_setup=1
  fi
fi
if [ ! -f "$cfg" ] || [ "${REINSTALL:-0}" = "1" ] || [ "$loop_needs_setup" = "1" ] || { [ -n "${LOW_RAM:-}" ] && [ "$LOW_RAM" != auto ]; } || [ -n "${RESIDENT_BUDGET_GIB:-}" ]; then
  setup_pass "$@" || exit 1
fi
apply_runtime_json
patch_nemochonk_vision
if [ "$FAMILY" = "qwen4-35b-a3b" ]; then
  export LOOP="${QWEN4_LOOP:-off}"
  [ "$LOOP" = "on" ] && export PARALLEL=1
  case "${QWEN4_MTP_MODE:-auto}" in
    on) export DRAFTING="mtp" ;;
    off) export DRAFTING="off" ;;
    *) export DRAFTING="auto" ;;
  esac
else
  unset LOOP DRAFTING
fi
unset LOW_RAM RESIDENT_BUDGET_GIB REINSTALL HOST INSTALL_ONLY AIW_ENV_FILE QWEN4_LOOP QWEN4_MTP_MODE LING32_MTP_MODE NEMOCHONK_MTP REFRESH_MODEL_FILES DATA_DIR
# The 0.2 serve layer auto-adds Flash-Next conversation-cache flags when its
# binary probe finds their names. Shape engines reject those flags; Hy4 also
# accepts only one request, so its config must not grow cache slots via parallel.
case "$FAMILY" in
  hy4-flash|inkling-2-mini|ling-3.2-air|nemochonk) export STRATA_NO_AUTO_CONVERSATION_CACHE=1 ;;
  qwen4-35b-a3b)
    case "$MODEL" in
      Compact|Balanced|Ultra) export STRATA_NO_AUTO_CONVERSATION_CACHE=1 ;;
      *) unset STRATA_NO_AUTO_CONVERSATION_CACHE ;;
    esac
    ;;
  *) unset STRATA_NO_AUTO_CONVERSATION_CACHE ;;
esac
# Linux 7.0+ MGLRU cgroup v2 memory.stat counters can fail Strata's sum check,
# making the C++ memory guard fall back to host /proc/meminfo and risk OOM.
cg_limit=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo max)
case "$cg_limit" in
  max|""|*[!0-9]*) unset STRATA_MEMORY_LIMIT_MIB ;;
  *) export STRATA_MEMORY_LIMIT_MIB=$((cg_limit / 1048576)) ;;
esac
# Keep at least 8 GiB RAM free when --batch carves pinned KV slots so the
# C++ allocator never unlocks the 10.7 GiB PLE table or thrashes page cache.
export STRATA_SLOT_RAM_RESERVE_GIB="${STRATA_SLOT_RAM_RESERVE_GIB:-8}"
if [ "$data_dir" != "/data/Strata-data" ]; then
  sed "s|--data-dir /data/Strata-data|--data-dir $data_dir|g" /opt/strata/entrypoint.sh > /tmp/aiw-entrypoint.sh
  exec /bin/sh /tmp/aiw-entrypoint.sh run
fi
exec /opt/strata/entrypoint.sh run
"""


# ── Docker plumbing ─────────────────────────────────────────────────────────


async def _get(path: str, /, **params) -> httpx.Response:
    async with strata_manager._docker() as client:
        return await client.get(path, params=params or None)


async def _post(path: str, /, *, json_body: dict | None = None, timeout: float = 30.0, **params):
    async with strata_manager._docker() as client:
        return await client.post(path, params=params or None, json=json_body, timeout=timeout)


async def _delete(path: str, /, **params) -> httpx.Response:
    async with strata_manager._docker() as client:
        return await client.delete(path, params=params or None)


def _ok(r: httpx.Response, what: str, *codes: int) -> httpx.Response:
    if r.status_code not in (codes or (200, 201, 204)):
        raise StrataError(f"docker {what}: HTTP {r.status_code} {r.text[:300]}")
    return r


async def _inspect(container_id: str) -> dict:
    return _ok(await _get(f"/containers/{container_id}/json"), "inspect").json()


async def _image(ref: str) -> dict | None:
    r = await _get(f"/images/{ref}/json")
    return r.json() if r.status_code == 200 else None


async def _by_role(role: str) -> dict | None:
    from app.utils.docker_http import docker_socket_available

    if not docker_socket_available(strata_manager._DOCKER_SOCK):
        return None
    filters = json.dumps({"label": [f"{LABEL_ROLE}={role}"]})
    r = await _get("/containers/json", all="true", filters=filters)
    if r.status_code != 200:
        return None
    rows = r.json()
    return rows[0] if rows else None


async def _remove(container_id: str) -> None:
    r = await _delete(f"/containers/{container_id}", force="true")
    if r.status_code not in (204, 404):
        raise StrataError(f"docker rm: HTTP {r.status_code} {r.text[:200]}")


async def _self() -> dict:
    """The backend's own container: its compose project, networks and the Strata volume."""
    name = os.environ.get("HOSTNAME") or ""
    r = await _get(f"/containers/{name}/json") if name else None
    if r is None or r.status_code != 200:
        raise StrataError(
            "Бэкенд не нашёл свой контейнер через Docker — установить Strata отсюда не выйдет"
        )
    return r.json()


def _user_env(container_env: list[str], image_env: list[str]) -> list[str]:
    """The container's own env: what the image defines (PATH, CUDA_*) belongs to the image.

    Carrying the old image's values over would pin them on the new image —
    a CUDA upgrade between releases would start with the old paths.
    """
    inherited = set(image_env or [])
    # NVIDIA_* decide which GPUs the runtime hands over: the service sets them
    # (to the CUDA image's own values today), so they stay explicit.
    return [e for e in container_env or [] if e not in inherited or e.startswith("NVIDIA_")]


def wanted_memory_bytes() -> int:
    """The server's cgroup limit for the current RAM reserve (0: none)."""
    desired = strata_manager.read_desired()
    plan = strata_manager.ram_plan(desired["id"], desired["context"])
    limit = plan.get("limit_gb")
    return int(limit * 2**30) if limit else 0


# ── Versions ────────────────────────────────────────────────────────────────


def version_tuple(version: str | None) -> tuple[int, ...]:
    out = []
    for part in (version or "").lstrip("v").split("."):
        if not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def _redis():
    from app.utils.redis_client import get_sync_redis

    return get_sync_redis()


async def latest_release(*, force: bool = False) -> dict:
    """The newest Strata release on GitHub: {version, tag, commit, published_at, notes, url}.

    Cached for hours (GitHub allows 60 anonymous calls an hour); a failed
    check is cached for half an hour as {"error": ...}.
    """
    if not force:
        try:
            raw = _redis().get(_RELEASE_KEY)
            if raw:
                return json.loads(raw)
        except Exception:  # noqa: BLE001 — no cache: ask GitHub
            pass
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ai-workspace-strata"}
    try:
        async with httpx.AsyncClient(timeout=10.0, headers=headers) as client:
            r = await client.get(f"https://api.github.com/repos/{REPO}/releases/latest")
            r.raise_for_status()
            rel = r.json()
            tag = rel["tag_name"]
            c = await client.get(f"https://api.github.com/repos/{REPO}/commits/{tag}")
            c.raise_for_status()
            out = {
                "version": tag.lstrip("v"),
                "tag": tag,
                "commit": c.json()["sha"],
                "published_at": rel.get("published_at"),
                "name": rel.get("name") or tag,
                "notes": (rel.get("body") or "")[:4000],
                "url": rel.get("html_url"),
                "checked_at": int(time.time()),
            }
            flavor = settings.strata_image_flavor
            published = await published_versions(client, flavor, check_version=out["version"])
            assets = [a.get("name") or "" for a in rel.get("assets") or []]
            image_version, method = install_plan(
                out["version"], published, buildable=has_engine_package(assets, flavor)
            )
            out["flavor"] = flavor
            out["published_version"] = newest_image_version(published, out["version"])
            out["image_version"] = image_version
            out["install_method"] = method
            out["image_commit"] = out["commit"]
            if image_version and image_version != out["version"]:
                ic = await client.get(
                    f"https://api.github.com/repos/{REPO}/commits/v{image_version}"
                )
                out["image_commit"] = ic.json().get("sha") if ic.status_code == 200 else None
        out["supported"] = release_supported(out.get("image_version"))
        ttl = _RELEASE_TTL_S
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"GitHub недоступен: {str(exc)[:200]}", "checked_at": int(time.time())}
        ttl = _RELEASE_ERROR_TTL_S
    try:
        _redis().set(_RELEASE_KEY, json.dumps(out), ex=ttl)
    except Exception:  # noqa: BLE001
        pass
    return out


async def _build_json_version(container_id: str) -> str | None:
    """The engine version from /opt/strata/engine/BUILD.json (works on a stopped container)."""
    r = await _get(f"/containers/{container_id}/archive", path="/opt/strata/engine/BUILD.json")
    if r.status_code != 200:
        return None
    try:
        with tarfile.open(fileobj=io.BytesIO(r.content)) as tar:
            member = tar.getmembers()[0]
            data = tar.extractfile(member).read()  # type: ignore[union-attr]
        return json.loads(data).get("version")
    except Exception:  # noqa: BLE001
        return None


async def server_version(container: dict | None = None) -> dict | None:
    """{version, commit, image, image_id} of the image the server container runs."""
    container = container or await strata_manager._find_container()
    if not container:
        return None
    image_id = container.get("ImageID") or ""
    info = await _image(image_id) if image_id else None
    labels = (info or {}).get("Config", {}).get("Labels") or {}
    version = labels.get(LABEL_VERSION) or labels.get(OCI_VERSION_LABEL)
    commit = labels.get(LABEL_COMMIT)
    if not version:
        cache_key = f"strata:image_version:{image_id}"
        try:
            version = (_redis().get(cache_key) or b"").decode() or None
        except Exception:  # noqa: BLE001
            version = None
        if not version:
            version = await _build_json_version(container["Id"])
            if version:
                try:
                    _redis().set(cache_key, version, ex=30 * 86400)
                except Exception:  # noqa: BLE001
                    pass
    image = container.get("Image") or ""
    if not commit and ":" in image:
        tag = image.rsplit(":", 1)[1]  # ai-workspace/strata:a0116b2 (built), :0.2.1 (pulled)
        commit = tag if tag != version else None
    build_method = labels.get(LABEL_METHOD) or (
        "source" if labels.get("com.strata.build") == "from-source" else None
    )
    archs = labels.get(LABEL_ARCHS)
    return {
        "version": version,
        "commit": commit,
        "image": image,
        "image_id": image_id,
        "created": (info or {}).get("Created"),
        "build_method": build_method,
        "archs": archs,
    }


async def update_info() -> dict:
    """What the panel shows: current version, newest release, whether to offer the update."""
    container = await strata_manager._find_container()
    current = await server_version(container) if container else None
    latest = await latest_release()
    job = await job_status()
    if job and job["stage"] in ("building", "built"):
        watch()  # the background loop applies a finished build; a GET never waits for it
    target = latest.get("image_version")
    newer_release = bool(
        current
        and current.get("version")
        and latest.get("version")
        and version_tuple(latest["version"]) > version_tuple(current["version"])
    )
    available = bool(
        newer_release
        and target
        and latest.get("supported") is not False
        and version_tuple(target) > version_tuple(current["version"])
    )
    blocked = None
    if newer_release and not available:
        blocked = (
            NO_IMAGE_YET.format(version=latest["version"], flavor=latest.get("flavor") or "")
            if not target or release_supported(target)
            else TOO_OLD.format(min=MIN_VERSION, version=target)
        )
    elif available and target != latest.get("version"):
        blocked = NEWER_WITHOUT_IMAGE.format(version=latest["version"], image_version=target)
    return {
        "current": current,
        "latest": latest,
        "update_available": available,
        "update_blocked": blocked,
        "source_build_available": bool(latest.get("version")),
        "default_archs": DEFAULT_SOURCE_ARCHS,
        "job": job,
    }


# ── Build job ───────────────────────────────────────────────────────────────


def _project_name(me: dict | None) -> str:
    labels = ((me or {}).get("Config") or {}).get("Labels") or {}
    return labels.get("com.docker.compose.project") or "infra"


async def _ensure_builder_image() -> None:
    if await _image(BUILDER_IMAGE):
        return
    name, tag = BUILDER_IMAGE.split(":", 1)
    async with strata_manager._docker() as client:
        r = await client.post(
            "/images/create", params={"fromImage": name, "tag": tag}, timeout=900.0
        )
    if r.status_code != 200 or not await _image(BUILDER_IMAGE):
        raise StrataError(
            f"Не удалось скачать {BUILDER_IMAGE}: HTTP {r.status_code} {r.text[:200]}"
        )


def target_image(version: str, *, source: bool = False) -> str:
    return f"{IMAGE_REPO}:{version}-src" if source else f"{IMAGE_REPO}:{version}"


async def start_build(
    *,
    version: str,
    commit: str,
    then: str,
    method: str = "pull",
    archs: str | None = None,
) -> dict:
    """Get Strata ``version``'s image in the background; ``then``: apply | create | prepare.

    ``method``:
      - ``"pull"``: pull the published GHCR image
      - ``"build"``: assemble from verified signed feed packages (minutes, no CUDA compile)
      - ``"source"``: compile all C++/CUDA engines from GitHub source (Dockerfile.src + q4_lite)
    """
    if not release_supported(version):
        raise StrataError(TOO_OLD.format(min=MIN_VERSION, version=version))
    cuda_archs = _check_archs(archs) if method == "source" else None
    current = await _by_role("builder")
    if current and current.get("State") == "running":
        raise StrataError("Образ Strata уже готовится")
    if current:
        await _remove(current["Id"])
    _clear_job_error()
    image = target_image(version, source=(method == "source"))
    if method != "source" and await _image(image):
        # Fetched before (prepared ahead, or an earlier attempt whose apply
        # failed): go straight to the next step.
        if then != "prepare":
            await _finish(image, then)
        return {"image": image, "built": True}
    await _ensure_builder_image()
    try:
        project = _project_name(await _self())
    except StrataError:
        project = "infra"
    if method == "source":
        source = f"v{version}"
        cmd = [
            "sh",
            "-c",
            BUILD_FROM_SOURCE,
            source,
            settings.strata_image_flavor,
            cuda_archs or DEFAULT_SOURCE_ARCHS,
            image,
        ]
    elif method == "build":
        source = f"v{version}"
        cmd = ["sh", "-c", BUILD_FROM_RELEASE, source, settings.strata_image_flavor, image]
    else:
        source = release_image(version)
        # Pull, keep it under our own name (uninstall and :current work on
        # IMAGE_REPO), drop the registry tag (the image itself stays).
        script = 'docker pull "$0" && docker tag "$0" "$1" && docker rmi "$0" >/dev/null'
        cmd = ["sh", "-c", script, source, image]
    docker_host = os.environ.get("DOCKER_HOST", "").strip()
    labels = {
        LABEL_ROLE: "builder",
        LABEL_VERSION: version,
        LABEL_COMMIT: commit,
        LABEL_TARGET_IMAGE: image,
        LABEL_THEN: then,
        LABEL_METHOD: method,
    }
    if cuda_archs:
        labels[LABEL_ARCHS] = cuda_archs
    body = {
        "Image": BUILDER_IMAGE,
        "Cmd": cmd,
        "Labels": labels,
        **(
            {
                "Env": [f"DOCKER_HOST={docker_host}"],
                # Attach both project_app (internet + DNS for apk/git/feed) and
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
    created = _ok(
        await _post("/containers/create", json_body=body, name=f"{project}-strata-builder"),
        "create builder",
    ).json()
    _ok(await _post(f"/containers/{created['Id']}/start"), "start builder", 204, 304)
    logger.info(
        "strata_image_job_started", version=version, source=source, method=method, then=then
    )
    watch()
    return {"image": image, "built": False}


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
    """The build job, from its container: building | built | failed (+ log tail)."""
    c = await _by_role("builder")
    if not c:
        return None
    labels = c.get("Labels") or {}
    info = await _inspect(c["Id"])
    state = info.get("State") or {}
    if state.get("Running"):
        stage = "building"
    elif state.get("ExitCode") == 0 and state.get("FinishedAt", "").startswith("0001"):
        stage = "building"  # created, not started yet
    elif state.get("ExitCode") == 0:
        stage = "built"
    else:
        stage = "failed"
    error = _job_error()
    if stage == "built" and error:
        stage = "apply_failed"
    try:
        logs = await strata_manager.log_tail(100 if stage != "building" else 16, c["Id"])
    except Exception:  # noqa: BLE001
        logs = []
    return {
        "stage": stage,
        "version": labels.get(LABEL_VERSION),
        "commit": labels.get(LABEL_COMMIT),
        "image": labels.get(LABEL_TARGET_IMAGE),
        "then": labels.get(LABEL_THEN),
        "method": labels.get(LABEL_METHOD) or "pull",
        "started_at": state.get("StartedAt"),
        "exit_code": state.get("ExitCode"),
        "error": error,
        "log_tail": logs,
    }


async def advance_job() -> dict | None:
    """A finished build is applied once (the next step its labels name); returns the job."""
    job = await job_status()
    if not job or job["stage"] != "built":
        return job
    if job["then"] == "prepare":
        builder = await _by_role("builder")
        if builder:
            await _remove(builder["Id"])
        await prune_build_artifacts(prune_regular_cache=True)
        logger.info("strata_image_prepared", image=job["image"])
        return None
    try:
        got = _redis().set(_APPLY_LOCK_KEY, "1", nx=True, ex=900)
    except Exception:  # noqa: BLE001
        got = True
    if not got:
        return job
    try:
        await _finish(job["image"], job["then"] or "apply")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)[:400]
        logger.warning("strata_apply_failed", image=job["image"], error=msg)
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
        await _post(f"/containers/{c['Id']}/stop", t="5")
    if c:
        await _remove(c["Id"])
    _clear_job_error()
    await prune_build_artifacts(prune_regular_cache=True)


async def refresh_catalog(*, only_if_image_changed: bool = False) -> None:
    """Refresh after an image change without turning a working server into a failed update."""
    from app.ai.providers import strata_catalog_source, strata_catalog_store
    from app.db.session import _get_session_factory

    try:
        server = await server_version()
        if not server:
            return
        current = strata_catalog_store.catalog_status()
        revision = strata_catalog_source.source_revision(server)
        if only_if_image_changed and current["source_revision"] == revision:
            return
        async with _get_session_factory()() as db:
            await strata_catalog_store.refresh_strata_catalog(
                db, strata_catalog_source.load_official_catalog
            )
    except Exception as exc:  # noqa: BLE001 — last-known-good remains active
        logger.warning("strata_catalog_automatic_refresh_failed", error=str(exc)[:500])


async def prune_build_artifacts(*, prune_regular_cache: bool = True) -> dict:
    """Best-effort cleanup of dangling images, BuildKit stage cache, and exited probes.

    Safe by construction:
      - Only prunes ``dangling=true`` images (never ``all=true`` / stopped services).
      - Prunes ``source.local`` and ``regular`` BuildKit records after a build while
        keeping ``exec.cachemount`` (ccache mounts) warm up to 168h.
      - Only removes exited one-shot Strata/Maya probe containers by explicit label
        (never touches stopped stack containers like vllm/llama.cpp/strata/maya).
    """
    images_reclaimed = 0
    cache_reclaimed = 0
    removed_probes = 0
    try:
        r = await _post(
            "/images/prune",
            filters=json.dumps({"dangling": ["true"]}),
            timeout=120.0,
        )
        if r.status_code == 200:
            images_reclaimed += int((r.json() or {}).get("SpaceReclaimed") or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_dangling_images_prune_failed", error=str(exc)[:200])

    cache_filters: list[dict] = []
    if prune_regular_cache:
        cache_filters.append({"type": ["source.local"]})
        cache_filters.append({"type": ["regular"]})
    cache_filters.append({"until": ["168h"]})
    for flt in cache_filters:
        try:
            r = await _post("/build/prune", filters=json.dumps(flt), timeout=120.0)
            if r.status_code == 200:
                cache_reclaimed += int((r.json() or {}).get("SpaceReclaimed") or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_build_cache_prune_failed", filter=flt, error=str(exc)[:200])

    for role in ("catalog", "maya-catalog-probe"):
        try:
            r = await _get(
                "/containers/json",
                all="true",
                filters=json.dumps({"label": [f"{LABEL_ROLE}={role}"]}),
            )
            if r.status_code == 200:
                for c in r.json() or []:
                    if c.get("State") != "running" and c.get("Id"):
                        await _remove(c["Id"])
                        removed_probes += 1
        except Exception:  # noqa: BLE001
            pass

    if images_reclaimed or cache_reclaimed or removed_probes:
        logger.info(
            "strata_build_garbage_pruned",
            images_reclaimed_mb=round(images_reclaimed / (1024 * 1024), 1),
            cache_reclaimed_mb=round(cache_reclaimed / (1024 * 1024), 1),
            removed_probes=removed_probes,
        )
    return {
        "images_reclaimed_bytes": images_reclaimed,
        "cache_reclaimed_bytes": cache_reclaimed,
        "removed_probes": removed_probes,
    }


async def prune_repo_images(
    repo: str,
    *,
    keep_image: str | None = None,
    active_container: dict | None = None,
    version_label: str = LABEL_VERSION,
) -> list[str]:
    """Remove older ``<repo>:<tag>`` images while protecting the active image & :current.

    When ``keep_image`` is None (startup sweep), preserves both ``:current`` and the
    active version tag on the active image ID so older releases are cleaned safely.
    """
    keep_tags = {f"{repo}:{CURRENT_TAG}"}
    if keep_image:
        keep_tags.add(keep_image)
    keep_ids: set[str] = set()
    removed: list[str] = []
    try:
        for ref in list(keep_tags):
            info = await _image(ref)
            if info and info.get("Id"):
                keep_ids.add(info["Id"])
                if not keep_image:
                    labels = (info.get("Config") or {}).get("Labels") or {}
                    ver = labels.get(version_label) or labels.get(OCI_VERSION_LABEL)
                    if ver:
                        keep_tags.add(f"{repo}:{ver}")
                        keep_tags.add(f"{repo}:{ver}-src")
        if active_container:
            if active_container.get("ImageID"):
                keep_ids.add(active_container["ImageID"])
            c_img = active_container.get("Image") or ""
            if c_img.startswith(f"{repo}:"):
                keep_tags.add(c_img)
            c_labels = active_container.get("Labels") or {}
            ver = c_labels.get(version_label) or c_labels.get(OCI_VERSION_LABEL)
            if ver:
                keep_tags.add(f"{repo}:{ver}")
                keep_tags.add(f"{repo}:{ver}-src")

        r = await _get("/images/json", filters=json.dumps({"reference": [repo]}))
        if r.status_code != 200:
            return removed
        for img in r.json() or []:
            img_id = img.get("Id") or ""
            tags = [t for t in (img.get("RepoTags") or []) if t and t.startswith(f"{repo}:")]
            if not keep_image and img_id in keep_ids:
                # Startup sweep: keep all version tags currently pointing to the active image ID.
                continue
            for tag in tags:
                if tag in keep_tags:
                    continue
                dr = await _delete(f"/images/{tag}")
                if dr.status_code in (200, 204):
                    removed.append(tag)
            if img_id and img_id not in keep_ids and not any(t in keep_tags for t in tags):
                dr = await _delete(f"/images/{img_id}")
                if dr.status_code in (200, 204) and not tags:
                    removed.append(img_id[:19])
        if removed:
            logger.info(
                "repo_old_images_pruned", repo=repo, removed=removed, kept=sorted(keep_tags)
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("repo_old_images_prune_failed", repo=repo, error=str(exc)[:300])
    return removed


async def _prune_old_images(keep_image: str | None = None) -> list[str]:
    """Remove older ``ai-workspace/strata:<tag>`` images after a successful upgrade."""
    container = await strata_manager._find_container()
    return await prune_repo_images(
        IMAGE_REPO, keep_image=keep_image, active_container=container, version_label=LABEL_VERSION
    )


async def _finish(image: str, then: str) -> None:
    """Point :current at ``image`` and put the server on it (create it for an install)."""
    built = await _image(image)
    entrypoint = ((built or {}).get("Config") or {}).get("Entrypoint")
    if built is not None and entrypoint != SUPPORTED_ENTRYPOINT:
        labels = (built.get("Config") or {}).get("Labels") or {}
        version = labels.get(OCI_VERSION_LABEL) or labels.get(LABEL_VERSION) or image
        raise StrataError(UNSUPPORTED_LAYOUT.format(version=version))
    _ok(
        await _post(f"/images/{image}/tag", repo=IMAGE_REPO, tag=CURRENT_TAG),
        "tag",
        201,
        200,
    )
    if await strata_manager._find_container() is None:
        await create_server(image)
    else:
        await recreate_server(image=image)
    builder = await _by_role("builder")
    if builder:
        await _remove(builder["Id"])
    _clear_job_error()
    await _prune_old_images(image)
    await prune_build_artifacts(prune_regular_cache=True)
    logger.info("strata_image_applied", image=image, then=then)
    await refresh_catalog()


_watcher: asyncio.Task | None = None


def watch() -> None:
    """Finish a running build in the background, even with nobody on the page."""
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
                logger.warning("strata_build_watch_failed", error=str(exc)[:200])
            await asyncio.sleep(20)

    try:
        _watcher = asyncio.get_running_loop().create_task(_loop())
    except RuntimeError:
        _watcher = None


async def resume() -> None:
    """At startup: watch an unfinished build, or sweep leftover old images/cache."""
    try:
        if await _by_role("builder"):
            watch()
        else:
            await _prune_old_images()
            await prune_build_artifacts(prune_regular_cache=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_build_resume_failed", error=str(exc)[:200])


async def start_update(
    *,
    from_source: bool = False,
    prefer_prebuilt: bool = False,
    archs: str | None = None,
) -> dict:
    """Build or pull the newest release and put the server on it."""
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    container = await strata_manager._find_container()
    if container is None:
        raise StrataError(strata_manager.NOT_INSTALLED)
    if from_source:
        target = latest.get("version")
        if not target:
            raise StrataError("Не удалось определить последнюю версию Strata в GitHub")
        return await start_build(
            version=target,
            commit=latest.get("commit") or "",
            then="apply",
            method="source",
            archs=archs,
        )
    current = await server_version(container)
    if prefer_prebuilt:
        pub = latest.get("published_version")
        if not pub:
            raise StrataError(
                NO_IMAGE_YET.format(version=latest["version"], flavor=latest.get("flavor") or "")
            )
        if current and version_tuple(current.get("version")) >= version_tuple(pub):
            raise StrataError(
                f"Последний готовый образ в GHCR ({pub}) уже установлен; "
                f"для {latest.get('version')} готового образа в GHCR пока нет"
            )
        commit = latest.get("image_commit") or "" if pub == latest.get("image_version") else ""
        return await start_build(version=pub, commit=commit, then="apply", method="pull")
    target = latest.get("image_version")
    if not target:
        raise StrataError(
            NO_IMAGE_YET.format(version=latest["version"], flavor=latest.get("flavor") or "")
        )
    if current and version_tuple(current.get("version")) >= version_tuple(target):
        if version_tuple(target) < version_tuple(latest["version"]):
            raise StrataError(
                NO_IMAGE_YET.format(version=latest["version"], flavor=latest.get("flavor") or "")
            )
        raise StrataError(f"Уже установлена последняя версия {current.get('version')}")
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="apply",
        method=latest.get("install_method") or "pull",
    )


async def install_server(*, from_source: bool = False, archs: str | None = None) -> dict:
    """From scratch: the image (pulled, feed-assembled, or source-compiled) and its container."""
    if await strata_manager._find_container():
        raise StrataError("Strata уже установлена")
    if not from_source:
        existing = await _image(f"{IMAGE_REPO}:{CURRENT_TAG}")
        if existing:
            await create_server(f"{IMAGE_REPO}:{CURRENT_TAG}")
            await refresh_catalog()
            return {"built": True}
    latest = await latest_release(force=True)
    if latest.get("error"):
        raise StrataError(latest["error"])
    if from_source:
        target = latest.get("version")
        if not target:
            raise StrataError("Не удалось определить последнюю версию Strata в GitHub")
        return await start_build(
            version=target,
            commit=latest.get("commit") or "",
            then="create",
            method="source",
            archs=archs,
        )
    target = latest.get("image_version")
    if not target:
        raise StrataError(
            NO_IMAGE_YET.format(version=latest["version"], flavor=latest.get("flavor") or "")
        )
    return await start_build(
        version=target,
        commit=latest.get("image_commit") or "",
        then="create",
        method=latest.get("install_method") or "pull",
    )


# ── The server container ────────────────────────────────────────────────────


def _memory(host: dict, memory: int) -> dict:
    out = dict(host)
    out["Memory"] = memory
    # No swap beside the limit: experts swapped out are slower than the SSD
    # path, and the reserve is about leaving RAM to the rest of the server.
    out["MemorySwap"] = memory if memory else 0
    return out


def _extra_bind_from_self(me: dict | None = None) -> str | None:
    """Return host:container bind spec for /mnt/scratch-nvme when mounted on backend."""
    target = "/mnt/scratch-nvme"
    for m in (me or {}).get("Mounts") or []:
        if m.get("Destination") == target and m.get("Source"):
            return f"{m['Source']}:{target}"
    if os.path.isdir(target):
        return f"{target}:{target}"
    return None


def _ensure_extra_bind(host: dict, extra_bind: str | None) -> dict:
    if not extra_bind:
        return host
    target = extra_bind.split(":", 1)[1]
    has_mount = any(
        (m.get("Target") == target) for m in (host.get("Mounts") or []) if isinstance(m, dict)
    )
    binds = list(host.get("Binds") or [])
    has_bind = any(
        isinstance(b, str) and len(b.split(":")) >= 2 and b.split(":")[1] == target for b in binds
    )
    if has_mount or has_bind:
        return host
    out = dict(host)
    out["Binds"] = [*binds, extra_bind]
    return out


async def _spec_from(info: dict, *, image: str, memory: int) -> dict:
    cfg = info.get("Config") or {}
    old_image = await _image(info.get("Image") or "") or {}
    new_image = await _image(image)
    if not new_image:
        raise StrataError(f"Образ {image} не найден")
    labels = {
        k: v
        for k, v in (cfg.get("Labels") or {}).items()
        if k.startswith("com.docker.compose.") or k.startswith("aiw.")
    }
    labels["com.docker.compose.image"] = new_image["Id"]
    labels[LABEL_ROLE] = "server"
    short = (info.get("Id") or "")[:12]
    networks = {
        name: {"Aliases": [a for a in (ep.get("Aliases") or []) if a != short]}
        for name, ep in ((info.get("NetworkSettings") or {}).get("Networks") or {}).items()
    }
    env = _user_env(cfg.get("Env") or [], (old_image.get("Config") or {}).get("Env") or [])
    host = _memory(info.get("HostConfig") or {}, memory)
    try:
        extra_bind = _extra_bind_from_self(await _self())
    except StrataError:
        extra_bind = _extra_bind_from_self(None)
    host = _ensure_extra_bind(host, extra_bind)
    host["ShmSize"] = max(int(host.get("ShmSize") or 0), SHM_BYTES)
    return {
        "Image": image,
        "Env": [e for e in env if e.split("=", 1)[0] not in LEGACY_ENV],
        "Labels": labels,
        "ExposedPorts": cfg.get("ExposedPorts") or {"8080/tcp": {}},
        "Entrypoint": SERVER_ENTRYPOINT,
        "Cmd": [ENTRYPOINT_SCRIPT],
        "StopTimeout": max(int(cfg.get("StopTimeout") or 0), STOP_TIMEOUT_S),
        "HostConfig": host,
        "NetworkingConfig": {"EndpointsConfig": networks},
    }


async def recreate_server(
    *, image: str | None = None, memory=_UNSET, start: bool | None = None
) -> None:
    """The server container again, on ``image`` and/or with a new memory limit.

    Its own settings are kept; ``start`` None keeps whether it was running.
    The old one is renamed aside first and removed only once the new one is
    created (and started), so a failure puts it back as it was.
    """
    c = await strata_manager._find_container()
    if c is None:
        raise StrataError(strata_manager.NOT_INSTALLED)
    info = await _inspect(c["Id"])
    was_running = bool((info.get("State") or {}).get("Running"))
    mem = wanted_memory_bytes() if memory is _UNSET else int(memory)
    spec = await _spec_from(info, image=image or info["Config"]["Image"], memory=mem)
    name = info["Name"].lstrip("/")
    run = was_running if start is None else start
    if was_running:
        await strata_manager._container_action("stop", timeout=60)
    retired = f"{name}-retired-{int(time.time())}"
    _ok(await _post(f"/containers/{c['Id']}/rename", name=retired), "rename", 204)
    new_id = None
    try:
        new_id = _ok(await _post("/containers/create", json_body=spec, name=name), "create").json()[
            "Id"
        ]
        if run:
            strata_manager.apply_runtime_keys()
            _ok(await _post(f"/containers/{new_id}/start"), "start", 204, 304)
    except Exception:
        if new_id:
            await _remove(new_id)
        await _post(f"/containers/{c['Id']}/rename", name=name)
        if was_running:
            await _post(f"/containers/{c['Id']}/start")
        raise
    await _remove(c["Id"])
    logger.info("strata_server_recreated", image=spec["Image"], memory=mem, running=run)


async def create_server(image: str) -> None:
    """A new server container (stopped): the compose service's settings, from the backend's own."""
    me = await _self()
    project = _project_name(me)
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
            f"У бэкенда нет тома Strata ({settings.strata_data_dir}). Пересоберите стек — том "
            "strata_data подключается к бэкенду в infra/docker-compose.yml."
        )
    nets = list(((me.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    network = next((n for n in nets if n.endswith("_app")), nets[0] if nets else None)
    me_labels = (me.get("Config") or {}).get("Labels") or {}
    name = f"{project}-strata-1"
    labels = {
        "com.docker.compose.project": project,
        "com.docker.compose.service": settings.strata_service_name,
        "com.docker.compose.container-number": "1",
        "com.docker.compose.oneoff": "False",
        LABEL_ROLE: "server",
    }
    for key in (
        "com.docker.compose.project.config_files",
        "com.docker.compose.project.working_dir",
    ):
        if key in me_labels:
            labels[key] = me_labels[key]
    key = settings.strata_api_key or ""
    # Without a key the server answers anyone who reaches the port: keep it local.
    bind = settings.strata_bind if key else "127.0.0.1"
    env = [
        "NVIDIA_VISIBLE_DEVICES=all",
        "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
        f"FAMILY={strata_manager.DEFAULT_FAMILY}",
        f"MODEL={strata_manager.DEFAULT_QUANT}",
        f"CONTEXT={strata_manager.DEFAULT_CONTEXT}",
        "VISION=yes",
        "PORT=8080",
        f"API_KEY={key}",
    ]
    extra_bind = _extra_bind_from_self(me)
    host = {
        "Binds": [f"{volume}:/data", *([extra_bind] if extra_bind else [])],
        "Runtime": "nvidia",
        "Ulimits": [{"Name": "memlock", "Soft": -1, "Hard": -1}],
        "ShmSize": SHM_BYTES,
        "PortBindings": {
            "8080/tcp": [{"HostIp": bind, "HostPort": str(settings.strata_host_port)}]
        },
        "ExtraHosts": ["host-gateway:host-gateway"],
        "RestartPolicy": {"Name": "no"},
    }
    spec = {
        "Image": image,
        "Env": env,
        "Labels": labels,
        "ExposedPorts": {"8080/tcp": {}},
        "Entrypoint": SERVER_ENTRYPOINT,
        "Cmd": [ENTRYPOINT_SCRIPT],
        "StopTimeout": STOP_TIMEOUT_S,
        "HostConfig": _memory(host, wanted_memory_bytes()),
        "NetworkingConfig": {
            "EndpointsConfig": {network: {"Aliases": [settings.strata_service_name, name]}}
            if network
            else {}
        },
    }
    _ok(await _post("/containers/create", json_body=spec, name=name), "create")
    gpu_runtime.set_owner(gpu_runtime.OLLAMA)
    logger.info("strata_server_created", image=image, name=name, volume=volume)


async def _memory_matches(container_id: str) -> bool:
    info = await _inspect(container_id)
    cmd = (info.get("Config") or {}).get("Cmd")
    if isinstance(cmd, list) and cmd != [ENTRYPOINT_SCRIPT]:
        return False
    return int((info.get("HostConfig") or {}).get("Memory") or 0) == wanted_memory_bytes()


async def start_server() -> None:
    """Start the server; a container with a stale memory limit is recreated first."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle

    c = await strata_manager._find_container()
    if c is None:
        raise StrataError(strata_manager.NOT_INSTALLED)
    # Strata, Project Maya, and Seppia share the GPU and published LAN port (8090).
    mc = await maya_lifecycle.find_container()
    if mc and mc.get("State") == "running":
        await maya_lifecycle.stop_server()
    await seppia_lifecycle.stop_server()
    if not await _memory_matches(c["Id"]):
        await recreate_server(start=True)
        return
    await strata_manager._container_action("start")


async def restart_server() -> None:
    c = await strata_manager._find_container()
    if c is None:
        raise StrataError(strata_manager.NOT_INSTALLED)
    if not await _memory_matches(c["Id"]):
        await recreate_server(start=True)
        return
    await strata_manager._container_action("restart", timeout=60)


async def apply_memory_limit() -> bool:
    """After the reserve changed: recreate now if needed (keeps it running). True if recreated."""
    c = await strata_manager._find_container()
    if c is None or await _memory_matches(c["Id"]):
        return False
    await recreate_server()
    return True


# ── Side download ───────────────────────────────────────────────────────────


async def run_installer(vid: str, env_file: str) -> None:
    """Strata's setup for ``vid`` in a one-shot container beside the server."""
    server = await strata_manager._find_container()
    if server is None:
        raise StrataError(strata_manager.NOT_INSTALLED)
    old = await _by_role("installer")
    if old:
        if old.get("State") == "running":
            raise StrataError("Скачивание уже идёт")
        await _remove(old["Id"])
    info = await _inspect(server["Id"])
    cfg = info.get("Config") or {}
    image_env = ((await _image(info.get("Image") or "")) or {}).get("Config", {}).get("Env") or []
    hc = info.get("HostConfig") or {}
    nets = list(((info.get("NetworkSettings") or {}).get("Networks") or {}).keys())
    name = info["Name"].lstrip("/").rsplit("-", 1)[0] + "-installer"
    try:
        extra_bind = _extra_bind_from_self(await _self())
    except StrataError:
        extra_bind = _extra_bind_from_self(None)
    installer_host = _ensure_extra_bind(
        {
            "Binds": hc.get("Binds"),
            "Mounts": hc.get("Mounts"),
            # setup reads the card (nvidia-smi) to size the run config.
            "Runtime": hc.get("Runtime"),
            "DeviceRequests": hc.get("DeviceRequests"),
            "NetworkMode": nets[0] if nets else "bridge",
        },
        extra_bind,
    )
    spec = {
        "Image": cfg.get("Image"),
        "Env": [
            *[
                e
                for e in _user_env(cfg.get("Env") or [], image_env)
                if not e.startswith("AIW_ENV_FILE=")
            ],
            f"AIW_ENV_FILE={env_file}",
        ],
        "Labels": {LABEL_ROLE: "installer", LABEL_VARIANT: vid},
        "Entrypoint": SERVER_ENTRYPOINT,
        "Cmd": [ENTRYPOINT_SCRIPT],
        "HostConfig": installer_host,
    }
    created = _ok(
        await _post("/containers/create", json_body=spec, name=name), "create installer"
    ).json()
    _ok(await _post(f"/containers/{created['Id']}/start"), "start installer", 204, 304)


async def installer_status() -> dict | None:
    """The side download: {variant, stage: downloading|done|failed, log_tail}.

    A finished one is removed here: its result is the variant's run config on
    the volume, which the quant list shows as downloaded.
    """
    c = await _by_role("installer")
    if not c:
        return None
    vid = (c.get("Labels") or {}).get(LABEL_VARIANT)
    info = await _inspect(c["Id"])
    state = info.get("State") or {}
    if state.get("Running"):
        stage = "downloading"
    elif state.get("ExitCode") == 0 and vid in strata_manager.installed_quants():
        try:
            sv = await server_version()
            ver = (sv or {}).get("version")
            if ver and vid:
                strata_manager.mark_model_files_refreshed(
                    vid, strata_manager.current_engine_revision(vid, strata_ver=ver)
                )
        except Exception:  # noqa: BLE001
            pass
        await _remove(c["Id"])
        return None
    else:
        stage = "failed"
    try:
        logs = await strata_manager.log_tail(14 if stage == "downloading" else 30, c["Id"])
    except Exception:  # noqa: BLE001
        logs = []
    size_gb = strata_manager._size_on_disk_gb(vid) if vid in strata_manager.QUANTS else None
    need_gb = strata_manager.disk_need_gb(vid) if vid in strata_manager.QUANTS else None
    metrics = (
        strata_manager.installer_progress_metrics(
            size_gb, need_gb, state.get("StartedAt"), sample_key=f"strata:{c['Id']}"
        )
        if stage == "downloading"
        else {"progress_pct": None, "speed_mb_s": None, "eta_s": None}
    )
    return {
        "variant": vid,
        "engine": "strata",
        "stage": stage,
        "substage": "downloading" if stage == "downloading" else None,
        "exit_code": state.get("ExitCode"),
        "size_on_disk_gb": size_gb,
        "disk_need_gb": need_gb,
        **metrics,
        "log_tail": logs,
    }


async def installer_variant() -> str | None:
    """The variant a side download is fetching right now (None: none running)."""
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
        await _post(f"/containers/{c['Id']}/stop", t="10")
    await _remove(c["Id"])


# ── Uninstall ───────────────────────────────────────────────────────────────

_DATA_ITEMS = ("Strata-data", "install", "state", "home", "models", "packs", "mtp", "config")
_DATA_FILES = (
    strata_manager.ENV_FILE_NAME,
    strata_manager.INSTALL_ENV_FILE_NAME,
    strata_manager.RUNTIME_FILE_NAME,
)


async def uninstall(*, wipe_models: bool) -> dict:
    """Remove the containers and images; with ``wipe_models`` also the downloaded models.

    The caller has already given the GPU back to Ollama (and the slots).
    The volume itself stays (the backend mounts it); without ``wipe_models``
    a later install finds the models and starts without a download.
    """
    for role in ("installer", "builder"):
        c = await _by_role(role)
        if c:
            await _remove(c["Id"])
    server = await strata_manager._find_container()
    if server:
        if server.get("State") == "running":
            await strata_manager._container_action("stop", timeout=60)
        await _remove(server["Id"])
    gpu_runtime.set_owner(gpu_runtime.OLLAMA)
    removed_images = []
    filters = json.dumps({"reference": [IMAGE_REPO]})
    r = await _get("/images/json", filters=filters)
    for img in r.json() if r.status_code == 200 else []:
        d = await _delete(f"/images/{img['Id']}", force="true")
        if d.status_code == 200:
            removed_images += img.get("RepoTags") or [img["Id"][:19]]
    await prune_build_artifacts(prune_regular_cache=True)
    freed = 0.0
    if wipe_models:
        root = strata_manager.data_dir()
        for item in _DATA_ITEMS:
            path = root / item
            if path.is_symlink():  # /data/models -> Strata-data/models after the 0.2 move
                path.unlink()
                continue
            size = strata_manager._dir_size_gb(path) or 0.0
            try:
                shutil.rmtree(path)
                freed += size
            except FileNotFoundError:
                pass
            except PermissionError as exc:
                raise StrataError(f"Нет прав на удаление {path}") from exc
        for name in _DATA_FILES:
            (root / name).unlink(missing_ok=True)
        extra_strata = strata_manager.extra_strata_data_dir()
        if extra_strata.is_dir():
            freed += strata_manager._dir_size_gb(extra_strata) or 0.0
            try:
                shutil.rmtree(extra_strata)
            except OSError:
                pass
    try:
        strata_manager.set_switch_revision(None)
        strata_manager.set_switch_tasks({})
    except Exception:  # noqa: BLE001
        pass
    logger.info(
        "strata_uninstalled", images=removed_images, wipe_models=wipe_models, freed_gb=freed
    )
    return {"removed_images": removed_images, "freed_gb": round(freed, 1)}
