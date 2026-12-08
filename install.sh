#!/usr/bin/env bash
#
# AI Workspace (AI Docs) — one-line installer & post-install configurator (Linux / macOS).
#
#   curl -fsSL https://raw.githubusercontent.com/Zeed80/ai-docs/main/install.sh | bash
#
# or, from a cloned repo:
#
#   ./install.sh                 # interactive step-by-step wizard (or post-install menu)
#   ./install.sh --configure     # adjust domain, AI engines, API keys, SMTP without wiping DB secrets
#   ./install.sh --mode prod --domain example.com --email me@example.com --yes
#
# Flags:
#   --mode dev|prod          deployment mode (default: ask, fallback dev)
#   --domain <d>             public or LAN domain / IP (prod)
#   --email <e>              ACME / Authentik bootstrap email (prod)
#   --admin-email <e>        initial admin email auto-promoted on first login (defaults to --email)
#   --branch <b>             git branch to clone/checkout (default: main)
#   --dir <path>             install directory for curl|bash mode (default: ./ai-workspace)
#   --no-ai                  skip pulling Ollama models / agent defaults
#   --configure              interactively update existing infra/.env keeping DB/storage secrets intact
#   --reconfigure            regenerate infra/.env from scratch (backs up old file)
#   --yes, --non-interactive run unattended with defaults/flags (no prompts)
#
set -euo pipefail

REPO_URL="${AIW_REPO_URL:-https://github.com/Zeed80/ai-docs.git}"
BRANCH="main"
MODE=""
DOMAIN=""
EMAIL=""
ADMIN_EMAIL=""
INSTALL_DIR=""
NO_AI=0
CONFIGURE=0
RECONFIGURE=0
NONINTERACTIVE=0
INIT_AI_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --email) EMAIL="$2"; shift 2 ;;
    --admin-email) ADMIN_EMAIL="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --no-ai) NO_AI=1; shift ;;
    --configure) CONFIGURE=1; shift ;;
    --reconfigure) RECONFIGURE=1; shift ;;
    --yes|--non-interactive) NONINTERACTIVE=1; export AIW_NO_TUI=1; shift ;;
    -h|--help) awk 'NR>1 && /^#/{sub(/^# ?/,""); print; next} NR>1{exit}' "$0"; exit 0 ;;
    *) echo "Неизвестный флаг: $1" >&2; exit 1 ;;
  esac
done

# ── Locate the repo (or clone it for curl|bash) ─────────────────────────────
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"

if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/infra/installer/lib.sh" ]; then
  REPO_DIR="$SELF_DIR"
else
  # curl|bash mode — clone the repo, then re-exec the bundled installer.
  command -v git >/dev/null 2>&1 || { echo "git требуется для установки." >&2; exit 1; }
  TARGET="${INSTALL_DIR:-./ai-workspace}"
  if [ -d "$TARGET/.git" ]; then
    echo "Репозиторий уже есть в $TARGET — обновляю."
    git -C "$TARGET" fetch --depth 1 origin "$BRANCH" && git -C "$TARGET" checkout "$BRANCH" && git -C "$TARGET" pull --ff-only
  else
    echo "Клонирую $REPO_URL ($BRANCH) → $TARGET"
    git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TARGET"
  fi
  REPO_DIR="$(cd "$TARGET" && pwd)"
  exec bash "$REPO_DIR/install.sh" \
    ${MODE:+--mode "$MODE"} ${DOMAIN:+--domain "$DOMAIN"} \
    ${EMAIL:+--email "$EMAIL"} ${ADMIN_EMAIL:+--admin-email "$ADMIN_EMAIL"} \
    --branch "$BRANCH" $([ "$NO_AI" = 1 ] && echo --no-ai) \
    $([ "$CONFIGURE" = 1 ] && echo --configure) \
    $([ "$RECONFIGURE" = 1 ] && echo --reconfigure) \
    $([ "$NONINTERACTIVE" = 1 ] && echo --yes)
fi

# shellcheck source=infra/installer/lib.sh
. "$REPO_DIR/infra/installer/lib.sh"
cd "$REPO_DIR"

ENV_FILE="infra/.env"

printf '\n%s\n' "${C_BOLD}${C_BLUE}AI Docs (AI Workspace) — установка и настройка${C_RESET}"

# ── Helpers for interactive selection ───────────────────────────────────────
select_ai_profiles() {
  local current="${1:-embedded-ollama}"
  local profiles=""
  if [ "$NONINTERACTIVE" = 1 ]; then
    profiles="${AIW_PROFILES:-$current}"
  else
    detect_gpu_summary
    local sel
    sel="$(ask_menu "Какие локальные AI-движки запускать в стеке? (текущие: ${current:-внешние})" "AI-движки" \
      ollama        "Только Ollama (OCR, извлечение, базовый агент) — рекомендуется" \
      ollama-strata "Ollama + Strata/Maya (125B+ MoE гибридно GPU+ОЗУ)" \
      ollama-vllm   "Ollama + vLLM (локальный VLM/reasoning)" \
      ollama-llama  "Ollama + llama.cpp" \
      ollama-comfy  "Ollama + встроенный ComfyUI (Студия чертежей)" \
      full          "Ollama + Strata + vLLM + llama.cpp" \
      external      "Никакие (Ollama/vLLM/Strata запущены отдельно, вне стека)")"
    case "$sel" in
      ollama)        profiles="embedded-ollama" ;;
      ollama-strata) profiles="embedded-ollama,strata" ;;
      ollama-vllm)   profiles="embedded-ollama,embedded-vllm" ;;
      ollama-llama)  profiles="embedded-ollama,embedded-llamacpp" ;;
      ollama-comfy)  profiles="embedded-ollama,comfyui" ;;
      full)          profiles="embedded-ollama,strata,embedded-vllm,embedded-llamacpp" ;;
      external)      profiles="" ;;
      *)             profiles="$current" ;;
    esac
  fi
  printf '%s' "$profiles"
}

apply_mode_and_domain() {
  local target_mode="$1" target_domain="$2" target_email="$3" target_admin="$4"
  if [ "$target_mode" = "prod" ]; then
    target_domain="${target_domain:-localhost}"
    target_email="${target_email:-admin@company.com}"
    target_admin="${target_admin:-$target_email}"
    set_env_var "$ENV_FILE" APP_ENV production
    set_env_var "$ENV_FILE" AUTH_ENABLED true
    set_env_var "$ENV_FILE" CSP_ENABLED true
    set_env_var "$ENV_FILE" TRUSTED_PROXY true
    set_env_var "$ENV_FILE" TRAEFIK_DOMAIN "$target_domain"
    set_env_var "$ENV_FILE" TRAEFIK_ACME_EMAIL "$target_email"
    set_env_var "$ENV_FILE" CORS_ORIGINS "https://$target_domain"
    set_env_var "$ENV_FILE" AUTHENTIK_EXTERNAL_URL "https://$target_domain"
    # Self-hosted push (ntfy) on a push.<domain> subdomain (needs a DNS A-record for public domains).
    set_env_var "$ENV_FILE" NTFY_EXTERNAL_URL "https://push.$target_domain"
    set_env_var "$ENV_FILE" NEXT_PUBLIC_API_URL same-origin
    set_env_var "$ENV_FILE" NEXT_PUBLIC_WS_URL same-origin
    set_env_var "$ENV_FILE" AUTHENTIK_BOOTSTRAP_EMAIL "$target_email"
    set_env_var "$ENV_FILE" INITIAL_ADMIN_EMAIL "$target_admin"
    ok "Прод-конфиг: домен=$target_domain, email=$target_email, первый админ=$target_admin"
  else
    set_env_var "$ENV_FILE" APP_ENV development
    set_env_var "$ENV_FILE" AUTH_ENABLED false
    set_env_var "$ENV_FILE" CSP_ENABLED false
    set_env_var "$ENV_FILE" TRUSTED_PROXY false
    set_env_var "$ENV_FILE" NEXT_PUBLIC_API_URL "http://localhost:8000"
    set_env_var "$ENV_FILE" NEXT_PUBLIC_WS_URL "ws://localhost:8000"
    set_env_var "$ENV_FILE" CORS_ORIGINS "http://localhost:3000"
    set_env_var "$ENV_FILE" AUTHENTIK_EXTERNAL_URL "http://localhost:9100"
    [ -n "$target_admin" ] && set_env_var "$ENV_FILE" INITIAL_ADMIN_EMAIL "$target_admin"
    ok "Dev-конфиг: localhost (AUTH_ENABLED=false)"
  fi
}

ensure_local_tls_if_needed() {
  local domain
  domain="$(get_env_var "$ENV_FILE" TRAEFIK_DOMAIN)"
  if [ "$MODE" = "prod" ] && is_local_or_ip_domain "$domain"; then
    if [ ! -f "$REPO_DIR/infra/traefik/certs/local-cert.pem" ]; then
      info "Локальный домен/IP ($domain) — генерирую локальный TLS-сертификат…"
      if has_cmd openssl && [ -x "$REPO_DIR/infra/scripts/make-local-cert.sh" ]; then
        bash "$REPO_DIR/infra/scripts/make-local-cert.sh" "$domain" \
          || warn "Не удалось сгенерировать локальный сертификат — запустите позже: bash infra/scripts/make-local-cert.sh $domain"
      else
        warn "openssl или infra/scripts/make-local-cert.sh недоступны — настройте сертификат вручную (см. infra/README-local-tls.md)."
      fi
    else
      ok "Локальный TLS-сертификат уже существует (infra/traefik/certs/local-cert.pem)."
    fi
  fi
}

# ── 1. Environment & dependencies ───────────────────────────────────────────
step "1/6  Проверка окружения"
OS="$(detect_os)"; ARCH="$(detect_arch)"
[ "$OS" = "unknown" ] && die "Неподдерживаемая ОС: $(uname -s). Поддерживаются Linux и macOS."
ok "ОС: $OS ($ARCH)"
check_dependencies "$OS" || die "Установите недостающие зависимости и повторите."
COMPOSE="$(compose_cmd)"
ok "Docker Compose: $COMPOSE"
check_disk_space 30 || {
  [ "$NONINTERACTIVE" = 1 ] || ask_yesno "Мало места на диске — продолжить?" no "Диск" || die "Отменено."
}

# ── Post-install menu when infra/.env already exists ────────────────────────
if [ -f "$ENV_FILE" ] && [ "$RECONFIGURE" != 1 ] && [ "$CONFIGURE" != 1 ] && [ "$NONINTERACTIVE" != 1 ]; then
  local_action="$(ask_menu "Найден существующий $ENV_FILE. Что сделать?" "AI Docs — уже установлен" \
    configure   "Донастроить параметры (домен, AI-движки, ключи, SMTP, админ) без сброса БД" \
    restart     "Запустить / обновить стек с текущим $ENV_FILE" \
    init-ai     "Только загрузить модели Ollama и применить дефолты агента" \
    reconfigure "Пересоздать $ENV_FILE с нуля (с авто-бэкапом; сменит пароли!)")"
  case "$local_action" in
    configure)   CONFIGURE=1 ;;
    init-ai)     INIT_AI_ONLY=1 ;;
    reconfigure) RECONFIGURE=1 ;;
    restart|*)   ;;
  esac
fi

# ── 2. Mode selection ───────────────────────────────────────────────────────
step "2/6  Режим развёртывания"
if [ -z "$MODE" ]; then
  if [ -f "$ENV_FILE" ] && [ "$RECONFIGURE" != 1 ]; then
    existing_env="$(get_env_var "$ENV_FILE" APP_ENV)"
    if [ "$existing_env" = "production" ]; then MODE="prod"; else MODE="dev"; fi
  elif [ "$NONINTERACTIVE" = 1 ]; then
    MODE="dev"
  else
    MODE="$(ask_menu "Выберите режим развёртывания:" "Режим" \
      prod "Продакшен (домен или LAN HTTPS, Authentik SSO) — рекомендуется" \
      dev  "Локальная разработка (localhost, без TLS/SSO)")"
  fi
fi
[ "$MODE" = "dev" ] || [ "$MODE" = "prod" ] || die "Неверный режим: $MODE"
ok "Режим: $MODE"

# ── 3. Configure infra/.env ─────────────────────────────────────────────────
step "3/6  Конфигурация ($ENV_FILE)"
configure_env() {
  cp infra/.env.example "$ENV_FILE"
  # Always generate strong secrets (safe for both dev and prod).
  for key in APP_SECRET_KEY CSRF_SECRET AGENT_SERVICE_KEY POSTGRES_PASSWORD \
             MINIO_SECRET_KEY OAUTH_CLIENT_SECRET AUTHENTIK_SECRET_KEY \
             AUTHENTIK_DB_PASSWORD AUTHENTIK_BOOTSTRAP_PASSWORD \
             REDIS_PASSWORD QDRANT_API_KEY; do
    set_env_var "$ENV_FILE" "$key" "$(gen_secret)"
  done

  if [ "$MODE" = "prod" ]; then
    [ -z "$DOMAIN" ] && [ "$NONINTERACTIVE" != 1 ] && \
      DOMAIN="$(ask_input "Домен или IP сервера (например, ai.company.ru или localhost):" "localhost" "Домен")"
    [ -z "$EMAIL" ] && [ "$NONINTERACTIVE" != 1 ] && \
      EMAIL="$(ask_input "Email для Let's Encrypt / Authentik:" "admin@${DOMAIN:-company.com}" "Email")"
    [ -z "$ADMIN_EMAIL" ] && [ "$NONINTERACTIVE" != 1 ] && \
      ADMIN_EMAIL="$(ask_input "Email первого администратора (INITIAL_ADMIN_EMAIL):" "${EMAIL:-admin@company.com}" "Администратор")"
  fi
  apply_mode_and_domain "$MODE" "$DOMAIN" "$EMAIL" "${ADMIN_EMAIL:-$EMAIL}"

  local profiles
  profiles="$(select_ai_profiles "embedded-ollama")"
  set_env_var "$ENV_FILE" COMPOSE_PROFILES "$profiles"
  ok "Локальные AI-движки: ${profiles:-(внешние)}"

  # Optional cloud keys & HF token; everything can be configured later via --configure or UI.
  if [ "$NONINTERACTIVE" != 1 ]; then
    if ask_yesno "Добавить ключ Anthropic API (облачный reasoning)? Локальный ИИ работает и без него." no "AI"; then
      local akey; akey="$(ask_password "ANTHROPIC_API_KEY (sk-ant-…):" "Anthropic")"
      [ -n "$akey" ] && set_env_var "$ENV_FILE" ANTHROPIC_API_KEY "$akey"
    fi
    if ask_yesno "Добавить токен HuggingFace (HF_TOKEN) для закрытых моделей / LoRA? Можно позже в GUI." no "HuggingFace"; then
      local hft; hft="$(ask_password "HF_TOKEN (hf_…):" "HuggingFace")"
      [ -n "$hft" ] && set_env_var "$ENV_FILE" HF_TOKEN "$hft"
    fi
  fi
}

reconfigure_incremental() {
  [ -f "$ENV_FILE" ] || die "$ENV_FILE не найден — сначала выполните обычную установку (./install.sh)."
  local bak="$ENV_FILE.bak.$(date +%s)"
  cp "$ENV_FILE" "$bak"
  ok "Создан бэкап: $bak (секреты БД и хранилищ сохраняются без изменений)."

  if [ "$NONINTERACTIVE" = 1 ]; then
    local cur_domain cur_email cur_admin
    cur_domain="${DOMAIN:-$(get_env_var "$ENV_FILE" TRAEFIK_DOMAIN)}"
    cur_email="${EMAIL:-$(get_env_var "$ENV_FILE" TRAEFIK_ACME_EMAIL)}"
    cur_admin="${ADMIN_EMAIL:-$(get_env_var "$ENV_FILE" INITIAL_ADMIN_EMAIL)}"
    apply_mode_and_domain "$MODE" "$cur_domain" "$cur_email" "${cur_admin:-$cur_email}"
    if [ -n "${AIW_PROFILES+x}" ]; then
      set_env_var "$ENV_FILE" COMPOSE_PROFILES "$AIW_PROFILES"
      ok "Локальные AI-движки обновлены: ${AIW_PROFILES:-(внешние)}"
    fi
    return 0
  fi

  while true; do
    local cur_env cur_dom cur_prof
    cur_env="$(get_env_var "$ENV_FILE" APP_ENV)"
    cur_dom="$(get_env_var "$ENV_FILE" TRAEFIK_DOMAIN)"
    cur_prof="$(get_env_var "$ENV_FILE" COMPOSE_PROFILES)"
    local section
    section="$(ask_menu "Выберите раздел для донастройки (режим=${cur_env:-dev}, домен=${cur_dom:-localhost}, профили=${cur_prof:-внешние}):" "Донастройка AI Docs" \
      mode "Режим (dev/prod), домен/HTTPS и email первого администратора" \
      ai   "Локальные ИИ-движки (Ollama / Strata / vLLM / llama.cpp / ComfyUI)" \
      keys "Облачные API-ключи (Anthropic, DeepSeek) и HuggingFace token" \
      smtp "Корпоративный SMTP для исходящих уведомлений" \
      done "Завершить настройку и применить изменения к стеку")"
    case "$section" in
      mode)
        MODE="$(ask_menu "Выберите режим развёртывания:" "Режим" \
          prod "Продакшен (домен или LAN HTTPS, Authentik SSO)" \
          dev  "Локальная разработка (localhost, без TLS/SSO)")"
        local d e a
        d="$(get_env_var "$ENV_FILE" TRAEFIK_DOMAIN)"
        e="$(get_env_var "$ENV_FILE" TRAEFIK_ACME_EMAIL)"
        a="$(get_env_var "$ENV_FILE" INITIAL_ADMIN_EMAIL)"
        if [ "$MODE" = "prod" ]; then
          d="$(ask_input "Домен или IP сервера:" "${d:-localhost}" "Домен")"
          e="$(ask_input "Email для Let's Encrypt / Authentik:" "${e:-admin@${d}}" "Email")"
          a="$(ask_input "Email первого администратора (INITIAL_ADMIN_EMAIL):" "${a:-$e}" "Администратор")"
        else
          a="$(ask_input "Email первого администратора (опционально):" "${a:-}" "Администратор")"
        fi
        apply_mode_and_domain "$MODE" "$d" "$e" "$a"
        ;;
      ai)
        local next_prof cur_comfy next_comfy
        next_prof="$(select_ai_profiles "$cur_prof")"
        set_env_var "$ENV_FILE" COMPOSE_PROFILES "$next_prof"
        ok "Локальные AI-движки: ${next_prof:-(внешние)}"
        cur_comfy="$(get_env_var "$ENV_FILE" COMFYUI_URL)"
        next_comfy="$(ask_input "URL узла ComfyUI для Студии чертежей (оставьте как есть, если не используется):" "${cur_comfy:-http://host-gateway:8188}" "ComfyUI")"
        [ -n "$next_comfy" ] && set_env_var "$ENV_FILE" COMFYUI_URL "$next_comfy"
        ;;
      keys)
        local k_ant k_ds k_hf
        k_ant="$(ask_password "ANTHROPIC_API_KEY (пусто — не менять):" "Anthropic")"
        [ -n "$k_ant" ] && set_env_var "$ENV_FILE" ANTHROPIC_API_KEY "$k_ant" && ok "ANTHROPIC_API_KEY обновлён."
        k_ds="$(ask_password "DEEPSEEK_API_KEY (пусто — не менять):" "DeepSeek")"
        [ -n "$k_ds" ] && set_env_var "$ENV_FILE" DEEPSEEK_API_KEY "$k_ds" && ok "DEEPSEEK_API_KEY обновлён."
        k_hf="$(ask_password "HF_TOKEN для HuggingFace (пусто — не менять):" "HuggingFace")"
        [ -n "$k_hf" ] && set_env_var "$ENV_FILE" HF_TOKEN "$k_hf" && ok "HF_TOKEN обновлён."
        ;;
      smtp)
        local s_host s_port s_user s_pass s_from
        s_host="$(ask_input "SMTP_HOST (пусто — пропустить):" "$(get_env_var "$ENV_FILE" SMTP_HOST)" "SMTP")"
        if [ -n "$s_host" ]; then
          s_port="$(ask_input "SMTP_PORT:" "$(get_env_var "$ENV_FILE" SMTP_PORT || echo 587)" "SMTP")"
          s_user="$(ask_input "SMTP_USER:" "$(get_env_var "$ENV_FILE" SMTP_USER)" "SMTP")"
          s_pass="$(ask_password "SMTP_PASSWORD (пусто — не менять):" "SMTP")"
          s_from="$(ask_input "SMTP_FROM:" "$(get_env_var "$ENV_FILE" SMTP_FROM)" "SMTP")"
          set_env_var "$ENV_FILE" SMTP_HOST "$s_host"
          set_env_var "$ENV_FILE" SMTP_PORT "${s_port:-587}"
          [ -n "$s_user" ] && set_env_var "$ENV_FILE" SMTP_USER "$s_user"
          [ -n "$s_pass" ] && set_env_var "$ENV_FILE" SMTP_PASSWORD "$s_pass"
          [ -n "$s_from" ] && set_env_var "$ENV_FILE" SMTP_FROM "$s_from"
          ok "Настройки SMTP сохранены."
        fi
        ;;
      done|*)
        break
        ;;
    esac
  done
}

if [ "$INIT_AI_ONLY" = 1 ]; then
  ok "Пропускаю изменение конфигурации — перехожу к инициализации AI."
elif [ "$CONFIGURE" = 1 ]; then
  reconfigure_incremental
elif [ -f "$ENV_FILE" ] && [ "$RECONFIGURE" != 1 ]; then
  warn "$ENV_FILE уже существует — пропускаю генерацию (используйте --configure для донастройки или --reconfigure для пересоздания)."
else
  [ -f "$ENV_FILE" ] && cp "$ENV_FILE" "$ENV_FILE.bak.$(date +%s)" && log "  Бэкап старого .env создан."
  configure_env
fi

# Refresh MODE from final ENV_FILE in case it changed during --configure.
if [ "$(get_env_var "$ENV_FILE" APP_ENV)" = "production" ]; then
  MODE="prod"
else
  MODE="dev"
fi
DOMAIN="$(get_env_var "$ENV_FILE" TRAEFIK_DOMAIN)"

# ── 4. Build & start the stack ──────────────────────────────────────────────
if [ "$MODE" = "prod" ]; then
  COMPOSE_ARGS="-f infra/docker-compose.yml -f infra/docker-compose.prod.yml --env-file $ENV_FILE"
else
  COMPOSE_ARGS="-f infra/docker-compose.yml -f infra/docker-compose.dev.yml --env-file $ENV_FILE"
fi
# Append local-AI engine profiles chosen during configuration.
COMPOSE_ARGS="$COMPOSE_ARGS$(profile_args "$ENV_FILE")"
# shellcheck disable=SC2086
run_compose() { $COMPOSE $COMPOSE_ARGS "$@"; }

if [ "$INIT_AI_ONLY" != 1 ]; then
  step "4/6  Сборка и запуск стека"
  # Render Traefik prod routes from the (domain-free) template before starting.
  if [ "$MODE" = "prod" ]; then
    render_traefik_routes "$ENV_FILE" "$REPO_DIR"
    ensure_local_tls_if_needed
  fi

  if [ "$CONFIGURE" = 1 ]; then
    info "Применяю обновлённую конфигурацию (docker compose up -d --remove-orphans)…"
    run_compose up -d --remove-orphans
  else
    info "docker compose up -d --build (это займёт время при первом запуске)…"
    run_compose up -d --build
  fi
  ok "Контейнеры запущены."

  # ── 5. Wait for health (migrations run automatically in entrypoint) ─────────
  step "5/6  Инициализация БД и проверка здоровья"
  wait_for_backend run_compose || die "Стек не поднялся. Логи: $COMPOSE $COMPOSE_ARGS logs backend"
  report_migrations run_compose || warn "Проверьте миграции вручную."
  verify_stack run_compose || warn "Часть сервисов не здорова — проверьте: $COMPOSE $COMPOSE_ARGS ps"
fi

# ── 6. Optional AI initialization ───────────────────────────────────────────
step "6/6  Инициализация AI (модели и агент)"
if [ "$NO_AI" = 1 ] && [ "$INIT_AI_ONLY" != 1 ]; then
  warn "Пропущено (--no-ai). Запустите позже: bash infra/installer/init-ai.sh"
else
  if [ "$INIT_AI_ONLY" = 1 ] || [ "$NONINTERACTIVE" = 1 ] || ask_yesno "Загрузить локальные модели Ollama и применить дефолты агента? (большие загрузки)" no "AI"; then
    AIW_COMPOSE="$COMPOSE" AIW_COMPOSE_ARGS="$COMPOSE_ARGS" \
      bash "$REPO_DIR/infra/installer/init-ai.sh" || warn "Инициализация AI завершилась с предупреждениями."
  else
    warn "Пропущено. Запустите позже: bash infra/installer/init-ai.sh"
  fi
fi

# ── Done ────────────────────────────────────────────────────────────────────
step "Готово"
if [ "$MODE" = "prod" ]; then
  ok "Откройте: https://${DOMAIN:-<домен>}"
  ok "Справка в интерфейсе: https://${DOMAIN:-<домен>}/help  (или клавиша ?)"
else
  ok "Откройте:  http://localhost:3000  (API: http://localhost:8000)"
  ok "Справка:   http://localhost:3000/help  (или клавиша ?)"
fi
log "  Донастроить позже: ./install.sh --configure"
log "  Статус:            $COMPOSE $COMPOSE_ARGS ps"
log "  Логи:              $COMPOSE $COMPOSE_ARGS logs -f backend"
log "  Обновить:          ./update.sh"
log "  Бэкап:             bash infra/installer/backup.sh"
