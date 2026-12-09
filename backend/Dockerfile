# ── Stage 1: Build libredwg (dwg2dxf binary) ─────────────────────────────────
FROM python:3.12-slim AS libredwg-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential autoconf automake libtool pkg-config \
    libpcre2-dev curl ca-certificates xz-utils \
    && rm -rf /var/lib/apt/lists/*

# libredwg 0.13.4 — open-source DWG→DXF converter (~90% entity coverage)
RUN curl -fsSL \
    "https://github.com/LibreDWG/libredwg/releases/download/0.13.4/libredwg-0.13.4.tar.xz" \
    -o /tmp/libredwg.tar.xz \
    && tar xJf /tmp/libredwg.tar.xz -C /tmp \
    && cd /tmp/libredwg-0.13.4 \
    && ./configure \
        --prefix=/opt/libredwg \
        --disable-bindings \
        --disable-docs \
        --disable-python \
        --disable-perl \
        --disable-static \
        --with-dxf-precision=rfc \
    && make -j"$(nproc)" \
    && make install-strip \
    && rm -rf /tmp/libredwg*

# ── Stage 1b: Build aidocs_fastcore PyO3 wheel (Packages R1/R2/R3b) ──────────
FROM libredwg-builder AS rust-builder

COPY --from=ghcr.io/astral-sh/uv:0.10.0 /uv /uvx /bin/

ENV CARGO_HOME=/root/.cargo \
    RUSTUP_HOME=/root/.rustup \
    PATH="/root/.cargo/bin:$PATH" \
    PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1

RUN curl -fsSL "https://static.rust-lang.org/rustup/dist/x86_64-unknown-linux-gnu/rustup-init" -o /tmp/rustup-init \
    && chmod +x /tmp/rustup-init \
    && /tmp/rustup-init -y --default-toolchain stable --profile minimal \
    && rm -f /tmp/rustup-init

WORKDIR /build/aidocs_fastcore
COPY rust/aidocs_fastcore/Cargo.toml rust/aidocs_fastcore/pyproject.toml ./
COPY rust/aidocs_fastcore/src ./src

RUN --mount=type=cache,target=/root/.cargo/registry \
    --mount=type=cache,target=/root/.cargo/git \
    --mount=type=cache,target=/build/aidocs_fastcore/target \
    uvx maturin build --release --interpreter python3 --out /wheels

# ── Stage 2: Runtime image ────────────────────────────────────────────────────
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10.0 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Runtime deps: libxml2 for lxml, libglib for cairosvg, libffi for cryptography,
# tesseract-ocr(+rus) for pytesseract (drawing balloon OCR, text-preserving edits)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl libxml2 libglib2.0-0 libcairo2 libpango-1.0-0 libpangocairo-1.0-0 \
    gosu tesseract-ocr tesseract-ocr-rus \
    fonts-dejavu-core \
    unar \
    && rm -rf /var/lib/apt/lists/*

# Copy libredwg runtime: binaries + shared library
COPY --from=libredwg-builder /opt/libredwg/bin/dwg2dxf /usr/local/bin/dwg2dxf
COPY --from=libredwg-builder /opt/libredwg/bin/dxf2dwg /usr/local/bin/dxf2dwg
COPY --from=libredwg-builder /opt/libredwg/lib/libredwg.so* /usr/local/lib/
RUN ldconfig

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
COPY --from=rust-builder /wheels /tmp/wheels
RUN uv pip install --python /opt/venv/bin/python --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/backups /releases /lora-data /strata-data \
    && chown -R appuser:appuser /app /releases /lora-data /strata-data
# /strata-data: a fresh named volume takes this mountpoint's owner, so on a
# new server the backend can write Strata's settings before Strata ever ran
# (the strata container then shares the volume with group 10001).

RUN chmod +x entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
# --proxy-headers alone is not enough: uvicorn trusts X-Forwarded-* only from
# 127.0.0.1 by default, and Traefik reaches this container from the docker
# network. Without the allow-list every redirect (any trailing-slash 307) came
# back as http:// on an https site, and the browser's CSP blocked it — the
# drawings picker on /technology/new never loaded because of exactly this.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000",      "--proxy-headers", "--forwarded-allow-ips", "*"]
