# FreeCAD 1.1.x — deliberately NOT the distribution's "stable" 1.0.
#
# Ubuntu 22.04 ships 0.19, which is what this image ran for a long time. Two
# things forced the move: 0.19 has no DrawComplexSection at all, so a stepped
# or offset section — the ordinary case on a real ЕСКД sheet — cannot be
# produced; and 0.19 stopped receiving fixes years ago.
#
# The obvious upgrade target, Debian stable's 1.0.0, was measured and REJECTED:
# headless it computes NO view geometry whatsoever (zero edges from a view that
# both 0.19 and 1.1.1 project fine), and neither KeepUpdated nor a forced
# recompute helps. That is invisible in the changelogs and only shows up by
# running it, so it is recorded here.
#
# 1.1 also brings the API this project was hand-writing: makeGeomHatch,
# makeDistanceDim/makeExtentDim, and findOuterWire/edgeWalker/findShapeOutline
# — the wire ordering the /drawing endpoint had to implement itself.
#
# sid is a rolling repository, so the packages are pinned; without that a
# rebuild silently drifts to whatever sid holds that day.
FROM debian:sid@sha256:7469781d68f44940c9494eeba6e7ab89063947f794320d61c193bf027aeb7761

ARG DEBIAN_SNAPSHOT_URL=http://snapshot.debian.org/archive/debian/20261201T000000Z

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/freecad-home \
    PYTHONPATH=/usr/lib/freecad-python3/lib

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    set -eux; \
    PKGS="ca-certificates freecad-common=1.1.3+dfsg-3 freecad-python3=1.1.3+dfsg-3+b4 python3-venv"; \
    rm -rf /etc/apt/sources.list.d/* /var/lib/apt/lists/*; \
    printf 'deb http://deb.debian.org/debian forky main\n' > /etc/apt/sources.list; \
    if ! (apt-get update && apt-get install -y --no-install-recommends $PKGS); then \
        rm -rf /var/lib/apt/lists/*; \
        printf 'deb %s forky main\n' "${DEBIAN_SNAPSHOT_URL}" > /etc/apt/sources.list; \
        apt-get -o Acquire::Check-Valid-Until=false -o Acquire::http::Pipeline-Depth=0 -o Acquire::Retries=8 update; \
        apt-get -o Acquire::Check-Valid-Until=false -o Acquire::http::Pipeline-Depth=0 -o Acquire::Retries=8 install -y --no-install-recommends $PKGS; \
    fi; \
    dpkg -s freecad-common freecad-python3 >/dev/null; \
    rm -rf /var/lib/apt/lists/*

RUN python3 -m venv --system-site-packages /opt/cad-kernel \
    && /opt/cad-kernel/bin/pip install --no-cache-dir \
        "fastapi==0.115.*" "uvicorn==0.34.*" "pydantic==2.*"

WORKDIR /app
COPY server.py step_canonical.py /app/

RUN python3 -c "import FreeCAD, Part, TechDraw; print(FreeCAD.Version())" \
    && groupadd --gid 10001 cadkernel \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin cadkernel \
    && chown -R cadkernel:cadkernel /app

USER cadkernel
EXPOSE 8092

CMD ["/opt/cad-kernel/bin/python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8092", "--workers", "1"]
