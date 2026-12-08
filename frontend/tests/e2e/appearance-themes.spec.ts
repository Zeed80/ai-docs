import { expect, test } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";
import { mockEmptyApi, setAuthCookie } from "./helpers/mock-api";

test.describe("Темы оформления (светлая, тёмная, кастомная), шрифты и масштаб", () => {
  test.use({ viewport: { width: 1440, height: 900 } });

  test("переключение на светлую тему наверху и WCAG AA проверка на главной и /settings/interface", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);

    await page.goto("/");
    await expect(
      page.getByRole("button", { name: "Переключить на светлую тему" }),
    ).toBeVisible();

    await page.getByRole("button", { name: "Переключить на светлую тему" }).click();
    await expect(page.locator("html")).toHaveAttribute("data-color-scheme", "light");
    await expect(page.locator("html")).toHaveAttribute("data-theme", "daylight");

    await page.waitForTimeout(300);
    const homeAxe = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa"])
      .exclude(".sentry-error-embed")
      .analyze();
    const homeSerious = homeAxe.violations.filter(
      (v) => v.impact === "critical" || v.impact === "serious",
    );
    expect(
      homeSerious,
      `Светлая тема на / — нарушения WCAG AA:\n${homeSerious
        .map((v) => `[${v.impact}] ${v.id}: ${v.help} (${v.nodes.slice(0, 3).map((n) => n.html.slice(0, 100)).join(" | ")})`)
        .join("\n")}`,
    ).toEqual([]);

    // Reloading preserves light theme
    await page.goto("/settings/interface");
    await expect(page.locator("html")).toHaveAttribute("data-color-scheme", "light");
    await expect(
      page.getByRole("heading", { name: "Темы, шрифты и масштаб интерфейса" }),
    ).toBeVisible();

    const settingsAxe = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa"])
      .exclude(".sentry-error-embed")
      .analyze();
    const settingsSerious = settingsAxe.violations.filter(
      (v) => v.impact === "critical" || v.impact === "serious",
    );
    expect(
      settingsSerious,
      `Светлая тема на /settings/interface — нарушения WCAG AA:\n${settingsSerious
        .map((v) => `[${v.impact}] ${v.id}: ${v.help} (${v.nodes.slice(0, 3).map((n) => n.html.slice(0, 100)).join(" | ")})`)
        .join("\n")}`,
    ).toEqual([]);
  });

  test("верхний поповер оформления позволяет сменить шрифт, масштаб и создать свою тему", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);

    await page.goto("/");
    await page
      .getByRole("button", { name: "Настройки темы, шрифта и масштаба" })
      .click();

    const dialog = page.getByRole("dialog", { name: "Оформление интерфейса" });
    await expect(dialog).toBeVisible();

    await dialog.getByRole("button", { name: "110%" }).click();
    await dialog.getByRole("button", { name: "Geologica" }).click();
    await dialog.getByRole("button", { name: /Своя тема/ }).click();
    await dialog
      .getByLabel("Название кастомной темы")
      .fill("Корпоративная ПТС");
    await dialog.getByRole("button", { name: "Сохранить и применить" }).click();

    await expect(page.locator("html")).toHaveAttribute("data-theme", /^custom-/);
    const uiScale = await page.evaluate(() =>
      getComputedStyle(document.documentElement).getPropertyValue("--ui-scale").trim(),
    );
    expect(uiScale).toBe("1.1");
  });
});
