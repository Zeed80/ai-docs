# 06. Аудит мобильной вёрстки (320–412 px), PWA и Android-приложения (Capacitor)

**Дата аудита:** 2026-12-03  
**Охват:** мобильный DOM/скриншотный прогон 42 маршрутов на `320×658`, существующий e2e-гейт [mobile-layout.spec.ts](file:///home/project/document-invoices-ai_codex/frontend/tests/e2e/mobile-layout.spec.ts), PWA-подсистема (`frontend/components/pwa/`), Android-клиент `mobile/` (`Capacitor 8.4.1`) и статус [android-hardening-plan.md](file:///home/project/document-invoices-ai_codex/docs/android-hardening-plan.md).  
**Индекс зрелости контура:** **6.6 / 10** *(продуманная архитектура тонкой оболочки Capacitor с проверкой криптоподписи APK-обновлений и `ServerConfigPlugin`, но тестовый гейт мобильной раскладки проверяет лишь 16% маршрутов, `maximumScale: 1` блокирует пинч-зум счетов и чертежей на телефоне, а на 4 маршрутах обнаружен вылет блока на +200 px).*

---

## 1. Мобильная вёрстка и полевой UX на смартфонах (`320–412 px`)

### `[P1] MOB-01` — Запрет пинч-зума (`maximumScale: 1`) критически вредит просмотру счетов, таблиц и чертежей с телефона
- **Место:** [layout.tsx](file:///home/project/document-invoices-ai_codex/frontend/app/layout.tsx#L27-L32)
  ```tsx
  export const viewport: Viewport = {
    themeColor: "#1e293b",
    width: "device-width",
    initialScale: 1,
    maximumScale: 1,
  };
  ```
- **Почему это критично именно для этого продукта:** инженер в цеху или руководитель в дороге открывает на смартфоне PDF-счёт с мелким шрифтом 7 pt, спецификацию или скан чертежа А1. В мобильном браузере и Android WebView `maximumScale: 1` блокирует привычный жест разведения двух пальцев. Причиной, по которой обычно ставят `maximumScale: 1` (авто-зум iOS Safari на полях ввода со шрифтом `< 16px`), правильнее управлять через `text-base` (`16px`) на `<input>`/`<textarea>` на мобильных брейкпоинтах (`max-md:text-base`).
- **Решение (`Quick Win`):** удалить `maximumScale: 1` из `layout.tsx` и задать `font-size: 16px` полям ввода на узких экранах.

### `[P2] MOB-02` — Гейт `mobile-layout.spec.ts` покрывает только 15 маршрутов из 92; живой обход выявил выпирающие контейнеры (`+200 px`) и мелкие тач-цели
- **Доказательства:**
  1. В [mobile-layout.spec.ts](file:///home/project/document-invoices-ai_codex/frontend/tests/e2e/mobile-layout.spec.ts#L27-L43) перечислены только 15 страниц — в список **не входят** `/chat`, `/inbox`, `/email`, `/approvals`, `/anomalies`, `/cad`, `/studio`, `/technology`, `/calendar`, `/cases`, `/handovers` и 19 подстраниц `/settings/*`.
  2. Наш расширенный прогон 42 маршрутов на `320×658` выявил выходящий за правую границу экрана элемент (`div.relative.w-full.h-full.bg-slate-800`, **`+200 px`** за правый край окна — нескрытый/сдвинутый drawer-контейнер без `hidden` или `overflow-hidden`) на маршрутах `/`, `/email`, `/calendar` и `/settings/comfyui`.
  3. На большинстве экранов обнаружено по **8 интерактивных контролов меньше `36×32 px`** (при рекомендованном минимуме `44×44 px` для работы одной рукой в производственных условиях), а в нижней мобильной панели `MobileChrome` центральная круглая FAB-кнопка камеры частично нависает над областью контента без достаточного `pb-24` отступа у списков.
- **Решение (`S`):** расширить `PAGES` в `mobile-layout.spec.ts` на все основные разделы (`inbox`, `email`, `approvals`, `anomalies`, `technology`, `calendar`, `cases`), починить `overflow-hidden` / условный рендер бокового контейнера на 320 px и увеличить `min-h-11 min-w-11` (`44px`) для мобильных иконочных кнопок.

---

## 2. PWA и офлайн-очередь

- **Сильная сторона:** в `RootLayout` подключены `ServiceWorkerRegistration`, `InstallPrompt`, `OfflineQueueWidget` и страница `/offline`, что даёт базовую устойчивость при кратковременной потере Wi-Fi на складе/в цеху.
- **Точка роста (`[P2] MOB-03`):** из-за отсутствия клиентского кэша `@tanstack/react-query` (`persistQueryClient` в `IndexedDB`) ранее открытые карточки документов, нарядов или техпроцессов при потере сети не могут быть повторно просмотрены из локального кэша данных — пользователь видит пустые состояния ошибок `fetch`.

---

## 3. Android-оболочка Capacitor (`mobile/`) и статус Hardening-плана

- **Стек `mobile/package.json`:** актуальный **Capacitor `8.4.1`**, `@capacitor-mlkit/document-scanner@8.1.0`, `@capacitor-mlkit/barcode-scanning@8.1.0`, `@capgo/capacitor-native-biometric@8.4.11`, `@capacitor-community/speech-recognition@7.0.1`, `send-intent@7.0.0`.
- **Что уже отлично защищено (проверено по `docs/android-hardening-plan.md`):**
  - сверка криптографической подписи и `packageName` скачанного APK с установленным приложением + проверка `signedPayload` в `version.json` до вызова системного установщика;
  - `ServerConfigPlugin` удерживает WebView в рамках выбранного origin и уводит внешние ссылки в системный браузер без доступа к нативному мосту;
  - rate-limit на `/api/auth/qr-login/*` и сброс cookies/push-топиков при смене сервера.
- **Незакрытые риски безопасности и эксплуатации Android (`[P2] MOB-04`):**
  1. В [capacitor.config.ts](file:///home/project/document-invoices-ai_codex/mobile/capacitor.config.ts#L33-L36) даже при заданном на этапе сборки `CAP_SERVER_URL` (режим 2 — baked release APK) остаётся глобальное `allowNavigation: ["*"]`. Если `CAP_SERVER_URL` задан при сборке, `allowNavigation` должен сужаться на этапе сборки до `[new URL(SERVER_URL).hostname]`, не полагаясь только на runtime-плагин.
  2. Не закрыты шаги из раздела `1.2` плана харденинга: запись событий `mobile.qr_login_created / redeemed / rejected` в бизнес-таблицу `AuditLog`, уведомление на десктопе о привязке нового телефона и ограничение срока жизни мобильной QR-сессии (30–90 дней) с кнопкой принудительного отзыва всех мобильных устройств сотрудника.
  3. В корне основного репозитория лежит собранный отладочный бинарник `sveta-debug.apk` (43,8 МБ) от июня 2026 г., который нужно удалить из дерева исходников.
