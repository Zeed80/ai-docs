import { expect, test, type BrowserContext, type Page, type Route } from "@playwright/test";

async function setAuthCookie(context: BrowserContext) {
  await context.addCookies([
    {
      name: "access_token",
      value: "e2e-token",
      domain: "127.0.0.1",
      path: "/",
    },
  ]);
}

const generation = {
  id: "11111111-1111-4111-8111-111111111111",
  job_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  operation: "generate",
  status: "queued",
  progress: { value: 15, max: 100, pct: 15, node: "KSampler", ts: 1 },
  prompt: "мобильный тест очереди",
  negative_prompt: null,
  params: {},
  source_image_paths: [],
  mask_path: null,
  has_result: false,
  error: null,
  parent_id: null,
  accepted: false,
  workflow_id: null,
  created_at: "2026-07-07T12:00:00Z",
  source_document_id: null,
  case_id: null,
};

const job = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  kind: "image_generation",
  status: "queued",
  resource: "comfyui",
  title: "мобильный тест очереди",
  priority: 0,
  position: 1,
  eta_seconds: 180,
  owner_sub: "e2e",
  created_at: "2026-07-07T12:00:00Z",
  queued_at: "2026-07-07T12:00:00Z",
  started_at: null,
  finished_at: null,
  cancel_requested_at: null,
  generation_id: generation.id,
  lora_run_id: null,
  linked_status: "queued",
  progress: generation.progress,
  error: null,
  can_cancel: true,
  can_retry: false,
  meta: {},
};

async function mockStudioApi(page: Page) {
  await page.route("**/api/**", async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());

    if (url.pathname === "/api/auth/me") {
      return route.fulfill({
        json: {
          sub: "e2e",
          email: "e2e@example.local",
          name: "E2E User",
          preferred_username: "e2e",
          roles: ["admin"],
          groups: [],
        },
      });
    }
    if (url.pathname === "/api/image-gen" && request.method() === "GET") {
      return route.fulfill({ json: { items: [generation] } });
    }
    if (url.pathname === `/api/image-gen/${generation.id}`) {
      return route.fulfill({ json: generation });
    }
    if (url.pathname === "/api/studio/queue") {
      return route.fulfill({ json: { items: [job] } });
    }
    if (url.pathname === "/api/studio/queue/stats") {
      return route.fulfill({
        json: {
          control: { paused: false, drain: false, reason: null, updated_at: null, updated_by: null },
          limits: { global_active: 30, per_user_active: 4, operator_active: 12 },
          totals: { queued: 1 },
          active: 1,
          by_resource: { comfyui: { queued: 1 } },
          by_kind: { image_generation: { queued: 1 } },
          avg_wait_seconds_24h: 12,
          avg_runtime_seconds_24h: 118,
        },
      });
    }
    if (url.pathname === "/api/lora/gpu-status") {
      return route.fulfill({ json: { training_lock: null } });
    }
    if (url.pathname.includes("/priority") || url.pathname.includes("/cancel")) {
      return route.fulfill({ json: job });
    }
    if (url.pathname === "/api/studio/queue/control") {
      return route.fulfill({
        json: { paused: true, drain: false, reason: "E2E", updated_at: "2026-07-07T12:00:00Z", updated_by: "e2e" },
      });
    }
    if (url.pathname === "/api/studio/queue/bulk-cancel") {
      return route.fulfill({ json: { cancelled: 1 } });
    }
    if (url.pathname === "/api/notifications/unread-count") {
      return route.fulfill({ json: { count: 0 } });
    }
    if (url.pathname === "/api/dashboard/feed") {
      return route.fulfill({ json: { total: 0, items: [] } });
    }
    if (url.pathname === "/api/quarantine/count") {
      return route.fulfill({ json: { count: 0 } });
    }
    return route.fulfill({ json: {} });
  });
}

test("studio queue works on mobile viewport", async ({ page, context }) => {
  await setAuthCookie(context);
  await mockStudioApi(page);
  await page.setViewportSize({ width: 390, height: 844 });

  await page.goto("/studio");
  await page.getByRole("button", { name: "Очередь" }).click();

  await expect(page.getByText("Очередь задач").first()).toBeVisible();
  await expect(page.getByText("1/30").first()).toBeVisible();
  await expect(page.getByText("мобильный тест очереди").first()).toBeVisible();
  await expect(page.getByText("ETA 3m").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Пауза" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Отменить pending" })).toBeVisible();

  await page.locator("select").first().selectOption("queued,waiting_resource,running,cancel_requested");
  await page.getByRole("button", { name: "OK", exact: true }).click();
  await page.getByRole("button", { name: "Отменить" }).click();
});

const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2f0AAAAASUVORK5CYII=",
  "base64",
);

const LONG_IDEOGRAM_JSON = JSON.stringify({
  instruction_caption: {
    high_level_instruction:
      "Perform an exact frontal 2D orthographic CAD restoration, trapezoidal/keystone perspective rectification, and background cleanup of the flat Russian GOST/ESKD technical drawing sheet in image 1.",
    content_change_instructions: [
      { type: "background_removal", desc: "A".repeat(800) },
    ],
  },
});

const doneCleanupGen = {
  id: "22222222-2222-4222-8222-222222222222",
  job_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  operation: "cleanup",
  status: "done",
  progress: null,
  prompt: LONG_IDEOGRAM_JSON,
  negative_prompt: null,
  params: { perspective_fix: "auto" },
  source_image_paths: ["image-gen-src/u/src.jpg"],
  mask_path: null,
  has_result: true,
  error: null,
  parent_id: null,
  accepted: false,
  workflow_id: "wf-ideogram",
  created_at: "2026-12-23T12:00:00Z",
  source_document_id: null,
  case_id: null,
};

async function mockRichStudioApi(page: Page) {
  await page.route("**/api/**", async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());

    if (url.pathname === "/api/auth/me") {
      return route.fulfill({
        json: {
          sub: "e2e",
          email: "e2e@example.local",
          name: "E2E User",
          preferred_username: "e2e",
          roles: ["admin"],
          groups: [],
        },
      });
    }
    if (url.pathname === "/api/image-gen/workflows/list") {
      return route.fulfill({
        json: {
          items: [
            {
              id: "wf-ideogram",
              key: "cleanup_ideogram46",
              title:
                "Очистка: фото → чистый чертёж (Ideogram 4.6, точный JSON без искажений)",
              description:
                "Очистка и восстановление скана/фото чертежа на Ideogram 4.6",
              operation: "cleanup",
              category: "process",
              is_builtin: true,
              enabled: true,
              graph: {},
              inject_map: {},
              params_schema: {
                steps: { type: "int", default: 20, label: "Шаги" },
              },
            },
          ],
        },
      });
    }
    if (url.pathname === "/api/image-gen" && request.method() === "GET") {
      return route.fulfill({ json: { items: [doneCleanupGen, generation] } });
    }
    if (url.pathname === `/api/image-gen/${doneCleanupGen.id}/result`) {
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        headers: {
          "Content-Disposition": 'attachment; filename="studio-plan-66.png"',
        },
        body: TINY_PNG,
      });
    }
    if (url.pathname === `/api/image-gen/${doneCleanupGen.id}/source`) {
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        body: TINY_PNG,
      });
    }
    if (url.pathname === "/api/studio/queue") {
      return route.fulfill({ json: { items: [job] } });
    }
    if (url.pathname === "/api/studio/queue/stats") {
      return route.fulfill({
        json: {
          control: { paused: false, drain: false, reason: null },
          limits: { global_active: 30, per_user_active: 4, operator_active: 12 },
          totals: { queued: 1 },
          active: 1,
        },
      });
    }
    if (url.pathname === "/api/lora/gpu-status") {
      return route.fulfill({ json: { training_lock: null } });
    }
    if (url.pathname === "/api/image-gen/upscale-settings") {
      return route.fulfill({ json: { enabled: true } });
    }
    return route.fulfill({ json: { items: [], count: 0, total: 0 } });
  });
}

for (const vp of [
  { name: "320px", width: 320, height: 658 },
  { name: "412px", width: 412, height: 915 },
]) {
  test(`studio fits mobile viewport without horizontal overflow (${vp.name})`, async ({
    page,
    context,
  }) => {
    await setAuthCookie(context);
    await mockRichStudioApi(page);
    await page.setViewportSize({ width: vp.width, height: vp.height });

    await page.goto("/studio");
    await expect(page.getByRole("button", { name: "Параметры" })).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Результаты/ }),
    ).toBeVisible();

    const checkNoOverflow = async (label: string) => {
      const scrollW = await page.evaluate(() => document.body.scrollWidth);
      expect(scrollW, `${label}: body.scrollWidth`).toBeLessThanOrEqual(
        vp.width + 2,
      );
    };

    await checkNoOverflow("compose");

    // 1-tap switch to Results shows gallery immediately at top.
    await page.getByRole("button", { name: /Результаты/ }).click();
    await expect(page.getByText("cleanup").first()).toBeVisible();
    await checkNoOverflow("results");

    // Workflows tab also fits cleanly on mobile.
    await page.getByRole("button", { name: "Воркфлоу" }).click();
    await expect(page.getByText(/Очистка: фото/).first()).toBeVisible();
    await checkNoOverflow("workflows");
  });
}

test("mobile app viewer zooms, saves to Android Gallery, and shares via Capacitor", async ({
  page,
  context,
}) => {
  await setAuthCookie(context);
  await mockRichStudioApi(page);
  await page.addInitScript(() => {
    (window as unknown as Record<string, unknown>).__nativeCalls = {
      saved: [] as Array<{ dataUrl: string; name: string }>,
      written: [] as Array<Record<string, unknown>>,
      shared: [] as Array<Record<string, unknown>>,
    };
    const calls = (window as unknown as Record<string, unknown>).__nativeCalls as {
      saved: Array<{ dataUrl: string; name: string }>;
      written: Array<Record<string, unknown>>;
      shared: Array<Record<string, unknown>>;
    };
    (window as unknown as Record<string, unknown>).AidocsBlob = {
      saveNamed: (dataUrl: string, name: string) => {
        calls.saved.push({ dataUrl, name });
        return "GALLERY";
      },
    };
    (window as unknown as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      getPlatform: () => "android",
      Plugins: {
        Filesystem: {
          writeFile: async (opts: Record<string, unknown>) => {
            calls.written.push(opts);
            return { uri: `file:///cache/${String(opts.path || "f.png")}` };
          },
        },
        Share: {
          share: async (opts: Record<string, unknown>) => {
            calls.shared.push(opts);
            return {};
          },
        },
      },
    };
  });
  await page.setViewportSize({ width: 390, height: 844 });

  await page.goto("/studio");
  await page.getByRole("button", { name: /Результаты/ }).click();
  await page.getByText("cleanup").first().click();

  // Open full-screen touch viewer, toggle zoom and source/result, save & share.
  await page.getByRole("button", { name: "Открыть", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "2×" }).click();
  await dialog.getByRole("button", { name: "Источник" }).click();
  await dialog.getByRole("button", { name: "Результат" }).click();

  await dialog.getByRole("button", { name: "Сохранить" }).click();
  await expect(dialog.getByText(/Сохранено в Галерею/)).toBeVisible();

  await dialog.getByRole("button", { name: "Поделиться" }).click();
  await expect
    .poll(async () => {
      const calls = await page.evaluate(
        () =>
          (window as unknown as Record<string, unknown>).__nativeCalls as {
            saved: Array<{ name: string }>;
            written: Array<{ path: string }>;
            shared: Array<{ files?: string[] }>;
          },
      );
      return {
        saved: calls.saved.length,
        savedName: calls.saved[0]?.name ?? "",
        written: calls.written.length,
        shared: calls.shared.length,
        sharedFile: calls.shared[0]?.files?.[0] ?? "",
      };
    })
    .toEqual({
      saved: 1,
      savedName: "studio-plan-66.png",
      written: 1,
      shared: 1,
      sharedFile: "file:///cache/studio-plan-66.png",
    });
});
