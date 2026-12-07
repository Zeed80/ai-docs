import { expect, test } from "@playwright/test";

const MOCK_PLAN_ID = "22222222-2222-4222-8222-222222222222";
const MOCK_QR = "ab12cd34ef56";

async function setupCommonMocks(context: import("@playwright/test").BrowserContext) {
  await context.addCookies([
    { name: "access_token", value: "mock-only", domain: "127.0.0.1", path: "/" },
  ]);

  let batchStepStatus = "pending";

  await context.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;

    if (path === "/api/auth/me") {
      return route.fulfill({
        json: { sub: "test-user", name: "Технолог", roles: ["admin"], groups: [], sections: [] },
      });
    }
    if (path === "/api/ai/agent-config") {
      return route.fulfill({ json: { agent_name: "Света" } });
    }
    if (path === "/api/dashboard/feed") return route.fulfill({ json: { total: 0, items: [] } });
    if (path === "/api/quarantine/count") return route.fulfill({ json: { count: 0 } });
    if (path === "/api/chat/sessions") return route.fulfill({ json: [] });
    if (path === "/api/equipment/resources") {
      return route.fulfill({
        json: {
          items: [
            {
              id: "eq-1",
              resource_type: "machine",
              code: "MILL-CNC-01",
              name: "Вертикально-фрезерный ОЦ Haas VF-2",
              shop_code: "Ц02",
              status: "active",
              hourly_rate_rub: 2900,
              machine_passport: {
                operation_types: ["milling"],
                spindle_taper: "BT40",
                cnc_system: "Haas NGC",
              },
            },
          ],
          total: 1,
          summary: { machines_active: 1, machines_down: 0, fixtures_count: 1, kip_alerts: 1 },
        },
      });
    }
    if (path === "/api/equipment/tariffs") return route.fulfill({ json: { items: [], total: 0 } });
    if (path === "/api/tooling/items") {
      return route.fulfill({
        json: {
          items: [
            {
              id: "tl-1",
              category: "solid_endmill",
              iso_code: "EM-4F-D12-AlTiN",
              name: "Фреза концевая ТС Ø12 Z=4",
              availability_source: "in_stock",
              stock_qty_cached: 8,
              tool_life_minutes: 45,
              cutting_edges_count: 1,
              iso_material_groups: ["P", "M"],
              unit_price_rub: 2650,
            },
            {
              id: "tl-2",
              category: "reamer",
              iso_code: "REAM-SC-D20-H7",
              name: "Развёртка машинная ТС Ø20 H7",
              availability_source: "catalog_orderable",
              stock_qty_cached: 0,
              tool_life_minutes: 50,
              cutting_edges_count: 1,
              iso_material_groups: ["P"],
              unit_price_rub: 11200,
              supplier_name_hint: "ООО Инструмент-Снаб",
            },
          ],
          total: 2,
          summary: { in_stock_count: 1, orderable_count: 1 },
        },
      });
    }
    if (path === "/api/tooling/assemblies") return route.fulfill({ json: { items: [], total: 0 } });
    if (path === "/api/tooling/deficit") {
      return route.fulfill({ json: { items: [], total: 0, estimated_total_rub: 0 } });
    }
    if (path === "/api/technology/cnc-programs") {
      return route.fulfill({
        json: {
          items: [
            {
              id: "cnc-1",
              process_plan_id: MOCK_PLAN_ID,
              operation_id: "op-1",
              program_number: "O1005",
              cnc_controller: "Fanuc 0i-TF / 31i",
              postprocessor_name: "Fanuc_ISO_Metric_v2",
              cycle_time_minutes: 4.8,
              tools_count: 2,
              status: "verified",
              product_name: "Редуктор конический в сборе",
              product_code: "АБВГ.301111.001СБ",
              operation_code: "005",
              operation_name: "Слесарно-сборочная (общая сборка)",
              machine_name: "Haas VF-2",
              machine_code: "MILL-CNC-01",
            },
          ],
          total: 1,
        },
      });
    }
    if (path === "/api/technology/cnc-programs/analyze") {
      return route.fulfill({
        json: {
          plane: "XY",
          segments: [
            { idx: 1, line_no: 5, mode: "rapid", x1: 0, y1: 0, x2: 10, y2: 10, z: 50, tool: "T01", code: "G00 X10 Y10" },
            { idx: 2, line_no: 6, mode: "cut", x1: 10, y1: 10, x2: 80, y2: 10, z: -2, tool: "T01", code: "G01 X80 Y10 F400" },
          ],
          bounds: { min_x: 0, max_x: 80, min_y: 0, max_y: 40 },
          rapid_length_mm: 14.1,
          cut_length_mm: 70.0,
          tool_changes: 1,
          estimated_cycle_minutes: 4.8,
          line_count: 12,
          safety_checks: [
            { code: "METRIC", ok: true, label: "Метрическая система (G21 / G71 / MM)" },
            { code: "END", ok: true, label: "Корректный конец программы (M30)" },
          ],
        },
      });
    }
    if (path === "/api/technology/process-plans/registry") {
      return route.fulfill({
        json: {
          items: [
            {
              id: MOCK_PLAN_ID,
              product_name: "Редуктор конический в сборе",
              product_code: "АБВГ.301111.001СБ",
              version: "1.0",
              status: "draft",
              tp_type: "типовой",
              plan_scope: "assembly",
              estd_litera: "П",
              material: "Сборочная единица",
              blank_type: "Комплект КК",
              route_summary: "Слесарно-сборочная",
              route_codes: ["Ц04"],
              normcontrol_status: "passed",
              total_norm_minutes: 84.5,
              planned_unit_cost_rub: 14250,
              created_by: "user",
              created_at: "2026-12-06T12:00:00Z",
              operations_count: 1,
              non_subcontract_ops_count: 1,
              machines_bound_count: 1,
              fixtures_bound_count: 1,
              tooling_in_stock_count: 1,
              tooling_to_order_count: 0,
              kip_bound_count: 1,
              transitions_count: 1,
              readiness_pct: 100,
            },
          ],
          total: 1,
          summary: { total: 1, parts: 0, assemblies: 1, avg_readiness_pct: 100, ready_for_shop: 1 },
        },
      });
    }
    if (path === `/api/technology/process-plans/${MOCK_PLAN_ID}/studio`) {
      return route.fulfill({
        json: {
          readiness: {
            pct: 86,
            stages: [
              { key: "header", title: "Паспорт и заготовка", done: true, detail: "Сборочная единица" },
              { key: "route", title: "Маршрут операций (МК)", done: true, detail: "1 опер." },
              { key: "equipment", title: "Станки, оснастка и уставы", done: false, detail: "Станки 0/1" },
              { key: "transitions", title: "Переходы и режимы (ОК)", done: true, detail: "1 перех." },
              { key: "tooling", title: "Инструмент и КИП (ВО)", done: true, detail: "Инстр. 1" },
              { key: "normcontrol", title: "Себестоимость и НК", done: true, detail: "НК пройден" },
              { key: "release", title: "ЕСТД и выпуск МСЛ", done: false, detail: "Партий: 0" },
            ],
          },
          plan: {
            id: MOCK_PLAN_ID,
            product_name: "Редуктор конический в сборе",
            product_code: "АБВГ.301111.001СБ",
            version: "1.0",
            status: "draft",
            tp_type: "типовой",
            plan_scope: "assembly",
            estd_litera: "П",
            batch_size_default: 10,
            material: "Сборочная единица",
            blank_type: "Комплект КК",
            normcontrol_status: "passed",
            total_norm_minutes: 84.5,
            planned_unit_cost_rub: 14250,
            cost_summary: null,
            bom_id: "bom-1",
          },
          operations: [
            {
              id: "op-1",
              sequence_no: 5,
              operation_code: "005",
              gost_operation_code: "5100",
              name: "Слесарно-сборочная (общая сборка)",
              operation_type: "assembly",
              department_code: "Ц04",
              worker_grade: 4,
              machine_resource_id: null,
              to_minutes: 25,
              tv_minutes: 5,
              tpz_minutes: 15,
              tsht_minutes: 32.5,
              tsht_k_minutes: 34.0,
              is_subcontracted: false,
            },
          ],
          transitions: [
            {
              id: "tr-1",
              operation_id: "op-1",
              transition_no: 1,
              transition_kind: "main",
              text: "Затянуть болты M10 крест-накрест",
              operational_dimension_text: "Mзат = 48 Н·м",
              to_minutes: 8,
            },
          ],
          tooling_links: [],
          bom_allocations: [],
          bom_coverage: { has_bom: true, coverage_pct: 100, is_complete: true, items: [] },
          aux_materials: [],
          sketches: [],
          cnc_programs: [
            {
              id: "cnc-1",
              operation_id: "op-1",
              program_number: "O1005",
              cnc_controller: "Fanuc 0i-TF / 31i",
              gcode_preview: "%\nO1005\nG21 G90 G54\nG00 X10 Y10\nG01 X80 Y10 F400\nM30\n%",
              cycle_time_minutes: 4.8,
              tool_offset_table: [
                { t_number: "T01", h_offset: "H01", d_offset: "D01", tool_name: "Фреза Ø12", rpm: 3200, feed: 400 },
              ],
              status: "verified",
            },
          ],
          batches: [],
        },
      });
    }
    if (path === `/api/technology/shop-floor/${MOCK_QR}`) {
      return route.fulfill({
        json: {
          batch: {
            id: "b-1",
            batch_number: "МСЛ-261206-AB12",
            qr_token: MOCK_QR,
            order_code: "ЗАК-01",
            batch_qty: 10,
            good_qty_current: 10,
            scrap_qty_total: 0,
            status: batchStepStatus === "pending" ? "released" : "in_progress",
          },
          plan: {
            id: MOCK_PLAN_ID,
            product_name: "Редуктор конический в сборе",
            product_code: "АБВГ.301111.001СБ",
            material: "Сталь 40Х",
            estd_litera: "П",
          },
          steps: [
            {
              id: "step-1",
              sequence_no: 5,
              operation_name: "Слесарно-сборочная",
              status: batchStepStatus,
              good_qty: null,
              scrap_qty: 0,
              operator_name: null,
              defect_reason: null,
              transitions: [{ no: 1, text: "Затянуть болты M10", dim: "Mзат=48 Н·м" }],
              tooling: [{ name: "Ключ динамометрический 40-200", code: "KIP-TORQUE-200", status: "in_stock" }],
              cnc_programs: [
            {
              id: "cnc-1",
              operation_id: "op-1",
              program_number: "O1005",
              cnc_controller: "Fanuc 0i-TF / 31i",
              gcode_preview: "%\nO1005\nG21 G90 G54\nG00 X10 Y10\nG01 X80 Y10 F400\nM30\n%",
              cycle_time_minutes: 4.8,
              tool_offset_table: [
                { t_number: "T01", h_offset: "H01", d_offset: "D01", tool_name: "Фреза Ø12", rpm: 3200, feed: 400 },
              ],
              status: "verified",
            },
          ],
            },
          ],
        },
      });
    }
    if (path.endsWith("/report")) {
      batchStepStatus = "in_progress";
      return route.fulfill({ json: { status: "ok" } });
    }
    return route.fulfill({ json: { items: [], total: 0 } });
  });
}

test("CAPP разделы: Таблицы с группировкой (/equipment, /tooling, /technology), 4-шаговый мастер и TechProcess Studio", async ({
  context,
  page,
}) => {
  await setupCommonMocks(context);

  // 1. /equipment grouped table + inspector + Where-Used
  await page.goto("/equipment");
  await expect(page.getByRole("heading", { name: /Парк оборудования, оснастки и КИП/ })).toBeVisible();
  await expect(page.getByText("Вертикально-фрезерный ОЦ Haas VF-2")).toBeVisible();
  await page.getByText("Вертикально-фрезерный ОЦ Haas VF-2").click();
  await expect(page.getByRole("button", { name: /Применяемость в ТП/ })).toBeVisible();

  // 2. /tooling grouped data grid
  await page.goto("/tooling");
  await expect(page.getByRole("heading", { name: /Единый реестр инструмента и сборок/ })).toBeVisible();
  await expect(page.getByText("Фреза концевая ТС Ø12 Z=4")).toBeVisible();
  await expect(page.getByText("Развёртка машинная ТС Ø20 H7")).toBeVisible();

  // 3. /technology enriched registry + Global CNC Programs tab + Delete button
  await page.goto("/technology");
  await expect(page.getByRole("heading", { name: /Технологические процессы/ })).toBeVisible();
  await expect(page.getByText("Редуктор конический в сборе")).toBeVisible();
  await expect(page.getByRole("button", { name: /Удалить ТП Редуктор конический в сборе/ })).toBeVisible();
  await page.getByRole("button", { name: /Программы ЧПУ \(1\)/ }).click();
  await expect(page.getByText("O1005")).toBeVisible();

  // 4. /technology/new 4-step guided wizard
  await page.goto("/technology/new");
  await expect(page.getByRole("heading", { name: /Мастер создания технологического процесса/ })).toBeVisible();
  await page.getByRole("button", { name: /Далее \(Шаг 2\)/ }).click();
  await expect(page.getByText(/Расчёт межоперационных припусков/)).toBeVisible();
  await page.getByRole("button", { name: /Далее \(Шаг 3\)/ }).click();
  await expect(page.getByText(/Конструктор маршрута с привязкой станков/)).toBeVisible();

  // 5. /technology/[id] Studio IDE: 7-step bar, Transitions table, CNC Studio + 2D backplot, Spreadsheet mode, ГОСТ PDF, Delete TP
  await page.goto(`/technology/${MOCK_PLAN_ID}`);
  await expect(page.getByRole("heading", { name: "Редуктор конический в сборе" })).toBeVisible();
  await expect(page.getByRole("button", { name: /Удалить техпроцесс/ })).toBeVisible();
  await expect(page.getByText(/Пошаговое заполнение ТП/)).toBeVisible();
  await expect(page.locator('input[value="Затянуть болты M10 крест-накрест"]')).toBeVisible();
  await page.getByRole("button", { name: /УП для ЧПУ \(1\)/ }).click();
  await expect(page.getByRole("img", { name: /Визуализация траектории ЧПУ/ })).toBeVisible();
  await page.getByRole("button", { name: /Маршрут и операции/ }).click();
  await page.getByRole("button", { name: /Сквозная таблица МК/ }).click();
  await expect(page.getByText(/Сквозная маршрутно-операционная таблица/)).toBeVisible();
  await page.getByRole("button", { name: /Карты ГОСТ/ }).click();
  await expect(page.getByText("Скачать комплект PDF (ГОСТ 3.1103)")).toBeVisible();
});

test("Мобильная раскладка (390×844): /equipment, /technology и цеховой экран МСЛ без горизонтального скролла", async ({
  context,
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await setupCommonMocks(context);

  for (const url of ["/equipment", "/tooling", "/technology", `/technology/shop-floor/${MOCK_QR}`]) {
    await page.goto(url);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  }

  await expect(page.getByText("МСЛ-261206-AB12")).toBeVisible();
  await page.getByRole("button", { name: /Принять в работу/ }).click();
  await expect(page.getByText("В работе")).toBeVisible();
});
