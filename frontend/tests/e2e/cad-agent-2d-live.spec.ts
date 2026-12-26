// R0.3 live product E2E for cad_agent_2d (ZERO API mocks, real prod stack).
// Runs only when PLAYWRIGHT_LIVE_CAD_E2E=1 and PLAYWRIGHT_LIVE_BASE_URL=https://localhost.
import fs from "node:fs";
import path from "node:path";

import { expect, test } from "@playwright/test";

test.skip(
  process.env.PLAYWRIGHT_LIVE_CAD_E2E !== "1",
  "Runs only against live prod stack when PLAYWRIGHT_LIVE_CAD_E2E=1",
);

test("R0.3 live unmocked E2E: /cad -> cad_agent_2d -> Celery -> CadIR -> /cad/[id]/editor", async ({
  browser,
}) => {
  test.setTimeout(2_400_000); // 40 min ceiling for Unlimited-SVG + local Strata

  const baseURL = (
    process.env.PLAYWRIGHT_LIVE_BASE_URL || "http://127.0.0.1:13000"
  ).replace(/\/+$/, "");
  const apiBase = (
    process.env.PLAYWRIGHT_LIVE_API_URL || baseURL
  ).replace(/\/+$/, "");
  const apiKey = process.env.PLAYWRIGHT_API_KEY?.trim() || "";

  const sheetPath = path.resolve(
    process.cwd(),
    "..",
    process.env.PLAYWRIGHT_LIVE_CAD_SHEET ||
      "cad-dataset-out/digitization-bench/assets/png/synth_plate_0.png",
  );
  expect(fs.existsSync(sheetPath), `Missing sheet file: ${sheetPath}`).toBe(true);

  const outJsonPath =
    process.env.PLAYWRIGHT_LIVE_OUT_JSON || "/tmp/r0_3_sheet1_playwright.json";

  // Create real browser context with zero route mocks.
  const context = await browser.newContext({
    baseURL,
    ignoreHTTPSErrors: true,
    ...(apiKey ? { extraHTTPHeaders: { "X-API-Key": apiKey } } : {}),
  });

  if (apiKey) {
    const qrCreate = await context.request.post(`${apiBase}/api/auth/qr-login/create`);
    expect(qrCreate.status(), `qr-login/create failed: ${await qrCreate.text()}`).toBe(200);
    const qrData = (await qrCreate.json()) as { token: string };
    expect(qrData.token).toBeTruthy();

    const qrRedeem = await context.request.post(`${apiBase}/api/auth/qr-login/redeem`, {
      data: { token: qrData.token },
    });
    expect(qrRedeem.status(), `qr-login/redeem failed: ${await qrRedeem.text()}`).toBe(200);
  } else {
    // Standard playwright.config.ts APP_ENV=development mode (AUTH_ENABLED=false):
    // middleware.ts only checks presence of access_token cookie.
    const host = new URL(baseURL).hostname;
    await context.addCookies([
      { name: "access_token", value: "e2e-token", domain: host, path: "/" },
    ]);
  }

  const page = await context.newPage();
  const pageErrors: string[] = [];
  const server5xx: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(String(err)));
  page.on("response", (resp) => {
    if (resp.status() >= 500) {
      server5xx.push(`${resp.status()} ${resp.url()}`);
    }
  });

  const t0 = Date.now();
  await page.goto("/cad");

  const mode2dBtn = page.getByRole("button", { name: "2D чертёж" });
  await expect(mode2dBtn).toBeVisible({ timeout: 20_000 });
  await mode2dBtn.click();

  // Verify R0.4 in live UI: 2D defaults to flat_svg ("Копия листа")
  const select2d = page.getByTestId("engine-2d-select");
  await expect(select2d).toBeVisible();
  await expect(select2d).toHaveValue("flat_svg");

  // Explicitly choose cad_agent_2d ("Перечертить по ЕСКД")
  await select2d.selectOption("cad_agent_2d");
  await expect(select2d).toHaveValue("cad_agent_2d");

  // Upload real sheet through the UI file input (zero mocks)
  const scanInput = page.locator('input[type="file"][multiple][accept*=".png"]').first();
  await scanInput.setInputFiles(sheetPath);

  await page.waitForURL(/\/cad\/[0-9a-f-]{36}/i, { timeout: 60_000 });
  const match = page.url().match(/\/cad\/([0-9a-f-]{36})/i);
  expect(match, `Unexpected URL after upload: ${page.url()}`).not.toBeNull();
  const genId = match![1];

  // Poll real backend GET /api/image-gen/<id> until Celery run_cad_agent -> _run finishes
  let genPayload: Record<string, unknown> = {};
  let status = "queued";
  const deadline = Date.now() + 2_100_000;
  while (Date.now() < deadline) {
    const resp = await context.request.get(`${apiBase}/api/image-gen/${genId}`);
    expect(resp.status()).toBe(200);
    genPayload = (await resp.json()) as Record<string, unknown>;
    status = String(genPayload.status || "");
    if (status === "done" || status === "failed" || status === "error" || status === "cancelled") {
      break;
    }
    await page.waitForTimeout(5_000);
  }

  const elapsedS = Math.round(((Date.now() - t0) / 1000) * 100) / 100;
  expect(status, `Generation ended with error: ${String(genPayload.error || "")}`).toBe("done");

  const params = (genPayload.params || {}) as Record<string, unknown>;
  expect(params.vectorize_method).toBe("cad_agent_2d");

  // Verify D-R0b fix live: cad_agent_trace is an array of step objects (not dict key strings)
  const trace = params.cad_agent_trace;
  expect(Array.isArray(trace)).toBe(true);
  if (Array.isArray(trace) && trace.length > 0) {
    for (const entry of trace) {
      expect(typeof entry).toBe("object");
      expect(entry).not.toBeNull();
      expect("step" in (entry as Record<string, unknown>)).toBe(true);
      expect("tool" in (entry as Record<string, unknown>)).toBe(true);
    }
  }

  // Verify CadIR revision exists and has entities > 0
  const irResp = await context.request.get(`${apiBase}/api/image-gen/${genId}/ir`);
  expect(irResp.status()).toBe(200);
  const irPayload = (await irResp.json()) as {
    revision: number;
    origin?: string;
    ir: { entities?: unknown[] };
  };
  const initialRev = Number(irPayload.revision);
  const entitiesCount = Array.isArray(irPayload.ir?.entities) ? irPayload.ir.entities.length : 0;
  expect(initialRev).toBeGreaterThanOrEqual(0);
  expect(entitiesCount).toBeGreaterThan(0);

  // Verify /cad/<id> result page renders cleanly
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(page.locator("body")).not.toContainText("Application error");

  // Open real /cad/<id>/editor and verify SVG canvas renders
  await page.goto(`/cad/${genId}/editor`, { waitUntil: "domcontentloaded" });
  const editorSvg = page.locator("svg").first();
  await expect(editorSvg).toBeVisible({ timeout: 30_000 });

  // Perform real PATCH /api/image-gen/<id>/ir edit and confirm revision increments
  const patchResp = await context.request.patch(`${apiBase}/api/image-gen/${genId}/ir`, {
    data: {
      ops: [
        {
          op: "add",
          entity: {
            type: "segment",
            p1: { x: 5, y: 5 },
            p2: { x: 25, y: 5 },
            line_class: "contour",
            width_class: "main",
          },
        },
      ],
    },
  });
  expect(patchResp.status(), `PATCH /ir failed: ${await patchResp.text()}`).toBe(200);
  const patchPayload = (await patchResp.json()) as { revision: number };
  expect(Number(patchPayload.revision)).toBe(initialRev + 1);

  expect(server5xx, `Unexpected 5xx responses: ${server5xx.join(", ")}`).toEqual([]);

  const report = (params.cad_agent_2d_report || {}) as Record<string, unknown>;
  const evidence = {
    label: "plate_playwright_live",
    sheet: path.basename(sheetPath),
    generation_id: genId,
    celery_task_id: genPayload.celery_task_id ?? null,
    status,
    vectorize_method: params.vectorize_method,
    default_2d_was_flat_svg: true,
    turns: report.turns ?? (Array.isArray(trace) ? trace.length : 0),
    trace_entries: Array.isArray(trace) ? trace.length : 0,
    build_status: report.build_status ?? null,
    ir_revision_initial: initialRev,
    ir_revision_after_patch: Number(patchPayload.revision),
    ir_entities: entitiesCount,
    editor_svg_rendered: true,
    page_errors: pageErrors,
    server_5xx: server5xx,
    elapsed_s: elapsedS,
    ok: true,
  };
  fs.writeFileSync(outJsonPath, JSON.stringify(evidence, null, 2), "utf-8");

  await context.close();
});
