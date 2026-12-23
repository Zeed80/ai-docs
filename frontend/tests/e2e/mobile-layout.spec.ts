/**
 * Раскладка на телефоне.
 *
 * Интерфейс открывают не только с монитора: Android-оболочка (mobile/) —
 * тонкий WebView поверх этого же сайта, то есть «мобильное приложение» и есть
 * этот UI на экране 320–412 px. Проверять это глазами получалось редко, а
 * ломалось предсказуемо: строка `flex items-center` без переноса, в которой
 * заголовок, поиск и три кнопки перестают помещаться.
 *
 * Проверка ровно одна и объективная: страница не должна прокручиваться вбок.
 * Широкие таблицы это не запрещает — им положен свой контейнер с
 * `overflow-x: auto`, и элементы внутри такого контейнера из проверки
 * исключены.
 *
 * Запуск: PLAYWRIGHT_MOCK_API=1 npx playwright test mobile-layout
 */
import { devices, expect, test } from "@playwright/test";
import { mockEmptyApi, setAuthCookie } from "./helpers/mock-api";

// Узкий и обычный телефон: 320 px — практический минимум (Galaxy S9+ и
// подобные), 412 px — типовой Android сегодня.
const VIEWPORTS = [
  { name: "320px", width: 320, height: 658 },
  { name: "412px", ...devices["Pixel 7"].viewport },
];

const PAGES = [
  "/",
  "/inbox",
  "/approvals",
  "/anomalies",
  "/assistant",
  "/email",
  "/handovers",
  "/technology",
  "/cases",
  "/calendar",
  "/documents",
  "/invoices",
  "/suppliers",
  "/warehouse",
  "/catalogs",
  "/drawings",
  "/studio",
  "/procurement",
  "/payments",
  "/collections",
  "/boms",
  "/work-orders",
  "/work-orders/browser",
  "/settings",
  "/settings/interface",
  "/settings/mobile-app",
  "/settings/notifications",
  "/settings/models?tab=assignment",
  "/settings/models?tab=overview",
  "/help",
  "/get-app",
];

/**
 * Элементы, вылезающие за правый край окна и не лежащие в контейнере с
 * горизонтальной прокруткой. `position: fixed` пропускаем: оболочка держит там
 * шапку и нижнюю панель, они позиционируются относительно окна.
 */
async function overflowingElements(page: import("@playwright/test").Page) {
  return page.evaluate(() => {
    const inScrollableX = (el: Element): boolean => {
      let n = el.parentElement;
      while (n) {
        const s = getComputedStyle(n);
        if (
          /(auto|scroll)/.test(s.overflowX) &&
          n.scrollWidth > n.clientWidth + 2
        ) {
          return true;
        }
        n = n.parentElement;
      }
      return false;
    };
    const out: string[] = [];
    for (const el of Array.from(document.querySelectorAll("body *"))) {
      const r = el.getBoundingClientRect();
      if (!(r.width > 0 && r.right > window.innerWidth + 2)) continue;
      if (getComputedStyle(el).position === "fixed") continue;
      if (inScrollableX(el)) continue;
      out.push(
        `${el.tagName.toLowerCase()}.${String(el.className || "").slice(0, 40)} ` +
          `«${(el.textContent || "").trim().slice(0, 30)}» +${Math.round(r.right - window.innerWidth)}px`,
      );
      if (out.length >= 5) break;
    }
    return out;
  });
}

for (const vp of VIEWPORTS) {
  test.describe(`экран ${vp.name}`, () => {
    test.use({ viewport: { width: vp.width, height: vp.height } });

    for (const path of PAGES) {
      test(`${path} помещается по ширине`, async ({ page, context }) => {
        await setAuthCookie(context);
        await mockEmptyApi(page);
        await page.route("**/download/**", (route) =>
          route.fulfill({ status: 404, contentType: "application/json", body: "{}" }),
        );
        await page.goto(path);
        await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});

        const overflowing = await overflowingElements(page);
        expect(
          overflowing,
          `выходят за правый край:\n${overflowing.join("\n")}`,
        ).toEqual([]);

        const scrolls = await page.evaluate(
          () => document.body.scrollWidth > window.innerWidth + 2,
        );
        expect(scrolls, "страница прокручивается вбок").toBe(false);
      });
    }
  });
}

test.describe("мобильные сценарии с непустыми данными (320px)", () => {
  test.use({ viewport: { width: 320, height: 658 } });

  test("/approvals master-detail помещается по ширине и переключается", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);
    await page.route("**/api/approvals/pending*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          items: [
            {
              id: "appr-1",
              action_type: "invoice.approve",
              entity_type: "invoice",
              entity_id: "inv-1",
              status: "pending",
              requested_by: "sveta",
              assigned_to: "admin",
              context: {
                invoice_number: "СЧ-2026-042",
                total_amount: 125000,
                currency: "RUB",
              },
              decision_comment: null,
              created_at: new Date().toISOString(),
              expires_at: null,
              chain_root_id: null,
              chain_order: null,
            },
          ],
        }),
      }),
    );

    await page.goto("/approvals");
    await page.waitForLoadState("networkidle", { timeout: 5000 }).catch(() => {});
    const card = page.getByText("№ СЧ-2026-042").first();
    await expect(card).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);

    await card.click();
    await expect(page.getByText("← К списку (1)")).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);
  });

  test("/inbox показывает все категории и помещается по ширине", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);
    await page.route("**/api/inbox*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          counts: {
            approval: 1,
            work_order: 1,
            handover: 1,
            email: 1,
            document: 1,
            anomaly: 1,
          },
          items: [
            {
              id: "appr-1",
              kind: "approval",
              title: "Утвердить счёт № 42",
              subtitle: "ООО Поставщик",
              at: new Date().toISOString(),
              url: "/approvals?id=appr-1",
              unread: true,
              severity: null,
              badge: "ждёт решения",
            },
            {
              id: "wo-1",
              kind: "work_order",
              title: "Проверить цены в каталоге",
              subtitle: "Ожидает подтверждения",
              at: new Date().toISOString(),
              url: "/work-orders?id=wo-1",
              unread: true,
              severity: null,
              badge: "ждёт решения",
            },
          ],
        }),
      }),
    );

    await page.goto("/inbox");
    await page.waitForLoadState("networkidle").catch(() => {});
    await expect(page.getByText("Утвердить счёт № 42")).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);
  });

  test("/documents/doc-1 и /documents/doc-1/review работают с вкладками на 320px", async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockEmptyApi(page);
    const mockDoc = {
      id: "doc-1",
      file_name: "invoice-2026-042.pdf",
      file_hash: "abc123def456",
      file_size: 48200,
      mime_type: "application/pdf",
      page_count: 1,
      doc_type: "invoice",
      doc_type_confidence: 0.96,
      status: "needs_review",
      source_channel: "mobile_camera",
      source_email_id: null,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      extractions: [
        {
          id: "ext-1",
          model_name: "qwen3.5",
          overall_confidence: 0.91,
          fields: [
            {
              field_name: "invoice_number",
              field_value: "42",
              confidence: 0.95,
              confidence_reason: null,
              human_corrected: false,
            },
          ],
          created_at: new Date().toISOString(),
        },
      ],
      links: [],
    };
    await page.route("**/api/documents/doc-1", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(mockDoc),
      }),
    );

    await page.goto("/documents/doc-1");
    await page.waitForLoadState("networkidle").catch(() => {});
    await expect(page.getByRole("button", { name: "Реквизиты и связи" })).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);
    await page.getByRole("button", { name: "Реквизиты и связи" }).click();
    await expect(page.getByText("Метаданные")).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);

    await page.goto("/documents/doc-1/review");
    await page.waitForLoadState("networkidle").catch(() => {});
    await expect(page.getByRole("button", { name: "Скан / PDF" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Поля и решение" })).toBeVisible();
    expect(await overflowingElements(page)).toEqual([]);
  });
});
