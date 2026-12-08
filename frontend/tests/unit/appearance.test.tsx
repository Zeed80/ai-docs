import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  APPEARANCE_STORAGE_KEY,
  AppearanceProvider,
  BUILTIN_THEMES,
  DEFAULT_APPEARANCE,
  computeAppearanceCssVars,
} from "@/lib/appearance";
import {
  AppearanceStudioCard,
  AppearanceTopControls,
} from "@/components/ui/appearance-controls";

describe("Appearance themes, custom theme builder, fonts and UI scale", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute("data-theme");
    document.documentElement.removeAttribute("data-color-scheme");
    document.documentElement.removeAttribute("style");
  });

  afterEach(() => {
    cleanup();
  });

  it("toggles dark and light themes in 1 click from top controls and persists", () => {
    render(
      <AppearanceProvider>
        <AppearanceTopControls />
      </AppearanceProvider>,
    );

    expect(document.documentElement.getAttribute("data-color-scheme")).toBe("dark");
    expect(document.documentElement.getAttribute("data-theme")).toBe("obsidian");

    fireEvent.click(screen.getByRole("button", { name: "Переключить на светлую тему" }));
    expect(document.documentElement.getAttribute("data-color-scheme")).toBe("light");
    expect(document.documentElement.getAttribute("data-theme")).toBe("daylight");
    expect(document.documentElement.style.getPropertyValue("--shell-bg")).toBe("#eef2f6");

    const stored = JSON.parse(localStorage.getItem(APPEARANCE_STORAGE_KEY) || "{}");
    expect(stored.mode).toBe("light");
    expect(stored.activeThemeId).toBe("daylight");

    fireEvent.click(screen.getByRole("button", { name: "Переключить на тёмную тему" }));
    expect(document.documentElement.getAttribute("data-color-scheme")).toBe("dark");
    expect(document.documentElement.getAttribute("data-theme")).toBe("obsidian");
  });

  it("opens the floating studio popover, changes fonts, UI scale, radius, and creates a custom theme", () => {
    render(
      <AppearanceProvider>
        <AppearanceTopControls />
      </AppearanceProvider>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Настройки темы, шрифта и масштаба" }),
    );
    expect(
      screen.getByRole("dialog", { name: "Оформление интерфейса" }),
    ).toBeInTheDocument();

    // Select Nord Frost built-in theme
    fireEvent.click(screen.getByRole("button", { name: /Nord Frost/ }));
    expect(document.documentElement.getAttribute("data-theme")).toBe("nord");
    expect(document.documentElement.style.getPropertyValue("--color-slate-900")).toBe("#2e3440");

    // Change scale to 110%
    fireEvent.click(screen.getByRole("button", { name: "110%" }));
    expect(document.documentElement.style.getPropertyValue("--ui-scale")).toBe("1.1");

    // Change display font to Geologica and sans font to Manrope
    fireEvent.click(screen.getByRole("button", { name: "Geologica" }));
    expect(document.documentElement.style.getPropertyValue("--font-display")).toContain("Geologica");
    fireEvent.click(screen.getByRole("button", { name: "Manrope" }));
    expect(document.documentElement.style.getPropertyValue("--font-sans")).toContain("Manrope");

    // Change corner radius to Sharp
    fireEvent.click(screen.getByRole("button", { name: "Строгое" }));
    expect(document.documentElement.style.getPropertyValue("--radius-lg")).toBe("0.3125rem");

    // Create a custom theme inline
    fireEvent.click(screen.getByRole("button", { name: /Своя тема/ }));
    const nameInput = screen.getByLabelText("Название кастомной темы");
    fireEvent.change(nameInput, { target: { value: "ПТС Завод" } });
    fireEvent.click(screen.getByRole("button", { name: "Светлая база" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить и применить" }));

    expect(document.documentElement.getAttribute("data-color-scheme")).toBe("light");
    expect(document.documentElement.getAttribute("data-theme")).toMatch(/^custom-/);
    expect(screen.getByRole("button", { name: /^ПТС Завод/ })).toBeInTheDocument();
  });

  it("supports custom theme import and deletion in AppearanceStudioCard", () => {
    render(
      <AppearanceProvider>
        <AppearanceStudioCard />
      </AppearanceProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Импорт JSON" }));
    const textarea = screen.getByPlaceholderText(/Корпоративная/);
    fireEvent.change(textarea, {
      target: {
        value: JSON.stringify({
          name: "Изумрудный цех",
          colorScheme: "dark",
          shellBg: "#0a1714",
          canvasBg: "#0f201c",
          surfaceBg: "#17302a",
          accent: "#10b981",
        }),
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Импортировать" }));

    expect(screen.getByRole("button", { name: /^Изумрудный цех/ })).toBeInTheDocument();
    expect(document.documentElement.style.getPropertyValue("--color-primary")).toBe("#10b981");

    fireEvent.click(screen.getByRole("button", { name: "Удалить тему «Изумрудный цех»" }));
    expect(screen.queryByRole("button", { name: /^Изумрудный цех/ })).not.toBeInTheDocument();
    expect(document.documentElement.getAttribute("data-theme")).toBe("obsidian");
  });

  it("computes valid CSS palette variables for every built-in theme", () => {
    expect(BUILTIN_THEMES.length).toBeGreaterThanOrEqual(10);
    for (const theme of BUILTIN_THEMES) {
      const res = computeAppearanceCssVars({
        ...DEFAULT_APPEARANCE,
        mode: theme.colorScheme,
        activeThemeId: theme.id,
      });
      expect(res.resolvedTheme.id).toBe(theme.id);
      expect(res.colorScheme).toBe(theme.colorScheme);
      expect(res.vars["--shell-bg"]).toBe(theme.shellBg);
      expect(res.vars["--color-primary"]).toBe(theme.accent);
    }
  });
});
