# ── Stage 1: Build static musl Rust binary (E27/E29 + wasmi plugin host) ──────
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

ENV CARGO_HOME=/root/.cargo \
    RUSTUP_HOME=/root/.rustup \
    PATH="/root/.cargo/bin:$PATH"

RUN curl -fsSL "https://static.rust-lang.org/rustup/dist/x86_64-unknown-linux-gnu/rustup-init" -o /tmp/rustup-init \
    && chmod +x /tmp/rustup-init \
    && /tmp/rustup-init -y --default-toolchain stable --profile minimal -t x86_64-unknown-linux-musl \
    && rm -f /tmp/rustup-init

WORKDIR /build
COPY Cargo.toml ./
COPY src ./src

RUN --mount=type=cache,target=/root/.cargo/registry \
    --mount=type=cache,target=/root/.cargo/git \
    --mount=type=cache,target=/build/target \
    cargo build --release --target x86_64-unknown-linux-musl \
    && mkdir -p /out \
    && cp /build/target/x86_64-unknown-linux-musl/release/agent-script-supervisor /out/agent-script-supervisor

# ── Stage 2: Minimal scratch runtime (~5 MB, zero shell / zero Python) ────────
FROM scratch

COPY --from=builder /out/agent-script-supervisor /agent-script-supervisor

EXPOSE 8078

ENTRYPOINT ["/agent-script-supervisor"]
