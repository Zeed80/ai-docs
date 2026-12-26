import { test, expect, type Page, type BrowserContext } from "@playwright/test";

const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
  "base64",
);

const gen2dId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

const cadAgent2dGeneration = {
  id: gen2dId,
  owner_sub: "e2e-user",
  operation: "vectorize",
  status: "done",
  prompt: "synth_plate_0.png",
  error: null,
  created_at: "2026-12-26T12:00:00Z",
  updated_at: "2026-12-26T12:02:00Z",
  params: {
    vectorize_method: "cad_agent_2d",
    requested_vectorize_method: "cad_agent_2d",
    digitization_type: "auto",
    source_filename: "synth_plate_0.png",
    cad_artifact_revision: 0,
    cad_agent_2d_report: {
      method: "cad_agent_2d",
      ok: true,
      build_status: "built_verified",
      entities_total: 84,
      recall_4px: 0.98,
      precision_4px: 0.96,
      turns: 12,
    },
    views_reading: {
      method: "cad_agent_2d",
      engine: "cad_agent_2d",
      ok: true,
      degraded: false,
      build_status: "built_verified",
      reason: "2D-чертёж принят арбитром: сущностей=84, надписи=100%, размеры=100%",
      methods_read: ["redraw-eskd-2d"],
      assumptions: [],
      operator_questions: [],
      verdict: {
        build_status: "built_verified",
        degraded: false,
        summary_ru: "2D-чертёж принят арбитром",
        review_reasons: [],
      },
      agent_trace: [
        {
          step: 1,
          tool: "sheet.overview",
          label: "Обзор чертежа",
          ok: true,
          summary: "Обзор листа прикреплён.",
          thumbnail_ref: "image-gen/e2e/step_001.png",
          elapsed_s: 1.5,
        },
        {
          step: 2,
          tool: "verify.dimensions",
          label: "Проверка размеров 2D",
          ok: true,
          summary: "Согласовано 6/6 (100%).",
          thumbnail_ref: null,
          elapsed_s: 0.4,
        },
      ],
    },
  },
  source_image_paths: ["image-gen/e2e/synth_plate_0.png"],
  mask_path: null,
  has_result: true,
  result_url: `/api/image-gen/${gen2dId}/result`,
  thumbnail_url: `/api/image-gen/${gen2dId}/thumbnail`,
};

async function install2dMocks(
  page: Page,
  context: BrowserContext,
  onGenerate?: (body: Record<string, unknown>) => void,
) {
  await context.addCookies([
    { name: "access_token", value: "e2e-token", domain: "127.0.0.1", path: "/" },
    { name: "access_token", value: "e2e-token", domain: "localhost", path: "/" },
    { name: "NEXT_LOCALE", value: "ru", domain: "127.0.0.1", path: "/" },
    { name: "NEXT_LOCALE", value: "ru", domain: "localhost", path: "/" },
  ]);

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const pathname = url.pathname;
    const json = (data: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(data),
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
    if (pathname === "/api/chat/sessions") {
      return json([]);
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
      return json([cadAgent2dGeneration]);
    }
    if (pathname === "/api/image-gen/upload-source" && req.method() === "POST") {
      return json({ path: "image-gen/e2e/synth_plate_0.png" });
    }
    if (
      (pathname === "/api/image-gen" || pathname === "/api/image-gen/generate") &&
      req.method() === "POST"
    ) {
      const body = req.postDataJSON() as Record<string, unknown>;
      onGenerate?.(body);
      return json(cadAgent2dGeneration, 200);
    }
    if (pathname === `/api/image-gen/${gen2dId}` && req.method() === "GET") {
      return json(cadAgent2dGeneration);
    }
    if (pathname.endsWith("/cad-ir")) {
      return json({ entities: [], review: [], unresolved_regions: [] });
    }
    if (
      pathname.endsWith("/agent-step-thumbnail") ||
      pathname.endsWith("/source") ||
      pathname.endsWith("/result") ||
      pathname.endsWith("/thumbnail")
    ) {
      return route.fulfill({ status: 200, contentType: "image/png", body: TINY_PNG });
    }
    if (pathname === "/api/dashboard/feed") {
      return json({ total: 0, items: [] });
    }
    if (pathname.includes("/engineering-graphs/") || pathname.endsWith("/model-graph")) {
      return json({ detail: "Not found" }, 404);
    }
    if (pathname === "/api/quarantine/count" || pathname === "/api/notifications/unread-count") {
      return json({ count: 0 });
    }
    return json({});
  });
}

test("selects 2D sub-mode cad_agent_2d (Перечертить по ЕСКД) on /cad and opens /cad/[id]", async ({
  page,
  context,
}) => {
  let capturedGenerateBody: Record<string, unknown> | null = null;
  await install2dMocks(page, context, (body) => {
    capturedGenerateBody = body;
  });

  await page.goto("/cad");
  const mode2dBtn = page.getByRole("button", { name: "2D чертёж" });
  await expect(mode2dBtn).toBeVisible();
  await mode2dBtn.click();

  const select2d = page.getByTestId("engine-2d-select");
  await expect(select2d).toBeVisible();
  await expect(select2d).toHaveValue("cad_agent_2d");
  await expect(select2d.locator('option[value="flat_svg"]')).toHaveText("Копия листа");
  await expect(select2d.locator('option[value="cad_agent_2d"]')).toContainText(
    "Перечертить по ЕСКД",
  );
  await select2d.selectOption("flat_svg");
  await expect(select2d).toHaveValue("flat_svg");
  await select2d.selectOption("cad_agent_2d");
  await expect(select2d).toHaveValue("cad_agent_2d");

  const scanInput = page.locator('input[type="file"][multiple]');
  await scanInput.setInputFiles({
    name: "synth_plate_0.png",
    mimeType: "image/png",
    buffer: TINY_PNG,
  });

  await page.waitForURL(`**/cad/${gen2dId}`);
  expect(capturedGenerateBody).not.toBeNull();
  expect((capturedGenerateBody!.params as Record<string, unknown>).vectorize_method).toBe(
    "cad_agent_2d",
  );
});

for (const vp of [
  { width: 320, height: 640 },
  { width: 412, height: 915 },
]) {
  test(`mobile viewport ${vp.width}x${vp.height} has no horizontal overflow on 2D /cad`, async ({
    page,
    context,
  }) => {
    await page.setViewportSize(vp);
    await install2dMocks(page, context);
    await page.goto("/cad");
    const mode2dBtn = page.getByRole("button", { name: "2D чертёж" });
    await expect(mode2dBtn).toBeVisible();
    await mode2dBtn.click();
    await expect(page.getByTestId("engine-2d-select")).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  });
}
