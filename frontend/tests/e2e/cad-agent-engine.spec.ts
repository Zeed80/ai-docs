import { expect, test, type BrowserContext, type Page, type Route } from "@playwright/test";

const generationId = "77777777-7777-4777-8777-777777777777";
const runningGenId = "88888888-8888-4888-8888-888888888888";

const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z2S8AAAAASUVORK5CYII=",
  "base64",
);

const TINY_ASCII_STL = [
  "solid shaft",
  "  facet normal 0 0 1",
  "    outer loop",
  "      vertex 0 0 0",
  "      vertex 10 0 0",
  "      vertex 0 10 0",
  "    endloop",
  "  endfacet",
  "endsolid shaft",
].join("\n");

const cadAgentGeneration = {
  id: generationId,
  operation: "vectorize",
  status: "done",
  progress: null,
  prompt: "shaft_detail.png",
  negative_prompt: null,
  params: {
    vectorize_method: "cad_agent",
    source_filename: "shaft_detail.png",
    cad_agent_trace: [
      {
        step: 1,
        tool: "sheet.overview",
        label: "Обзор чертежа",
        ok: true,
        summary: "Обзор листа (2048×1440 px) с координатной рамкой прикреплён.",
        thumbnail_ref: "image-gen/e2e/step_001.png",
        elapsed_s: 2.1,
      },
      {
        step: 2,
        tool: "methods.read",
        label: "Чтение методики",
        ok: true,
        summary: "Загружена методика 'rotation-bodies' (39 строк).",
        thumbnail_ref: null,
        elapsed_s: 1.4,
      },
      {
        step: 3,
        tool: "verify.reproject",
        label: "Проверка перепроекции на лист",
        ok: true,
        summary: "body_supported=92%, sheet_explained=88%, F1=90%.",
        thumbnail_ref: "image-gen/e2e/step_003.png",
        elapsed_s: 3.5,
      },
    ],
    cad_agent_verdict: {
      build_status: "preview_review_required",
      degraded: true,
      selected_build_id: "b2",
      summary_ru: "Требуется проверка: Допущение (guessed): chamfer=1.0",
      review_reasons: ["Допущение (guessed): chamfer=1.0"],
      blockers: [{ code: "GUESSED_ASSUMPTION", subject: "chamfer", detail: "Не указана на виде" }],
    },
    views_reading: {
      method: "cad_agent",
      engine: "cad_native",
      ok: true,
      degraded: true,
      build_status: "preview_review_required",
      profile: {
        kind: "cad_native",
        part_name: "Вал ступенчатый",
        bounds_mm: [120, 40, 40],
      },
      features: [{ kind: "brep", label: "Вал" }],
      coverage: {
        explained: ["Ø40", "120"],
        missing: [],
        share: 1.0,
      },
      turns: 3,
      methods_read: ["rotation-bodies", "verification-loop"],
      assumptions: [{ parameter: "chamfer", value: 1.0, reason: "Фаска принята по ТТ" }],
      operator_questions: [{ question: "Подтвердите фаску 1×45° на левом торце" }],
      verdict: {
        build_status: "preview_review_required",
        degraded: true,
        selected_build_id: "b2",
        summary_ru: "Требуется проверка: Допущение (guessed): chamfer=1.0",
        review_reasons: ["Допущение (guessed): chamfer=1.0"],
      },
      agent_trace: [
        {
          step: 1,
          tool: "sheet.overview",
          label: "Обзор чертежа",
          ok: true,
          summary: "Обзор листа (2048×1440 px) с координатной рамкой прикреплён.",
          thumbnail_ref: "image-gen/e2e/step_001.png",
          elapsed_s: 2.1,
        },
        {
          step: 2,
          tool: "methods.read",
          label: "Чтение методики",
          ok: true,
          summary: "Загружена методика 'rotation-bodies' (39 строк).",
          thumbnail_ref: null,
          elapsed_s: 1.4,
        },
        {
          step: 3,
          tool: "verify.reproject",
          label: "Проверка перепроекции на лист",
          ok: true,
          summary: "body_supported=92%, sheet_explained=88%, F1=90%.",
          thumbnail_ref: "image-gen/e2e/step_003.png",
          elapsed_s: 3.5,
        },
      ],
      cad_api_code: 'result = Part.makeCylinder(20, 120)',
      sheet_compare: {
        ok: false,
        matched_labels_count: 4,
        total_source_labels: 5,
        label_coverage_share: 0.8,
        missing_labels: [
          { id: "L5", text: "M12×1,5", kind: "thread", value: 12.0, view_id: "v1" },
        ],
        matched_views_count: 1,
        total_source_views: 2,
        missing_views: [
          {
            view_id: "v2",
            role: "section",
            has_hatch: true,
            reason: "На исходном листе есть разрез/сечение, на построенном листе аналог отсутствует",
          },
        ],
      },
    },
    solid_3d: {
      built: true,
      paths: {
        stl: "model.stl",
        step: "model.step",
        brep: "base.brep",
      },
    },
  },
  source_image_paths: ["image-gen/e2e/shaft_detail.png"],
  mask_path: null,
  has_result: true,
  error: null,
  parent_id: null,
  accepted: false,
  workflow_id: null,
  created_at: "2026-12-25T12:00:00Z",
  source_document_id: null,
  case_id: null,
};

const runningAgentGeneration = {
  ...cadAgentGeneration,
  id: runningGenId,
  status: "running",
  params: {
    vectorize_method: "cad_agent",
    source_filename: "housing_live.png",
    cad_agent_trace: [
      {
        step: 1,
        tool: "sheet.overview",
        label: "Обзор чертежа",
        ok: true,
        summary: "Обзор листа готов.",
        thumbnail_ref: "image-gen/e2e/step_001.png",
        elapsed_s: 1.8,
      },
    ],
  },
};

async function installAgentMocks(
  page: Page,
  context: BrowserContext,
  onGenerate?: (payload: Record<string, unknown>) => void,
) {
  await context.addCookies([
    { name: "access_token", value: "e2e-token", domain: "127.0.0.1", path: "/" },
    { name: "access_token", value: "e2e-token", domain: "localhost", path: "/" },
    { name: "NEXT_LOCALE", value: "ru", domain: "127.0.0.1", path: "/" },
    { name: "NEXT_LOCALE", value: "ru", domain: "localhost", path: "/" },
  ]);

  let cancelCalled = false;

  await page.route("**/api/**", async (route: Route) => {
    const req = route.request();
    const url = new URL(req.url());
    const { pathname } = url;

    const json = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
      });

    if (pathname === "/api/auth/me") {
      return json({
        sub: "e2e-user",
        username: "engineer",
        email: "engineer@example.com",
        name: "Engineer",
        roles: ["admin", "user"],
        groups: [],
        auth_enabled: true,
      });
    }
    if (pathname === "/api/ai/config" || pathname === "/api/image-gen/upscale-settings") {
      return json({
        cad_upscale: {
          enabled: false,
          enabled_source: "settings",
          env_enabled: false,
          min_line_px: 3,
          max_factor: 2,
          timeout_s: 30,
          min_agreement: 0.7,
          limits: {
            min_line_px: [1, 10],
            max_factor: [1, 4],
            timeout_s: [5, 120],
            min_agreement: [0.5, 1],
          },
        },
      });
    }
    if (
      pathname === "/api/image-gen/vectorizer-development-status" ||
      pathname === "/api/image-gen/vectorizer-status"
    ) {
      return json({});
    }
    if (
      (pathname === "/api/image-gen" || pathname === "/api/image-gen/generations") &&
      req.method() === "GET"
    ) {
      return json([cadAgentGeneration]);
    }
    if (pathname === "/api/image-gen/upload-source" && req.method() === "POST") {
      return json({ path: "image-gen/e2e/shaft_detail.png" });
    }
    if (
      (pathname === "/api/image-gen" || pathname === "/api/image-gen/generate") &&
      req.method() === "POST"
    ) {
      const body = req.postDataJSON() as Record<string, unknown>;
      onGenerate?.(body);
      return json(cadAgentGeneration, 200);
    }
    if (pathname === `/api/image-gen/${generationId}` && req.method() === "GET") {
      return json(cadAgentGeneration);
    }
    if (pathname === `/api/image-gen/${runningGenId}` && req.method() === "GET") {
      return json(runningAgentGeneration);
    }
    if (pathname === `/api/image-gen/${runningGenId}/cancel` && req.method() === "POST") {
      cancelCalled = true;
      return json({ ok: true, status: "cancel_requested" });
    }
    if (pathname.endsWith("/cad-ir")) {
      return json({});
    }
    if (pathname.endsWith("/agent-step-thumbnail") || pathname.endsWith("/source")) {
      return route.fulfill({ status: 200, contentType: "image/png", body: TINY_PNG });
    }
    if (pathname.endsWith("/solid-preview")) {
      return route.fulfill({ status: 200, contentType: "model/stl", body: TINY_ASCII_STL });
    }
    if (pathname.includes("/engineering-graphs/") || pathname.endsWith("/model-graph")) {
      return json({ detail: "Not found" }, 404);
    }
    if (pathname === "/api/chat/sessions" && req.method() === "GET") {
      return json([]);
    }
    if (pathname === "/api/dashboard/feed") {
      return json({ total: 0, items: [] });
    }
    if (pathname === "/api/quarantine/count" || pathname === "/api/notifications/unread-count") {
      return json({ count: 0 });
    }
    return json({});
  });

  return { wasCancelCalled: () => cancelCalled };
}

test("selects cad_agent on /cad and renders trace, verdict, assumptions, and cancel on /cad/[id]", async ({
  page,
  context,
}) => {
  let capturedGenerateBody: Record<string, unknown> | null = null;
  const { wasCancelCalled } = await installAgentMocks(page, context, (payload) => {
    capturedGenerateBody = payload;
  });

  await page.goto("/cad");
  const engineSelect = page.getByRole("combobox", { name: "Метод оцифровки" });
  await expect(engineSelect).toBeVisible();
  await expect(engineSelect.locator('option[value="cad_agent"]')).toHaveCount(1);
  // Owner decision 2026-12-28: 3D mode defaults to cad_agent on load
  await expect(engineSelect).toHaveValue("cad_agent");

  const scanInput = page.locator('input[type="file"][multiple]');
  await scanInput.setInputFiles({
    name: "shaft_detail.png",
    mimeType: "image/png",
    buffer: TINY_PNG,
  });

  await page.waitForURL(`**/cad/${generationId}`);
  expect(capturedGenerateBody).not.toBeNull();
  expect((capturedGenerateBody!.params as Record<string, unknown>).vectorize_method).toBe(
    "cad_agent",
  );

  await expect(page.getByTestId("cad-agent-trace-panel")).toBeVisible();
  await expect(page.getByTestId("cad-agent-verdict")).toContainText("Требуется проверка");
  await expect(page.getByTestId("cad-agent-assumptions")).toContainText("chamfer");
  await expect(page.getByTestId("cad-agent-questions")).toContainText("Подтвердите фаску");
  await expect(page.getByTestId("cad-agent-trace-step")).toHaveCount(3);
  await expect(page.getByTestId("cad-agent-trace-step").first()).toContainText("Обзор чертежа");
  await expect(page.getByTestId("sheet-compare-panel")).toBeVisible();
  await expect(page.getByTestId("sheet-compare-panel")).toContainText("M12×1,5");
  await expect(page.getByTestId("sheet-compare-panel")).toContainText("разрез/сечение");

  await page.goto(`/cad/${runningGenId}`, { waitUntil: "domcontentloaded" });
  const cancelBtn = page.getByRole("button", { name: /Остановить и сохранить/i });
  await expect(cancelBtn).toBeVisible();
  await cancelBtn.click();
  expect(wasCancelCalled()).toBe(true);
});

for (const vp of [
  { width: 320, height: 640 },
  { width: 412, height: 915 },
]) {
  test(`mobile viewport ${vp.width}x${vp.height} has no horizontal overflow on /cad/[id]`, async ({
    page,
    context,
  }) => {
    await page.setViewportSize(vp);
    await installAgentMocks(page, context);
    await page.goto(`/cad/${generationId}`, { waitUntil: "domcontentloaded" });
    await expect(page.getByTestId("cad-agent-trace-panel")).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  });
}
