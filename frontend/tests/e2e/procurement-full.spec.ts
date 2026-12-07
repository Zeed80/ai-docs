import { expect, test, type Page, type Route } from "@playwright/test";
import { setAuthCookie } from "./helpers/mock-api";

interface MockPR {
  id: string;
  title: string;
  requested_by: string;
  status: string;
  items: { name: string; qty: number; unit: string; target_price: number | null }[];
  deadline: string | null;
  notes: string | null;
  compare_session_id: string | null;
  approval_id: string | null;
  created_at: string;
  updated_at: string;
}

async function setupProcurementMocks(page: Page) {
  const prs: MockPR[] = [
    {
      id: "07eae1f4-d657-4d42-8880-0d04e22b8ea4",
      title: "Заявка на закупку расточной антивибрационной державки Ø25",
      requested_by: "sveta",
      status: "draft",
      items: [
        {
          name: "Расточная державка Ø25 [S25S-SCLCR 09-AV]",
          qty: 2,
          unit: "шт.",
          target_price: 34500,
        },
      ],
      deadline: null,
      notes: "Сформировано автоматически из дефицитной ведомости инструмента (САПР ТП).",
      compare_session_id: null,
      approval_id: null,
      created_at: "2026-12-06T10:00:00Z",
      updated_at: "2026-12-06T10:00:00Z",
    },
    {
      id: "096fb6dc-a759-437d-b8aa-e8e39d53df68",
      title: "Закупка инструмента (партия 20 шт.)",
      requested_by: "user",
      status: "approved",
      items: [
        {
          name: "Сверло твердосплавное Ø8.5",
          qty: 3,
          unit: "шт.",
          target_price: 4100,
        },
      ],
      deadline: null,
      notes: null,
      compare_session_id: null,
      approval_id: null,
      created_at: "2026-12-06T11:00:00Z",
      updated_at: "2026-12-06T11:00:00Z",
    },
  ];

  const contracts = [
    {
      id: "c1111111-1111-1111-1111-111111111111",
      supplier_id: "s1111111-1111-1111-1111-111111111111",
      supplier_name: 'ООО "ИнструментСнаб"',
      document_id: null,
      contract_number: "ДП-2026/42",
      start_date: "2026-01-01T00:00:00Z",
      end_date: "2026-12-31T00:00:00Z",
      status: "active",
      payment_terms: "Отсрочка 30 дней",
      delivery_terms: "Склад покупателя",
      credit_limit: 500000,
      currency: "RUB",
      notes: null,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
  ];

  const suppliers = [
    {
      id: "s1111111-1111-1111-1111-111111111111",
      name: 'ООО "ИнструментСнаб"',
      inn: "7701234567",
      contact_email: "sales@instrumentsnab.ru",
    },
  ];

  await page.route("**/api/**", async (route: Route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;
    const method = req.method();

    if (path === "/api/auth/me") {
      return route.fulfill({
        json: {
          sub: "e2e",
          email: "e2e@example.local",
          name: "E2E Тест",
          preferred_username: "e2e",
          roles: ["admin"],
          groups: [],
        },
      });
    }
    if (path.endsWith("/count") || path.endsWith("/unread-count")) {
      return route.fulfill({ json: { count: 0 } });
    }
    if (path === "/api/purchase-requests/bulk-delete" && method === "POST") {
      const body = req.postDataJSON() as { ids: string[] };
      const idSet = new Set(body.ids);
      for (let i = prs.length - 1; i >= 0; i--) {
        if (idSet.has(prs[i].id)) prs.splice(i, 1);
      }
      return route.fulfill({ json: { deleted: body.ids.length, ids: body.ids } });
    }
    if (path === "/api/purchase-requests" && method === "GET") {
      const status = url.searchParams.get("status");
      const items = status ? prs.filter((p) => p.status === status) : prs;
      return route.fulfill({ json: { items, total: items.length, offset: 0, limit: 50 } });
    }
    const rfqMatch = path.match(/^\/api\/purchase-requests\/([^/]+)\/send-rfq$/);
    if (rfqMatch && method === "POST") {
      const found = prs.find((p) => p.id === rfqMatch[1]);
      if (found) found.status = "rfq_sent";
      return route.fulfill({
        status: 201,
        json: { draft_email_ids: ["draft-1"], supplier_count: 1 },
      });
    }
    const prDetailMatch = path.match(/^\/api\/purchase-requests\/([^/]+)$/);
    if (prDetailMatch) {
      const idx = prs.findIndex((p) => p.id === prDetailMatch[1]);
      if (idx === -1) return route.fulfill({ status: 404, json: { detail: "Not found" } });
      if (method === "GET") return route.fulfill({ json: prs[idx] });
      if (method === "PATCH") {
        const patch = req.postDataJSON() as Partial<MockPR>;
        prs[idx] = { ...prs[idx], ...patch };
        return route.fulfill({ json: prs[idx] });
      }
      if (method === "DELETE") {
        if (url.searchParams.get("permanent") === "true") {
          prs.splice(idx, 1);
          return route.fulfill({ json: { status: "deleted", id: prDetailMatch[1] } });
        }
        prs[idx].status = "cancelled";
        return route.fulfill({ json: { status: "cancelled", id: prDetailMatch[1] } });
      }
    }
    if (path === "/api/supplier-contracts" && method === "GET") {
      return route.fulfill({
        json: { items: contracts, total: contracts.length, offset: 0, limit: 50 },
      });
    }
    if (path === "/api/suppliers" && method === "GET") {
      return route.fulfill({ json: { items: suppliers, total: suppliers.length } });
    }
    if (path === "/api/compare" && method === "GET") {
      return route.fulfill({ json: [] });
    }
    if (path.startsWith("/api/chat/sessions")) {
      return route.fulfill({ json: [] });
    }
    return route.fulfill({ json: { items: [], total: 0 } });
  });
}

test("Раздел Закупки: список, открытие карточки без 404, редактирование, RFQ и договоры", async ({
  page,
  context,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => {
    if (!e.message.includes("Hydration failed")) errors.push(e.message);
  });

  await setAuthCookie(context);
  await setupProcurementMocks(page);

  await page.goto("/procurement");
  await expect(page.getByRole("heading", { name: "Управление закупками" })).toBeVisible();
  await expect(page.getByText("Заявка на закупку расточной антивибрационной державки Ø25")).toBeVisible();
  await expect(page.getByText("САПР ТП").first()).toBeVisible();

  // Switch to Contracts tab and verify supplier contract is shown
  await page.getByRole("button", { name: /Договоры с поставщиками/ }).click();
  await expect(page.getByText("ДП-2026/42")).toBeVisible();
  await expect(page.getByText('ООО "ИнструментСнаб"')).toBeVisible();

  // Switch back to Requests and open detail page (previously 404!)
  await page.getByRole("button", { name: /Заявки на закупку/ }).click();
  await page.getByRole("link", { name: "Открыть" }).first().click();

  await expect(page).toHaveURL(/\/procurement\/07eae1f4-d657-4d42-8880-0d04e22b8ea4/);
  await expect(page.getByText("Спецификация позиций (1)")).toBeVisible();

  // Approve request
  await page.getByRole("button", { name: "Одобрить заявку" }).click();
  await expect(page.getByText("Статус обновлён: Одобрена")).toBeVisible();

  // Send RFQ to supplier
  await page.getByRole("button", { name: "Отправить запрос КП (RFQ)" }).click();
  await page.getByLabel(/ИнструментСнаб/).check();
  await page.getByRole("button", { name: "Сформировать черновики писем КП" }).click();
  await expect(page.getByText(/Сформировано черновиков писем КП/)).toBeVisible();

  // Back to /procurement and bulk delete
  await page.goto("/procurement");
  page.on("dialog", (d) => d.accept());
  await page.getByLabel("Выбрать все заявки").check();
  await page.getByRole("button", { name: "Удалить выбранные" }).click();
  await expect(page.getByText("Заявок на закупку нет")).toBeVisible();

  expect(errors).toEqual([]);
});

test("Раздел Закупки: мобильная раскладка 390x844 без ошибок", async ({
  page,
  context,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const errors: string[] = [];
  page.on("pageerror", (e) => {
    if (!e.message.includes("Hydration failed")) errors.push(e.message);
  });

  await setAuthCookie(context);
  await setupProcurementMocks(page);

  await page.goto("/procurement");
  await expect(page.getByRole("heading", { name: "Управление закупками" })).toBeVisible();
  await page.goto("/procurement/07eae1f4-d657-4d42-8880-0d04e22b8ea4");
  await expect(page.getByText("Спецификация позиций (1)")).toBeVisible();
  expect(errors).toEqual([]);
});
