/**
 * Новая информационная архитектура /settings:
 * - 4 группы навигации для администратора
 * - скрытие группы «Сервер и интеграции» и гард на прямом URL для не-админа
 * - /settings/ntd открывается без бокового меню настроек
 * - единый экран /settings/auto-approval (3 уровня, связанные label у ползунков)
 * - редирект старых ссылок ?tab=email и ?tab=memory
 * - отсутствие горизонтального перелива на 320x658
 *
 * Запуск: PLAYWRIGHT_MOCK_API=1 npx playwright test tests/e2e/settings-ia.spec.ts --project=chromium
 */

import { expect, test, type Route } from "@playwright/test";
import { mockEmptyApi, setAuthCookie } from "./helpers/mock-api";
import agentConfig from "./fixtures/agent-config-defaults.json";

async function mockSettingsDefaults(
  page: import("@playwright/test").Page,
  roles: string[] = ["admin"],
) {
  await mockEmptyApi(page);
  await page.route("**/api/auth/me", (route: Route) =>
    route.fulfill({
      json: {
        sub: "e2e",
        email: "e2e@example.local",
        name: "E2E Тест",
        preferred_username: "e2e",
        roles,
        sections: ["settings"],
        groups: [],
      },
    }),
  );
  await page.route("**/api/ai/agent-config", (route: Route) =>
    route.fulfill({ json: agentConfig }),
  );
  await page.route("**/api/ai/config", (route: Route) =>
    route.fulfill({
      json: {
        auto_verify_enabled: true,
        auto_approve_confidence_threshold: 0.92,
        auto_approve_doc_types: { invoice: true },
        auto_approve_ignored_fields: [],
      },
    }),
  );
  await page.route("**/api/approvals/policy", (route: Route) =>
    route.fulfill({
      json: { enabled: true, trust_threshold: 0.85, max_amount: 50000 },
    }),
  );
  await page.route("**/api/auto-approval-rules", (route: Route) =>
    route.fulfill({ json: [] }),
  );
}

test("admin sees 4 grouped sections without NTD or Norm Cards in settings nav", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["admin"]);
  await page.setViewportSize({ width: 1280, height: 800 });

  await page.goto("/settings");

  const nav = page.getByRole("navigation", { name: "Разделы настроек" });
  await expect(nav.getByText("Сотрудник ИИ")).toBeVisible();
  await expect(nav.getByText("Обработка документов")).toBeVisible();
  await expect(nav.getByText("Личное и интерфейс")).toBeVisible();
  await expect(nav.getByText("Сервер и интеграции")).toBeVisible();

  // Reference databases were removed from settings nav
  await expect(nav.getByRole("link", { name: "НТД", exact: true })).toHaveCount(0);
  await expect(nav.getByRole("link", { name: "Карты норм", exact: true })).toHaveCount(0);

  // Quick filter narrows visible links
  await nav.getByLabel("Фильтр настроек").fill("Почта");
  await expect(nav.getByRole("link", { name: "Почта и Telegram" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "Охлаждение" })).toHaveCount(0);
});

test("non-admin does not see server group and is guarded on admin routes", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["engineer"]);
  await page.setViewportSize({ width: 1280, height: 800 });

  await page.goto("/settings");
  const nav = page.getByRole("navigation", { name: "Разделы настроек" });
  await expect(nav.getByText("Сотрудник ИИ")).toBeVisible();
  await expect(nav.getByText("Сервер и интеграции")).toHaveCount(0);
  await expect(nav.getByRole("link", { name: "Охлаждение" })).toHaveCount(0);

  await page.goto("/settings/channels");
  await expect(page.getByText("Раздел доступен администраторам")).toBeVisible();

  await page.goto("/settings/cooling");
  await expect(page.getByText("Раздел доступен администраторам")).toBeVisible();
});

test("/settings/ntd renders standalone without settings navigation", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["admin"]);
  await page.setViewportSize({ width: 1280, height: 800 });

  await page.goto("/settings/ntd");
  await expect(page.getByRole("heading", { name: "НТД", exact: true })).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "Разделы настроек" }),
  ).toHaveCount(0);
});

test("/settings/auto-approval unifies all 3 stages with accessible range labels", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["admin"]);

  await page.goto("/settings/auto-approval");
  await expect(page.getByText("1. Достоверность распознавания")).toBeVisible();
  await expect(page.getByText("2. Доверие к поставщику (Trust Score)")).toBeVisible();
  await expect(page.getByText("3. Индивидуальные правила авто-утверждения")).toBeVisible();

  await expect(page.getByLabel("Порог достоверности")).toBeVisible();
  await expect(page.getByLabel("Минимальный Trust Score")).toBeVisible();
});

test("legacy ?tab= deep links redirect to new dedicated pages", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["admin"]);

  await page.goto("/settings?tab=email");
  await expect(page).toHaveURL(/\/settings\/channels\?tab=email/);

  await page.goto("/settings?tab=memory");
  await expect(page).toHaveURL(/\/settings\/memory/);
});

test("mobile 320px has no horizontal overflow on settings pages", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockSettingsDefaults(page, ["admin"]);
  await page.setViewportSize({ width: 320, height: 658 });

  const routes = [
    "/settings",
    "/settings/auto-approval",
    "/settings/tools",
    "/settings/memory",
    "/settings/interface",
    "/settings/channels",
    "/settings/comfyui",
  ];

  for (const route of routes) {
    await page.goto(route);
    await page.waitForTimeout(300);
    const overflow = await page.evaluate(
      () =>
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth,
    );
    expect(overflow, `horizontal overflow on ${route}`).toBeLessThanOrEqual(1);
  }
});
