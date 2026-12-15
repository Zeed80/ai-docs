import { expect, test, type BrowserContext, type Page, type Route } from "@playwright/test";

const generationId = "99999999-9999-4999-8999-999999999999";

const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z2S8AAAAASUVORK5CYII=",
  "base64",
);

const TINY_ASCII_STL = [
  "solid housing",
  "  facet normal 0 0 1",
  "    outer loop",
  "      vertex 0 0 0",
  "      vertex 10 0 0",
  "      vertex 0 10 0",
  "    endloop",
  "  endfacet",
  "endsolid housing",
].join("\n");

const cadNativeGeneration = {
  id: generationId,
  operation: "vectorize",
  status: "done",
  progress: null,
  prompt: "housing.png",
  negative_prompt: null,
  params: {
    vectorize_method: "cad_native",
    source_filename: "housing.png",
    views_reading: {
      method: "cad_native",
      ok: true,
      profile: {
        kind: "cad_native",
        part_name: "Корпус",
        bounds_mm: [125, 50, 70],
      },
      features: [{ kind: "brep", label: "Корпус" }],
      coverage: {
        explained: ["125", "50", "70"],
        missing: ["R5"],
        share: 0.75,
      },
      cad_api_code: [
        "import Part",
        "box = Part.makeBox(125, 50, 70)",
        "result_shape = box",
      ].join("\n"),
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
  source_image_paths: ["image-gen/e2e/housing.png"],
  mask_path: null,
  has_result: true,
  error: null,
  parent_id: null,
  accepted: false,
  workflow_id: null,
  created_at: "2026-12-15T12:00:00Z",
  source_document_id: null,
  case_id: null,
};

const brepEditorGraph = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  generation_id: generationId,
  engineering_project_id: null,
  engineering_revision_id: null,
  graph_id: `image-generation:${generationId}`,
  revision: 0,
  parent_revision: null,
  canonical_sha256: "b".repeat(64),
  profile: "mechanical",
  source_generation_status: "done",
  workflow_status: "ready",
  comprehension_status: "complete",
  build_status: "built",
  release_status: "draft",
  graph: {
    nodes: [
      { id: "product:housing", type: "Product", name: "Корпус" },
      { id: "operation:0", type: "BuildOperation", name: "FreeCAD B-Rep base" },
      { id: "artifact:brep", type: "Artifact", name: "B-Rep solid" },
    ],
    edges: [
      { id: "produces:0", type: "produces", source_id: "operation:0", target_id: "artifact:brep" },
    ],
    assertions: [
      {
        id: "assertion:operation:0:kind",
        subject_id: "operation:0",
        predicate: "operation.kind",
        value: { kind: "exact", value: "brep" },
        origin: "derived",
        assurance: "corroborated",
        confidence: 0.95,
        impacts: ["base_topology"],
        evidence_ids: [],
        state: "active",
      },
      {
        id: "assertion:operation:0:sequence",
        subject_id: "operation:0",
        predicate: "operation.sequence",
        value: { kind: "exact", value: 0 },
        origin: "derived",
        assurance: "constraint_validated",
        confidence: 1,
        impacts: ["base_topology"],
        evidence_ids: [],
        state: "active",
      },
      {
        id: "assertion:operation:0:brep_ref",
        subject_id: "operation:0",
        predicate: "operation.param.brep_ref",
        value: {
          kind: "exact",
          value: {
            path: `cad-native/${generationId}/base.brep`,
            sha256: "a".repeat(64),
          },
        },
        origin: "derived",
        assurance: "corroborated",
        confidence: 0.95,
        impacts: ["base_topology"],
        evidence_ids: [],
        state: "active",
      },
    ],
    evidence: [],
    hypothesis_options: [],
    hypothesis_sets: [],
    build_targets: [
      {
        id: "preview",
        kind: "preview_brep",
        root_node_ids: ["product:housing"],
        requirement_ids: [],
        critical_impacts: ["base_topology"],
        mass_tolerance_percent: 0,
      },
    ],
    verification: { critical_unresolved_assertion_ids: [], issue_codes: [] },
  },
};

async function setAuthCookie(context: BrowserContext) {
  await context.addCookies([
    { name: "access_token", value: "e2e-token", domain: "127.0.0.1", path: "/" },
  ]);
}

async function mockApi(
  page: Page,
  options: {
    withModelGraph?: boolean;
    onGenerate?: (payload: Record<string, unknown>) => void;
  } = {},
) {
  const { withModelGraph = false, onGenerate } = options;

  const generationPayload = withModelGraph
    ? {
        ...cadNativeGeneration,
        params: {
          ...cadNativeGeneration.params,
          engineering_model_graph: { revision_id: brepEditorGraph.id },
        },
      }
    : cadNativeGeneration;

  await page.route("**/api/**", async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());

    if (url.pathname === "/api/auth/me") {
      return route.fulfill({
        json: {
          sub: "e2e",
          email: "e2e@example.local",
          name: "E2E",
          roles: ["admin"],
          groups: [],
        },
      });
    }
    if (url.pathname === "/api/ai/config" || url.pathname === "/api/image-gen/upscale-settings") {
      return route.fulfill({
        json: {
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
        },
      });
    }
    if (
      url.pathname === "/api/image-gen" ||
      url.pathname === "/api/image-gen/generations"
    ) {
      return route.fulfill({ json: [] });
    }
    if (
      url.pathname === "/api/image-gen/vectorizer-development-status" ||
      url.pathname === "/api/image-gen/vectorizer-status"
    ) {
      return route.fulfill({ json: {} });
    }
    if (url.pathname === "/api/image-gen/upload-source" && request.method() === "POST") {
      return route.fulfill({ json: { path: "image-gen/e2e/housing.png" } });
    }
    if (url.pathname === "/api/image-gen/generate" && request.method() === "POST") {
      const body = request.postDataJSON() as Record<string, unknown>;
      onGenerate?.(body);
      return route.fulfill({ json: generationPayload });
    }
    if (url.pathname === `/api/image-gen/${generationId}`) {
      return route.fulfill({ json: generationPayload });
    }
    if (url.pathname === `/api/image-gen/${generationId}/cad-ir`) {
      return route.fulfill({ json: {} });
    }
    if (url.pathname === `/api/image-gen/${generationId}/model-graph`) {
      if (!withModelGraph) {
        return route.fulfill({ status: 404, json: { detail: "Not found" } });
      }
      return route.fulfill({ json: brepEditorGraph });
    }
    if (url.pathname.endsWith("/model-graph/design-history")) {
      return route.fulfill({
        json: {
          graph_id: brepEditorGraph.graph_id,
          graph_role: "design",
          current_revision: 0,
          revisions: [
            {
              revision: 0,
              parent_revision: null,
              canonical_sha256: brepEditorGraph.canonical_sha256,
              created_at: "2026-12-15T12:00:00Z",
              actor_id: "e2e",
              reason: "Initial cad_native B-Rep",
            },
          ],
        },
      });
    }
    if (url.pathname.endsWith("/certification")) {
      return route.fulfill({
        json: {
          status: "draft",
          revision: 0,
          drafter_approved_at: null,
          normcontroller_approved_at: null,
        },
      });
    }
    if (url.pathname.endsWith("/model-graph/patches")) {
      return route.fulfill({ json: [] });
    }
    if (url.pathname.endsWith("/model-graph/trace-proposals")) {
      return route.fulfill({ json: [] });
    }
    if (url.pathname === `/api/image-gen/${generationId}/solid-preview`) {
      const kind = url.searchParams.get("kind") ?? "stl";
      if (kind === "stl") {
        return route.fulfill({
          contentType: "model/stl",
          body: TINY_ASCII_STL,
        });
      }
      if (kind === "overlay") {
        return route.fulfill({
          contentType: "image/png",
          body: TINY_PNG,
        });
      }
      return route.fulfill({ json: {} });
    }
    if (url.pathname === `/api/image-gen/${generationId}/source`) {
      return route.fulfill({
        contentType: "image/png",
        body: TINY_PNG,
      });
    }
    if (url.pathname === "/api/chat/sessions" && request.method() === "GET") {
      return route.fulfill({ json: [] });
    }
    if (url.pathname === "/api/dashboard/feed") {
      return route.fulfill({ json: { total: 0, items: [] } });
    }
    if (
      url.pathname === "/api/quarantine/count" ||
      url.pathname === "/api/notifications/unread-count"
    ) {
      return route.fulfill({ json: { count: 0 } });
    }
    if (url.pathname === "/api/ai/agent-config") {
      return route.fulfill({ json: {} });
    }
    return route.fulfill({ json: {} });
  });
}

test("selects cad_native engine on /cad and renders ViewsReadingPanel report on /cad/[id]", async ({
  page,
  context,
}) => {
  let capturedGenerateBody: Record<string, unknown> | null = null;
  await setAuthCookie(context);
  await mockApi(page, {
    withModelGraph: false,
    onGenerate: (payload) => {
      capturedGenerateBody = payload;
    },
  });

  await page.goto("/cad");

  const engineSelect = page.getByRole("combobox", { name: "Метод оцифровки" });
  await expect(engineSelect).toBeVisible();
  await expect(engineSelect.locator('option[value="cad_native"]')).toHaveCount(1);
  await engineSelect.selectOption("cad_native");
  await expect(engineSelect).toHaveValue("cad_native");

  const scanInput = page.locator('input[type="file"][multiple]');
  await scanInput.setInputFiles({
    name: "housing.png",
    mimeType: "image/png",
    buffer: TINY_PNG,
  });

  await page.waitForURL(`**/cad/${generationId}`);
  expect(capturedGenerateBody).not.toBeNull();
  expect(capturedGenerateBody!.operation).toBe("vectorize");
  expect((capturedGenerateBody!.params as Record<string, unknown>).vectorize_method).toBe(
    "cad_native",
  );

  await expect(
    page.getByRole("heading", { name: "Построение 3D через CAD API (FreeCAD)" }),
  ).toBeVisible();
  await expect(page.getByText(/Корпус \(125 × 50 × 70 мм\)/)).toBeVisible();
  await expect(page.getByText("Надписи листа на теле: 3 из 4")).toBeVisible();
  await expect(page.getByText(/Нет на теле.*R5/)).toBeVisible();

  await page.getByText("Скрипт построения FreeCAD API (CadBuilder)").click();
  await expect(page.getByText(/Part\.makeBox\(125, 50, 70\)/)).toBeVisible();
});

test("opens /cad/[id]/editor and displays brep base operation in FeatureTreePanel", async ({
  page,
  context,
}) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));

  await setAuthCookie(context);
  await mockApi(page, { withModelGraph: true });

  await page.goto(`/cad/${generationId}/editor`);

  await expect(page.getByRole("button", { name: "Все 1" })).toBeVisible();
  const brepOperation = page.getByRole("button", { name: /Тело FreeCAD \(B-Rep\)/ });
  await expect(brepOperation).toBeVisible();
  await expect(brepOperation).toContainText("◆");
  await expect(page.getByText("Выбрано: Тело FreeCAD (B-Rep)")).toBeVisible();
  expect(pageErrors).toEqual([]);
});
