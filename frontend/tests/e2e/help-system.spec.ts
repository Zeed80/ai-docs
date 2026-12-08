import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { mockEmptyApi, setAuthCookie } from "./helpers/mock-api";

test.describe("Встроенная справка, всплывающие подсказки и /help", () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test("кнопка ? и клавиша ? открывают контекстную справку, поиск по возможностям и шорткаты", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);

    await page.goto("/invoices");
    await expect(page.getByRole("heading", { name: "Счета" })).toBeVisible();

    // Open contextual help via header ? button
    await page.getByRole("button", { name: "Справка и подсказки" }).click();
    const dialog = page.getByRole("dialog", {
      name: "Справка и возможности системы",
    });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText("Реестр счетов и экспорт в 1С")).toBeVisible();

    // Switch to All features tab and search
    await dialog.getByRole("tab", { name: "Все возможности" }).click();
    await dialog.getByLabel("Поиск по справке").fill("Strata");
    await expect(
      dialog.getByRole("heading", { name: /Strata 125B\+ MoE/ }),
    ).toBeVisible();

    // Switch to Shortcuts tab
    await dialog.getByRole("tab", { name: "Клавиши" }).click();
    await expect(dialog.getByText("Глобальная оболочка")).toBeVisible();

    // Close via Escape
    await page.keyboard.press("Escape");
    await expect(dialog).not.toBeVisible();

    // Open again via keyboard '?'
    await page.keyboard.press("?");
    await expect(dialog).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).not.toBeVisible();
  });

  test("всплывающая подсказка HelpTooltip открывается и ведёт в нужную статью справки", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);

    await page.goto("/invoices");
    await page
      .getByRole("button", { name: "Подсказка: Реестр счетов и экспорт в 1С" })
      .click();

    const tip = page.getByRole("dialog", {
      name: "Подсказка: Реестр счетов и экспорт в 1С",
    });
    await expect(tip).toBeVisible();

    await tip.getByRole("button", { name: /Подробнее в справке/ }).click();
    const helpDialog = page.getByRole("dialog", {
      name: "Справка и возможности системы",
    });
    await expect(helpDialog).toBeVisible();
    await expect(
      helpDialog.getByRole("heading", { name: /Счета, реквизиты/ }),
    ).toBeVisible();
  });

  test("страница /help проходит WCAG AA в тёмной и светлой теме и фильтрует статьи", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);

    await page.goto("/help");
    await expect(
      page.getByRole("heading", {
        name: "Руководство по всем возможностям платформы",
      }),
    ).toBeVisible();

    // Dark theme WCAG AA
    const darkAxe = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa"])
      .exclude(".sentry-error-embed")
      .analyze();
    const darkSerious = darkAxe.violations.filter(
      (v) => v.impact === "critical" || v.impact === "serious",
    );
    expect(darkSerious).toEqual([]);

    // Switch to light theme and re-check WCAG AA
    await page
      .getByRole("button", { name: "Переключить на светлую тему" })
      .click();
    await expect(page.locator("html")).toHaveAttribute(
      "data-color-scheme",
      "light",
    );
    await page.waitForTimeout(200);

    const lightAxe = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa"])
      .exclude(".sentry-error-embed")
      .analyze();
    const lightSerious = lightAxe.violations.filter(
      (v) => v.impact === "critical" || v.impact === "serious",
    );
    expect(lightSerious).toEqual([]);

    // Filter search works
    await page.getByLabel("Поиск по справочному центру").fill("vl-embedding");
    await expect(
      page.getByRole("heading", { name: /Каталоги инструмента/ }),
    ).toBeVisible();
  });
});
