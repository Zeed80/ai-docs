---
name: project_mobile_native_plugin_bridge_2026_07_06
description: Системный баг мобилы — все нативные плагины были недоступны (Capacitor.Plugins пуст на remote-сайте); фикс через nativePromise-прокси
metadata: 
  node_type: memory
  type: project
  originSessionId: 7350727a-0dd8-4959-9362-07e1a039e518
---

**Корневой баг (2026-07-06)**: на мобиле НЕ работала камера (открывала галерею). Диагностика показала системную
проблему — **все нативные Capacitor-плагины были недоступны из JS**, камера просто первый заметный симптом. См.
[[project_android_app_2026_06_20]].

**Почему**: фронтенд намеренно БЕЗ `@capacitor/*` npm-зависимостей (тот же бандл работает в вебе). Но
`window.Capacitor.Plugins.<Name>` проксики создаёт `registerPlugin(...)` из `@capacitor/core` — которого в бандле
нет. Приложение стартует с локального лаунчера (в конфиге НЕТ `server.url`, только `allowNavigation:*`) и переходит
на живой сайт как ВНЕШНИЙ origin. На внешней странице нативный Bridge инжектит `native-bridge.js` (даёт
`Capacitor.nativePromise`/`nativeCallback`/`isNativePlatform`), но НЕ создаёт `Capacitor.Plugins`-проксики (их
делает core-JS, только в контексте локального лаунчера). Итог: `Capacitor.Plugins` пуст → старый
`plugin(name)=Capacitor.Plugins[name]` всегда `undefined` → камера/биометрия/share/push/updates молча уходили в
web-фолбэк (камера → `<input capture>` → устаревший HONOR-WebView без GMS открывает галерею).

**ИСТИННЫЙ корень (подтверждён диагностикой на устройстве: `window.Capacitor` = undefined на живом
сайте)**: приложение грузит сайт как ЧУЖОЙ origin (лаунчер `window.location.replace` + `allowNavigation:["*"]`,
`server.url` не задан). Capacitor инжектит мост (`addDocumentStartJavaScript`/`androidBridge`) ТОЛЬКО для
origin'ов из `allowedOriginRules`; `["*"]` превращается в невалидное правило `https://*`, не матчащее реальный хост
→ на живом сайте нет ни `window.Capacitor`, ни `nativePromise`. Локальный лаунчер (валидный origin) — мост есть.
Значит nativePromise-фикс НЕ помогает: на живом сайте самого `Capacitor` нет.

**Вариант 2 (реализовано, коммит d133fef, нужна пересборка+переустановка APK)**: `MainActivity.onCreate` до
`super.onCreate` строит `CapConfig.Builder().setServerUrl(savedUrl)` из СОХРАНЁННОГО адреса (ServerConfig prefs) —
сайт грузится как Capacitor-сервер → мост инжектится → натив (камера/биометрия/push/share) оживает. Выбор сервера
СОХРАНЁН (адрес из ввода/QR, не зашит в сборку). `ServerConfig.set(url, path?)` теперь пересоздаёт активити (вместо
`window.location`); login-QR (`/auth/qr-redeem?t=…`) прокидывается как `appStartPath` (`Bridge.java:647` appUrl+=path)
→ вход сразу. Лаунчер: `applyServer()` вместо навигации. Тестовый APK (vc12, `/download/AI-DOCS-variant2-test.apk`,
отдельный файл, latest.apk не тронут) — ЖДЁТ проверки на устройстве: камера + чат-агент(SSE) + вход (Capacitor
проксирует server.url origin — риск для SSE). Опционально: `CAP_SERVER_URL` env в capacitor.config для build-time
server.url (не нужен при Варианте 2).

**После Варианта 2 (server.url) всплыли проблемы прокси + FileProvider (1.0.13→1.0.15)**:
- `server.url` инжектит мост, НО Capacitor проксирует (server-side re-fetch) каждый запрос к хосту
  (`WebViewLocalServer`, authority→proxy handler) → ломает куки/сессию (частый промпт биометрии), скачивания, SSE,
  часть JS. Мост при этом идёт через `addDocumentStartJavaScript` (независимо от прокси, `injector=null` когда
  `DOCUMENT_START_SCRIPT` поддержан). Фикс (1.0.14): `MainActivity.load()` ставит `BridgeWebViewClient`, который
  для нашего хоста возвращает `null` из `shouldInterceptRequest` → прямая загрузка (куки/загрузки/SSE/JS работают),
  мост остаётся. Гейт по `DOCUMENT_START_SCRIPT` (иначе прокси не трогаем). Нужна 1 reload. Требует
  `androidx.webkit:webkit:1.14.0` в app-модуле (prepare-android.sh sed) — иначе `WebViewFeature` unresolved.
- Камера «Unable to create photo on disk» (1.0.15): наш `FileProvider` (authority `${applicationId}.fileprovider`,
  для установки APK) ПЕРЕКРЫВАЕТ провайдер @capacitor/camera (app-манифест > library), а в `file_paths.xml` не было
  `external-files-path`, куда камера пишет фото (`getExternalFilesDir(Pictures)`, CameraUtils.java:24). Добавлены
  `external-files-path`+`external-path`.
- Скачивания (1.0.15): WebView сам не качает. Фронт отдаёт blob:-URL. `MainActivity.wireDownloads()`: DownloadListener
  → blob через JS(XHR+FileReader)→base64→`BlobDownloader.@JavascriptInterface save()`→MediaStore Downloads (Android
  10+, без прав); http(s)→DownloadManager с прокидыванием куки.
- FLAG_SECURE (скриншоты блокируются «личный контент») — намеренно (конфиденциальные документы), не баг.
- Android 10 «нет прав файловой системы, только камера/микрофон» — норма (scoped storage), приложению не нужны
  storage-права. Билды: `docker run --rm -v infra_apk_keystore:/keystore -v infra_releases_data:/releases -e
  VERSION_NAME=X -e VERSION_CODE=N --entrypoint bash infra-apk-builder /usr/local/bin/build-apk` (публикует latest.apk).
  Каждая правка android-overrides/public/prepare-android.sh требует пересборки образа apk-builder (bake mobile/).
  СТАТУС: не проверено на устройстве после 1.0.15.

**Фикс nativePromise-прокси (frontend, оставлен — нужен вместе с Вариантом 2)** в `frontend/lib/native-bridge.ts`:
`plugin(name)` теперь, если
`Capacitor.Plugins[name]` пуст, строит Proxy поверх низкоуровневого `Capacitor.nativePromise(name, method, opts)`
(инжектится на КАЖДОЙ странице). Методы `addListener/removeListener` роутятся в `cap.addListener/removeListener`.
Если есть `Capacitor.PluginHeaders` и плагина там нет — возвращает undefined (сохраняет web-фолбэк для реально
отсутствующих). Побочно чинит и app-version, биометрию (quick-login [[project_android_studio_pinlock_2026_07_06]]),
push, share, обновления — всё это раньше тихо не работало на устройстве.

**Важное следствие**: guard'ы вида `if (!camera?.getPhoto) → web fallback` больше не срабатывают (прокси всегда даёт
функцию); несуществующие нативные методы отклоняются через nativePromise и ловятся в try/catch. Это ОК.

**Доп. фикс для Android 11+** (нужна пересборка APK, у жалобщика Android 10 — не его случай): добавлен `<queries>`
для `IMAGE_CAPTURE`/`VIDEO_CAPTURE`/`GET_CONTENT`/`PICK` в `mobile/android-overrides/app/src/main/AndroidManifest.xml`
— без него `resolveActivity()` на API 30+ возвращает null и камера не запускается даже нативно.

Проверено: tsc+eslint зелёные; фронт пересобран/перезапущен. Живьём на Android НЕ проверялось — нужен ручной тест
камеры на устройстве (жалобщик: HONOR 30 / Android 10 / без Google-сервисов).
