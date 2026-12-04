---
name: project_android_app_2026_06_20
description: Android-приложение «Света» — Capacitor live-WebView + ntfy push + самообновление APK; где что лежит и неочевидные развязки
metadata: 
  node_type: memory
  type: project
  originSessionId: 30b79696-9030-4201-81d3-a6f877c83985
---

Android-приложение (API 28+, minSdk 28) — **тонкая Capacitor-оболочка** (Capacitor **8**), грузящая живой сайт
в WebView. Изменения фронта применяются без переустановки; APK пересобирается только при смене плагинов/прав.

**НЕ привязано к серверу** (обновление 2026-06-21): `capacitor.config.ts` без `server.url`, `allowNavigation:["*"]`;
адрес сервера задаётся при первом запуске (ввод/скан QR) лаунчером `mobile/public/index.html` и хранится нативным
плагином **ServerConfig** (SharedPreferences). `ptsai.ru` полностью удалён из git (домен в prod-роутах
шаблонизирован — см. ниже). Пакет/appId: **`ru.aiworkspace.sveta`** (без «ptsai»). На `/get-app` два QR: установка
APK и адрес сервера (origin). Смена сервера — в `/settings/notifications` (clearServerConfig → recreate activity).

**Ключевой паттерн интеграции**: вся логика натив↔веб живёт во фронтенде (`frontend/lib/native-bridge.ts`) и
обращается к плагинам через `window.Capacitor.Plugins.*` — БЕЗ `@capacitor/*` в зависимостях фронта (тот же бандл
работает в обычном браузере как no-op/web-fallback). Поэтому интеграция обновляется с сайтом.

**Неочевидные развязки** (легко сломать):
- Traefik `/download/*` → backend (StaticFiles `/releases`), поэтому человеко-страница установки с QR живёт на
  **`/get-app`** (frontend), не на `/download`. Машинные пути: `/download/latest.apk`, `/download/version.json`.
- Роут `/.well-known/assetlinks.json` должен иметь **priority > 300** в Traefik, иначе его перехватывает Authentik
  (`infra/traefik/{prod/routes.yml,dynamic/routes.yml}`).
- `/get-app` добавлен в `PUBLIC_PATHS` в `frontend/middleware.ts` (иначе auth-редирект).
- Permissions-Policy в `frontend/next.config.ts` ослаблен до `camera=(self), microphone=(self)` (было всё закрыто).

**Push = self-hosted ntfy** (без Google). Сервис `ntfy` в compose + Traefik `push.ptsai.ru`; backend
`NTFY_ENABLED/NTFY_URL/NTFY_EXTERNAL_URL`. Бэкенд: модель `DeviceRegistration` (топик-секрет на устройство),
`/api/devices/*`, `app/services/push.py` (async+sync), хук в `create_notification`(+`_sync`), новое письмо теперь
шлёт уведомление (`NotificationType.email_received` в `app/tasks/ingest.py:_notify_new_email`). В payload только
title/body/type/action_url — без содержимого документов. Миграция `20260620_0001_device_registrations` (guarded, см.
[[project_migration_baseline_idempotency]]).

**Нативные плагины (наши, Kotlin)** в `mobile/android-overrides/.../ru/ptsai/sveta/`: `AppUpdate` (самообновление:
version.json→скачать APK→sha256→FileProvider-установка), `SvetaPush` (топик + foreground-служба `SvetaPushService`,
стримит `{url}/{topic}/json`). Community: Camera, MLKit DocumentScanner, SendIntent (приём «Поделиться»),
NativeBiometric (app-lock), SpeechRecognition (голос). `android/` генерируется `npx cap add android` и НЕ в git —
поверх копируется `android-overrides/`.

**QR-сканер без Google Services** (2026-06-21, коммит 1972b80): на устройствах без GMS (HONOR/Huawei) `scan()`
плагина `@capacitor-mlkit/barcode-scanning` падает «17: ModuleInstall.API is not available» — он использует Google
Code Scanner (`play-services-code-scanner`, докачка модуля через Play Services). Фикс: `scanQr()` в
`native-bridge.ts` использует `startScan()` (CameraX + ВШИТАЯ `com.google.mlkit:barcode-scanning`, уже в APK) +
прозрачный оверлей (камера за WebView, CSS `html.qr-scanning`). Чисто веб-правка, APK не пересобирался.

**Серверная сборка APK из настроек** (2026-06-21, коммит c2d566b): «Настройки → Приложение» (admin) — кнопка
«Собрать/пересобрать». Бэкенд по Docker-сокету (паттерн как в `maintenance.py`, `PROJECT`=COMPOSE_PROJECT_NAME|infra)
запускает образ `infra-apk-builder` (`infra/apk-builder/Dockerfile`: JDK21+Node22+Android SDK36 + исходники mobile/,
profile `apk-builder`, не сервис) с volume `infra_releases_data:/releases` + `infra_apk_keystore:/keystore`.
`build.sh` генерит постоянный keystore (→ обновление «поверх»), inject версии, `gradlew assembleRelease` (подписан),
`make-release-manifest.sh` → latest.apk+version.json в /releases (раздаётся `/download`). API
`backend/app/api/mobile_build.py`: `POST /api/mobile-build/build` (монотонный versionCode), `GET /status`. UI
`frontend/app/settings/mobile-app/page.tsx` (+ вкладка в settings/layout): статус/лог/версия + 2 QR (страница
установки и прямой APK). Грабли: образ-сборщику нужен `xz-utils`; корневой `.dockerignore` исключает host
mobile/android+node_modules (иначе `cap add android` падает); в образе НЕТ python3 — `make-release-manifest.sh`
экранирует JSON через sed (без python). Образ собирается разово: `docker compose --profile apk-builder build
apk-builder` (бэкенд отдаёт 503 с этой командой, если образа нет). Сборка ~2.5 мин (gradle deps качаются на каждом
прогоне — не закэшированы в образе).

**Адаптивный layout** (2026-06-21, коммит b14a2ee): `ResizableLayout` (`components/ui/resizable-layout.tsx`) при
ширине <1280px (STACK_BREAKPOINT) рендерит мобильный shell: топбар с гамбургером + Sidebar как drawer-overlay +
контент + `BottomNav` (теперь для ВСЕХ узких экранов, не только натив). Агент «Света» на мобиле — отдельный
full-screen роут `/assistant` (правая десктоп-панель скрыта), вкладка BottomNav «Света» ведёт туда. Публичные/auth
роуты (`/auth/*`, `/get-app`) рендерятся без чрома (ранний `isBare` return). `MobileChrome` больше НЕ рендерит
BottomNav (только натив-специфика). CSS @media <=1024px: `main table{display:block;overflow-x:auto}` + body
overflow-x hidden. Десктоп >=1280px не изменён (3-панельный resizable).

**Мобильный UX** (frontend): `components/mobile/{MobileChrome,BottomNav,BiometricGate}.tsx`, `app/mobile/share/page.tsx`,
камера+голос в `components/chat/sveta-panel.tsx`, секция «Мобильное приложение» в `app/settings/notifications/page.tsx`.
`MobileChrome` смонтирован в `app/layout.tsx`, активен только при `isNative()`.

**Релиз**: `.github/workflows/android.yml` (по тегам `v*`: собрать+подписать единым keystore, `make-release-manifest.sh`,
GitHub Release). `infra/installer/fetch-mobile-release.sh` тянет assets в `/releases` (опц. `MOBILE_RELEASE_FETCH=1` в
`update.sh`). Подпись ОДНИМ keystore обязательна для обновления «поверх».

**Вход по QR** (2026-06-21): залогиненный десктоп `/auth/qr-login` (authed, в сайдбаре рядом с выходом) показывает
QR с одноразовым токеном; мобильное приложение на экране `/auth/login` (в native — выбор «Войти по QR» / «через
сервер») сканирует его (`scanQr` → плагин BarcodeScanner, уже вшит в APK) и редимит сессию на публичной странице
`/auth/qr-redeem` (в PUBLIC_PATHS). Бэкенд `backend/app/api/auth.py`: `POST /api/auth/qr-login/create` (authed,
кладёт КОПИЮ access_token из cookie в Redis `qrlogin:<token>` TTL 120с, single-use) и `/qr-login/redeem` (public,
pop+verify→Set-Cookie access_token). Секрет сессии только server-side, в QR его нет. `/api/auth/` уже CSRF-exempt.
Пересборка APK не нужна — UI едет с фронта, сканер уже в APK.

**QR-вход для ЛЮБОГО пользователя из админки** (2026-06-21, для мультиюзера/тестов): в `/admin/users` у каждого
активного пользователя кнопка «QR-вход» → модалка с QR. Эндпоинт `POST /api/admin/users/{sub}/login-qr` (admin-only,
audited) ВЫПУСКАЕТ сессию выбранному пользователю, т.к. токена Authentik для чужого юзера нет. Для этого добавлен
**backend-minted HS256 session-токен** (`mint_local_session` в `backend/app/auth/jwt.py`, подпись `app_secret_key`,
claims iss=`sveta-local`/token_use=`local_session`, ttl 8ч): `_verify_token` диспетчеризует по alg — HS256→
`_verify_local_session` (роль берётся из БД через `_db_role_for_sub`, проверка active), иначе Authentik RS256/JWKS.
QR-токен (Redis `qrlogin:`, TTL 300с, single-use) хранит уже выпущенный JWT; редим — общий `/api/auth/qr-login/redeem`.

**Hardening** (2026-06-21, коммит be5b6fc): отзыв локальных сессий — `jti`-denylist + per-user epoch в
`jwt.py` (`revoke_user_sessions`/`revoke_session_jti`/`_is_local_session_revoked`), админ
`POST /api/admin/users/{sub}/revoke-sessions` + кнопка «Отозвать» в /admin/users; TTL выданной сессии настраиваемый
(`qr_login_session_ttl_minutes`=60м); отдельный `session_signing_key` (fallback app_secret_key); ntfy
`NTFY_AUTH_DEFAULT_ACCESS=read-only` (бэкенд публикует с `NTFY_TOKEN`, провижн: `ntfy user add`/`ntfy token add`).
Натив (требует пересборки APK): FLAG_SECURE, рантайм-запрос POST_NOTIFICATIONS, проверка canRequestPackageInstalls,
ServerConfig только-https, pending deep-link на холодном старте, пины версий плагинов. Лаунчер: probe `/health` перед
переходом + экран «недоступен». Тесты: `tests/test_qr_login.py`, `tests/test_devices.py` (12 passed; FakeRedis,
monkeypatch `_assert_user_active`/`_db_role_for_sub`). Полный mobile-адаптив таблиц — осознанно отложен (риск для
десктоп-UI). Cert-pinning неприменим к user-выбираемому серверу (заменён enforce-https + no-cleartext).

**Домен вне git**: `infra/traefik/prod/routes.yml` → `routes.yml.template` с `__DOMAIN__`/`__PUSH_DOMAIN__`;
`render_traefik_routes()` в `infra/installer/lib.sh` рендерит при install/update (prod), сгенерированный
`routes.yml` gitignored. Traefik directory-provider игнорирует `.template`.

**Тулчейн сборки** (установлен на этом хосте): JDK 21 (`/usr/lib/jvm/java-21-openjdk-amd64`), Node 22
(`/opt/node22` — Cap 8 CLI требует ≥22; системный Node 20 не трогали), Android SDK `/opt/android-sdk`
(platform/build-tools **36** обязательны — `androidx.core` 1.17). Пост-генерация: **`mobile/scripts/prepare-android.sh`**
(идемпотентно: удаляет сгенерированный MainActivity.java, копирует overrides, включает Kotlin 2.0.21, minSdk 28,
force compileSdkVersion 36 для всех subprojects — send-intent хардкодит 35). Биометрия: `@capgo/capacitor-native-biometric`
(оригинал не под Cap 8), плагин QR: `@capacitor-mlkit/barcode-scanning`.

Проверено 2026-06-21: backend импортируется (598 routes); frontend `tsc`/`lint`/`build` зелёные; **debug APK собран
успешно** (42 МБ, `ru.aiworkspace.sveta`, label «Света», minSdk28/target36; права camera/audio/notifications/install/
biometric, intent-filters SEND/SEND_MULTIPLE/VIEW, SvetaPushService/BootReceiver/FileProvider присутствуют). Чистый
CI-путь (fresh `cap add android` + `prepare-android.sh` + gradlew) тоже проходит. Release-APK требует keystore (секрет CI).
