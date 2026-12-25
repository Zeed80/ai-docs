# Isolated FreeCAD 1.1.x sandbox for LLM-generated Part Python scripts.
# Runs on an internal-only Docker network (freecad_sandbox) with read-only rootfs,
# non-root user, and no DB/MinIO/internet access.
FROM debian:sid@sha256:7469781d68f44940c9494eeba6e7ab89063947f794320d61c193bf027aeb7761

ARG DEBIAN_SNAPSHOT_URL=http://snapshot.debian.org/archive/debian/20261213T000000Z

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/freecad-home \
    PYTHONPATH=/usr/lib/freecad-python3/lib

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    set -eux; \
    PKGS="ca-certificates freecad-common=1.1.4+dfsg-1 freecad-python3=1.1.4+dfsg-1 python3-venv"; \
    rm -rf /etc/apt/sources.list.d/* /var/lib/apt/lists/*; \
    printf 'deb http://deb.debian.org/debian sid main\n' > /etc/apt/sources.list; \
    if ! (apt-get update && apt-get install -y --no-install-recommends $PKGS); then \
        rm -rf /var/lib/apt/lists/*; \
        printf 'deb %s sid main\n' "${DEBIAN_SNAPSHOT_URL}" > /etc/apt/sources.list; \
        apt-get -o Acquire::Check-Valid-Until=false -o Acquire::http::Pipeline-Depth=0 -o Acquire::Retries=8 update; \
        apt-get -o Acquire::Check-Valid-Until=false -o Acquire::http::Pipeline-Depth=0 -o Acquire::Retries=8 install -y --no-install-recommends $PKGS; \
    fi; \
    dpkg -s freecad-common freecad-python3 >/dev/null; \
    rm -rf /var/lib/apt/lists/*

RUN python3 -m venv --system-site-packages /opt/runner \
    && /opt/runner/bin/pip install --no-cache-dir \
        "fastapi==0.115.*" "uvicorn==0.34.*" "pydantic==2.*"

WORKDIR /app
COPY runner.py harness.py session_worker.py /app/

RUN python3 -c "import FreeCAD, Part; print(FreeCAD.Version())" \
    && groupadd --gid 10002 cadrunner \
    && useradd --uid 10002 --gid 10002 --create-home --shell /usr/sbin/nologin cadrunner \
    && chown -R cadrunner:cadrunner /app

USER cadrunner
EXPOSE 8095

CMD ["/opt/runner/bin/python", "-m", "uvicorn", "runner:app", "--host", "0.0.0.0", "--port", "8095", "--workers", "1"]
