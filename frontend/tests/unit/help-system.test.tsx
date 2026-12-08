import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import {
  getContextualHelp,
  HELP_ARTICLES,
  resolveAgentName,
  searchHelpArticles,
} from "@/lib/help-catalog";
import { HelpProvider } from "@/components/help/help-context";
import { HelpTooltip } from "@/components/help/help-tooltip";

describe("help-catalog", () => {
  it("resolves dynamic agent name placeholders", () => {
    expect(resolveAgentName("Спросите {{agent}} про счета", "Света")).toBe(
      "Спросите Света про счета",
    );
    expect(resolveAgentName("Спросите {{agent}}", "   ")).toBe(
      "Спросите Света",
    );
  });

  it("returns the most specific contextual help for nested routes", () => {
    expect(getContextualHelp("/settings/models").articleId).toBe(
      "models-strata-admin",
    );
    expect(getContextualHelp("/settings/browser").articleId).toBe("web-browser");
    expect(getContextualHelp("/invoices").articleId).toBe("invoices-finance");
    expect(getContextualHelp("/cad/123/editor").articleId).toBe("cad-emg");
    expect(getContextualHelp("/unknown-route").routePrefix).toBe("/");
  });

  it("filters articles by query and role", () => {
    expect(HELP_ARTICLES.length).toBeGreaterThanOrEqual(12);
    const strataResults = searchHelpArticles("Strata", "all", "Света");
    expect(strataResults.some((a) => a.id === "models-strata-admin")).toBe(true);

    const photoResults = searchHelpArticles("фото", "engineer", "Света");
    expect(photoResults.some((a) => a.id === "catalogs-procurement")).toBe(true);
  });
});

describe("HelpTooltip", () => {
  it("opens and closes popover via click and Escape", () => {
    render(
      <HelpProvider>
        <HelpTooltip
          title="Тестовая подсказка"
          description="Подробное описание функции"
          bullets={["Шаг 1", "Шаг 2"]}
          articleId="invoices-finance"
        />
      </HelpProvider>,
    );

    const trigger = screen.getByRole("button", {
      name: "Подсказка: Тестовая подсказка",
    });
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(trigger);
    expect(
      screen.getByRole("dialog", { name: "Подсказка: Тестовая подсказка" }),
    ).toBeTruthy();
    expect(screen.getByText("Подробное описание функции")).toBeTruthy();
    expect(screen.getByText("Подробнее в справке")).toBeTruthy();

    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
