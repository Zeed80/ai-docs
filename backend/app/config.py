import functools
import importlib.util

from pydantic_settings import BaseSettings

_PG_SCHEMES = (
    "postgresql+asyncpg://",
    "postgresql+psycopg2://",
    "postgresql+psycopg://",
    "postgresql://",
)


@functools.lru_cache(maxsize=1)
def sync_pg_scheme() -> str:
    """Return SQLAlchemy sync PostgreSQL scheme, preferring psycopg v3 with psycopg2 fallback."""
    if importlib.util.find_spec("psycopg") is not None:
        return "postgresql+psycopg"
    return "postgresql+psycopg2"


def _normalize_pg_scheme(url: str, target_scheme: str) -> str:
    for prefix in _PG_SCHEMES:
        if url.startswith(prefix):
            return f"{target_scheme}://{url[len(prefix) :]}"
    return url


def to_sync_db_url(url: str) -> str:
    """Normalize a PostgreSQL URL to the active synchronous SQLAlchemy driver scheme."""
    return _normalize_pg_scheme(url, sync_pg_scheme())


def to_async_db_url(url: str) -> str:
    """Normalize a PostgreSQL URL to the asyncpg SQLAlchemy driver scheme."""
    return _normalize_pg_scheme(url, "postgresql+asyncpg")


class Settings(BaseSettings):
    # App
    app_env: str = "development"
    app_debug: bool = False
    app_secret_key: str = "dev-secret-key"
    # Comma-separated retired app_secret_key values kept decrypt-only during key rotation (SEC-04).
    app_previous_secret_keys: str = ""
    # The company's clock for "today"/"tomorrow" in plans (users.timezone is
    # mostly unset; the mail deploy defaults to the same zone).
    default_timezone: str = "Europe/Moscow"
    # E29: isolated script runs. Off until Gate C (E30 review); the planner
    # cannot emit "script" steps, so only an owner-built plan reaches them.
    # E33: model-chosen URLs leave only through the browser service's egress
    # proxy (public unicast only, connection pinned to the checked address).
    egress_proxy_url: str = "http://web-browser:8094"
    script_runs_enabled: bool = False
    script_supervisor_url: str = "http://agent-script-supervisor:8078"
    script_supervisor_key: str = ""
    app_log_level: str = "INFO"

    # Postgres
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "aiworkspace"
    postgres_password: str = "changeme"
    postgres_db: str = "aiworkspace"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def database_url_sync(self) -> str:
        return (
            f"{sync_pg_scheme()}://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # MinIO
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "changeme"
    minio_bucket: str = "documents"
    minio_secure: bool = False

    # Qdrant
    qdrant_url: str = "http://localhost:6333"

    # LoRA training (studio tab): shared volume between worker and trainer
    lora_data_dir: str = "/lora-data"
    # HuggingFace token forwarded to the trainer container (FLUX.2-dev is a
    # gated repo; klein/Qwen download without it).
    hf_token: str | None = None

    # Формат ответа модели: сколько раз переспрашивать ОДНУ модель, когда её
    # ответ не сошёлся со схемой. Переспрос по чертежу — это повторная отправка
    # картинки, то есть удвоение стоимости прохода; поэтому один, а не три.
    # Пер-запросное переопределение — `AIRequest.metadata["format_max_reasks"]`.
    ai_format_max_reasks: int = 1

    # Ollama
    ollama_url: str = "http://localhost:11434"
    # Дефолты — только реально используемые модели. gemma4 держалась здесь
    # ещё долго после перехода на qwen3.8: значения читают старые модули
    # напрямую, минуя каталог, поэтому мёртвый дефолт тут — не косметика.
    ollama_model_ocr: str = "qwen3.5:9b"
    ollama_model_reasoning: str = "qwen3.8:27b-131072"
    ollama_model_vlm: str = "qwen3.5:9b"  # Vision LM for drawing analysis

    # AI reasoning backend
    ai_reasoning_backend: str = "ollama"  # ollama | anthropic | openrouter
    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    deepseek_api_key: str = ""

    # CORS — restrict to frontend domain in production via CORS_ORIGINS env var
    cors_origins: str = "http://localhost:3000"
    frontend_url: str = "http://localhost:3000"

    # Proactive: hour (0–23, server tz) for the secretary morning briefing
    morning_briefing_hour: int = 8
    morning_briefing_enabled: bool = True

    # Security
    csrf_secret: str = "dev-csrf-secret"  # set to secrets.token_hex(32) in production
    rate_limit_login_per_minute: int = 30  # 30/min = 1 request per 2s; plenty for dev, still safe
    rate_limit_api_per_minute: int = 600  # 10 req/s per IP — generous for rich SPA polling
    csp_enabled: bool = False  # enable in production
    # Set to true only when the backend sits behind a trusted reverse proxy (Traefik/nginx)
    # that sets X-Forwarded-For. False by default to prevent IP spoofing via that header.
    trusted_proxy: bool = False
    # Qdrant vector store API key — required when QDRANT__SERVICE__API_KEY is set on the container
    qdrant_api_key: str = ""

    # Admin bootstrap — email of the first admin user (auto-promoted on first login if no admin exists)
    initial_admin_email: str = ""
    # One-time setup token for bootstrapping admin via API (invalidated after first use)
    setup_token: str = ""
    # Minimum number of active admins (prevents demoting the last admin)
    min_admin_count: int = 1

    # Signing key for backend-minted session tokens (QR-login). Falls back to
    # app_secret_key when empty; set a dedicated value in production to isolate the
    # session-signing secret from app_secret_key (Fernet) and to allow rotation.
    session_signing_key: str = ""
    # Lifetime of a QR-login session (minutes). Long by design: scanning a login
    # QR signs the phone in durably ("stays logged in"). Revoke anytime via
    # /api/admin/users/{sub}/revoke-sessions (bumps the per-user session epoch).
    # Default ≈ 10 years.
    # Lifetime (minutes) of sessions minted by QR-login / device quick-login.
    # Default 45 days (30-90 day production window); override via QR_LOGIN_SESSION_TTL_MINUTES.
    qr_login_session_ttl_minutes: int = 64_800

    # Internal service-to-service key used by the AI orchestrator and capability proxy.
    # Must be set to the same value in all services that need to call the backend API.
    agent_service_key: str = ""

    # Isolated executor for VLM-generated CAD-reading code (ezdxf/numpy
    # geometry scripts, infra/cad-code-runner): import allowlist, its own
    # internal-only network (this code runs once per digitization).
    cad_code_runner_url: str = "http://cad-code-runner:8078"

    # Auth (Authentik SSO)
    auth_enabled: bool = False  # set True in production
    authentik_url: str = "http://authentik-server:9000"  # internal Docker URL for JWKS/token
    # External URL for browser login redirects (same as authentik_url when not split-brain)
    authentik_external_url: str = ""
    authentik_slug: str = "ai-workspace"
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    # Lifetime of the httpOnly refresh-token cookie; matches the Authentik
    # provider's refresh_token_validity (days=30).
    oauth_refresh_cookie_days: int = 30
    # Service-account token for Authentik REST API (user provisioning)
    authentik_api_token: str = ""

    # SMTP
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "noreply@company.com"

    # Push notifications (self-hosted ntfy — no Google services).
    # Internal URL the backend POSTs to; external URL is what the mobile app subscribes to.
    ntfy_enabled: bool = False
    ntfy_url: str = "http://ntfy:80"  # internal publish endpoint
    ntfy_external_url: str = ""  # e.g. https://push.example.com (for the mobile app)
    ntfy_token: str = ""  # optional bearer token for ntfy auth

    # Mobile app APK distribution — directory served (without auth) at /download.
    releases_dir: str = "/releases"

    # Telegram
    telegram_bot_token: str = ""
    telegram_allowed_users: str = ""  # comma-separated int user IDs; empty = no whitelist
    telegram_notifications_chat_id: str = ""  # default chat for push notifications
    telegram_notifications_enabled: bool = False

    # llama.cpp server (optional embedded backend)
    # Defaults match docker-compose.yml values; env vars always win via Pydantic BaseSettings.
    llamacpp_url: str = "http://localhost:11436"  # override: LLAMACPP_URL=http://llama-server:8080
    llamacpp_model: str = "/models/model.gguf"
    llamacpp_ctx_size: int = 16384  # 16 384 / parallel(2) = 8 192 tokens per slot
    llamacpp_kv_cache_type: str = "q8_0"

    # Strata (Qwen3.8-Flash-Next split across GPU+RAM, OpenAI-compatible).
    # Optional compose service `strata` (profile "strata"); it owns the whole GPU
    # while running, so it is switched against GPU-Ollama, never run beside it.
    strata_url: str = "http://strata:8080"
    strata_api_key: str = ""
    strata_service_name: str = "strata"
    # The strata_data volume, mounted into the backend: install configs, model
    # files and the env file the container reads its quantization from.
    strata_data_dir: str = "/strata-data"
    # Address other machines on the LAN use (the published port), shown in
    # the UI next to the API key. Empty: not published.
    strata_public_url: str = ""
    # A container the backend creates (install/update from the panel): the
    # published LAN port.
    strata_bind: str = "0.0.0.0"
    strata_host_port: int = 8090
    # The ready-made image flavor: cuda13 needs NVIDIA driver 580+, cuda12 575+.
    strata_image_flavor: str = "cuda13"
    # Project Maya fork (mw00/project-maya): mutually exclusive GPU engine sharing
    # the strata_data volume (/data/Strata-data/models) for DeepSeek/GLM/MiniMax.
    maya_url: str = "http://maya:8080"
    maya_service_name: str = "maya"
    # Mutually exclusive with Strata: shares the same published LAN port (8090 / STRATA_PUBLIC_URL).
    maya_host_port: int = 8090
    maya_cuda_archs: str = "86"
    # Seppia (sfumato-ai/seppia): bare-metal C++20/CUDA engine mutually exclusive
    # with Strata and Project Maya, sharing strata_data (/data/Strata-data/models)
    # and LAN port 8090.
    seppia_url: str = "http://seppia:8080"
    seppia_service_name: str = "seppia"
    seppia_host_port: int = 8090
    seppia_cuda_archs: str = "86"

    # ComfyUI (image generation / editing — drawings studio). On-prem only.
    # Default targets the optional compose service; override: COMFYUI_URL=http://host:8188
    comfyui_url: str = "http://comfyui:8188"
    # Hard wall-clock ceiling for an active ComfyUI prompt (safely inside Celery
    # soft_time_limit=2400s). Active prompts in /queue keep running up to this cap.
    comfyui_timeout_s: float = 1800.0
    # Grace window before declaring a prompt lost when it vanishes from both
    # /queue and /history (e.g. ComfyUI service restarted mid-execution).
    comfyui_lost_prompt_timeout_s: float = 45.0
    # Плоский 2D-режим оцифровки схем и плоских чертежей (Unlimited-SVG в ComfyUI).
    unlimited_svg_checkpoint: str = "unlimited_svg_bf16.safetensors"
    unlimited_svg_timeout_s: float = 360.0
    # Оцифровка «по описанию»: грубый лист (основная линия тоньше, чем нужно
    # проверяльщикам) перед чтением увеличивается SeedVR2 в этом ComfyUI (план,
    # E17). Любой отказ — работа с исходником. CAD_AUTO_UPSCALE=false выключает.
    cad_auto_upscale: bool = True
    cad_upscale_timeout_s: float = 600.0
    # Спорные места проверки (фигура найдена, но слиплась или закрыта
    # размерами) перерисовываются FLUX.2 dev по вырезу и принимаются только
    # проверкой (план, E30b). CAD_REDRAW_DISPUTED=false выключает.
    cad_redraw_disputed: bool = True
    # Вопрос «напиши и исполни Python-скрипт профиля»: за 14 дней на стенде
    # 0 успешных из 99 (43 тайм-аута по 150 с, 56 падений скрипта) — съедал
    # ~3,5 мин бюджета чтения, и на реальных листах шёл 1 проход из 5.
    cad_geometry_code_pass: bool = False
    # Technical-drawing line vectorizer (infra/technical-vectorizer) —
    # vendored, openly-licensed (MPL-2.0), pretrained Deep Vectorization of
    # Technical Drawings model. Validated live (2026-07-11): zero-shot
    # recall +3.8..+23.5 points over CV baseline on real test photos. This
    # is the primary neural recognizer in arbitrate_recognition now.
    technical_vectorizer_url: str = "http://technical-vectorizer:8091"
    # Headless FreeCAD/OpenCascade service. The backend sends only a
    # human-confirmed feature tree; the kernel has no DB or object-storage access.
    cad_kernel_url: str = "http://cad-kernel:8092"
    # Isolated FreeCAD Part Python runner for the `cad_native` engine.
    cad_freecad_runner_url: str = "http://cad-freecad-runner:8095"
    # Multimodal embedding sidecar (Qwen3-VL-Embedding): pictures and text in
    # ONE vector space, which is what makes "find this tool by its photo" work.
    # Ollama cannot serve this — its embedding API takes `images` and ignores
    # them (measured on this stand), so the vector described the text alone.
    vl_embedding_url: str = "http://vl-embedding:8093"
    vl_embedding_timeout_seconds: float = 180.0
    # Qdrant collection for those vectors. Separate from `tool_catalog` on
    # purpose: a different model and a different dimension, and mixing them
    # would make every search silently compare incomparable vectors.
    vl_embedding_collection: str = "tool_catalog_visual"
    # EMG rollout: legacy drawing/spec APIs remain derived views until this
    # flag is enabled for the adaptive reader pipeline.
    emg_pipeline_enabled: bool = False
    emg_pipeline_profiles: str = "mechanical"

    def emg_enabled_for(self, profile: str) -> bool:
        """Limit the rollout to explicit domain profiles."""
        allowed = {
            item.strip().lower() for item in self.emg_pipeline_profiles.split(",") if item.strip()
        }
        normalized = profile.strip().lower()
        if normalized == "mechanical_eskd":
            normalized = "mechanical"
        return self.emg_pipeline_enabled and normalized in allowed

    llamacpp_n_gpu_layers: int = -1  # -1 = all layers on GPU
    llamacpp_parallel: int = 2  # 2 slots × 8 192 tokens; was 4 (too many, caused OOM)
    llamacpp_flash_attn: bool = True

    # OCR (local VLM fallback for scanned PDFs / images)
    ocr_max_pages: int = 15  # max PDF pages rendered for VLM OCR
    ocr_render_scale: float = 2.5  # PyMuPDF render matrix scale for OCR pages

    # Upload limits (0 disables software size cap)
    max_upload_size_mb: int = 2048  # max single file size in MB (2 GB default)
    max_batch_size: int = 100  # max files per batch upload

    # Celery beat schedules (intervals in seconds or minutes)
    imap_poll_interval_minutes: int = 5
    # A silent server used to hang an ingest worker forever: imaplib/smtplib
    # default to no timeout at all.
    imap_timeout_seconds: int = 30
    smtp_timeout_seconds: int = 30
    # Messages larger than this are fetched as headers only and marked
    # oversized; the body is pulled on demand. Without a cap one 60 MB letter
    # goes straight into the worker's memory.
    imap_max_message_mb: int = 200
    # Per-poll ceiling, so the first sync of a large mailbox cannot monopolise
    # the queue; the remainder is picked up on the next tick.
    imap_max_messages_per_poll: int = 200
    approval_escalation_interval_seconds: int = 900  # 15 minutes

    model_config = {"env_prefix": "", "case_sensitive": False}

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    def model_post_init(self, __context) -> None:
        """Fail-closed in production: refuse to start with dev defaults / weak secrets.

        Catches the most dangerous misconfigurations (auth disabled, default
        passwords, empty OAuth secret) at process start rather than silently
        running an insecure stack. No-op outside production.
        """
        if not self.is_production:
            return

        # (field value, dev-default/blank marker that must NOT survive into prod)
        _weak = {
            "APP_SECRET_KEY": (self.app_secret_key, {"", "dev-secret-key", "dev-secret-key-2026"}),
            "CSRF_SECRET": (self.csrf_secret, {"", "dev-csrf-secret"}),
            "POSTGRES_PASSWORD": (self.postgres_password, {"", "changeme"}),
            "MINIO_SECRET_KEY": (self.minio_secret_key, {"", "changeme"}),
            "AGENT_SERVICE_KEY": (self.agent_service_key, {"", "agent-internal-key-2026"}),
        }
        problems: list[str] = [
            f"{name} is unset or uses an insecure dev default"
            for name, (value, bad) in _weak.items()
            if value in bad
        ]

        if not self.auth_enabled:
            problems.append("AUTH_ENABLED must be true in production (no anonymous admin access)")
        else:
            if not self.oauth_client_secret:
                problems.append("OAUTH_CLIENT_SECRET must be set when AUTH_ENABLED=true")
            if not self.oauth_client_id:
                problems.append("OAUTH_CLIENT_ID must be set when AUTH_ENABLED=true")

        if problems:
            raise RuntimeError(
                "Insecure production configuration — refusing to start:\n  - "
                + "\n  - ".join(problems)
                + "\nGenerate secrets with infra/scripts/gen-secrets.sh and set APP_ENV/AUTH_ENABLED."
            )


settings = Settings()
