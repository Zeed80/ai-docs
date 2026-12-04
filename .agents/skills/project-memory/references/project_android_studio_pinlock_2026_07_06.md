---
name: project_android_studio_pinlock_2026_07_06
description: "Мобильный быстрый вход по биометрии/PIN (device-unlock, серверный) + адаптив графической студии под телефон"
metadata: 
  node_type: memory
  type: project
  originSessionId: 7350727a-0dd8-4959-9362-07e1a039e518
---

Мобильная доработка (2026-07-06). См. [[project_android_app_2026_06_20]].

**ВАЖНО про модель входа**: первая версия дня была локальной блокировкой уже открытой сессии — пользователь
сказал «работает только email+password, биометрии/PIN нет». Он хотел **вход по биометрии/PIN вместо пароля**
(выбрал «быстрый вход с запоминанием»). Переделано в полноценный device-unlock. Пересборка APK НЕ нужна
(NativeBiometric уже вшит), всё едет с фронтом.

**Как устроено**: первый вход — паролем (SSO). Затем устройство привязывается: сервер выдаёт `{handle, secret}`.
При каждом запуске отпечаток/PIN восстанавливают сессию БЕЗ пароля.
- Бэкенд (`backend/app/api/auth.py`, таблица `device_unlock_credentials`, модель + guarded-миграция
  `20260706_0001`): `POST /api/auth/device-unlock/{enroll,redeem,revoke,status}`. Хранится только sha256(secret).
  enroll — authed; redeem — public (CSRF-exempt как весь /api/auth), проверяет secret + активность юзера, минтит
  свежую локальную сессию (`mint_local_session`, TTL=qr_login_session_ttl_minutes, epoch-отзыв) и ставит httpOnly
  cookie. Переиспользует инфру QR-login. Тесты: `backend/tests/test_device_unlock.py` (7 зелёных).
- Фронт (`frontend/lib/quick-login.ts`): биометрия — secret в Android Keystore (NativeBiometric
  setCredentials/getCredentials за verifyIdentity, обёртки в native-bridge.ts); PIN — secret AES-GCM-шифрован
  ключом из PIN (PBKDF2), blob в localStorage (неверный PIN → GCM не расшифровывает). `handle` в открытом виде
  (бесполезен без secret) для отзыва. Session-флаг `wasUnlockedThisSession()` (sessionStorage) чтобы гейт не
  блокировал сразу после разблокировки на экране логина.
- Экран `app/auth/login/page.tsx`: если привязка есть — отпечаток (авто-промпт) / PIN-пад + «Войти паролем».
- `components/mobile/BiometricGate.tsx` — гейт-блокировка (cold start + возврат из фона >2мин), unlock через
  quick-login (redeem обновляет сессию). `QuickLoginPrompt.tsx` — разовое предложение включить после входа
  (в MobileChrome). `AppLockSettings.tsx` (в /settings/notifications, `{native}`) — включение биометрии/PIN, отзыв.
  `PinPad.tsx` — общий цифровой пад. Старый `lib/app-lock.ts` удалён.

**Студия под телефон** (`app/studio/page.tsx`, `components/studio/*`): шапка стекается + скролл вкладок; кнопка
удаления в галерее видна на тач (была только hover); ComfyUI-редактор узлов скрыт на `<lg` с пояснением, список
воркфлоу доступен. MaskCanvas уже был тач-готов. Студия открывается через drawer-sidebar (hamburger).

Проверено: tsc+eslint зелёные; 7 backend-тестов + 13 существующих auth-тестов зелёные; миграция применилась на живой
БД (таблица есть), redeem-эндпоинт отвечает 401 на неверный ключ; стэк пересобран и перезапущен. Живьём на Android
НЕ проверялось (нет устройства) — нужен ручной прогон привязки и входа по отпечатку/PIN.
