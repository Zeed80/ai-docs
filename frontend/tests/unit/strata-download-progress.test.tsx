import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StrataPanel } from "@/components/models/infra/StrataPanel";
import { StrataCatalogTab } from "@/components/models/infra/strata/StrataCatalogTab";
import { StrataInstalledTab } from "@/components/models/infra/strata/StrataInstalledTab";
import { ToastProvider } from "@/components/ui/primitives/Toast";
import * as modelsApi from "@/lib/models/api";
import type { StrataQuant, StrataStatus } from "@/lib/models/types";

function makeNemoQuant(overrides: Partial<StrataQuant> = {}): StrataQuant {
  return {
    id: "nemochonk-maya-m",
    family: "maya_nemochonk",
    engine: "maya",
    model: "maya-m",
    label: "NemoChonk Nano 95B-A7B · Maya-M",
    download_gb: 44.4,
    disk_need_gb: 45.9,
    experts_gb: 30,
    ram_gb: 48,
    installed: false,
    storage_disk: null,
    size_on_disk_gb: null,
    supports_vision: true,
    supports_loop: false,
    low_ram_mode: false,
    ram_mode: "maya",
    fits_ram: true,
    catalog_key: "strata_maya_nemochonk",
    origin: "official",
    upstream_present: true,
    supported: true,
    unsupported_reason: null,
    downloadable: true,
    loadable: false,
    deletable: false,
    download_blocker: null,
    load_blocker: null,
    delete_blocker: null,
    min_version: null,
    installed_settings: null,
    ...overrides,
  };
}

function makeDownloadingStatus(overrides: Partial<StrataStatus> = {}): StrataStatus {
  const nemo = makeNemoQuant();
  return {
    owner: "ollama",
    active_engine: "maya",
    server: {
      current: {
        version: "0.2.0",
        commit: "abc",
        image: "strata:0.2.0",
        image_id: "sha256:1",
      },
      latest: {},
      update_available: false,
      job: null,
    },
    maya_server: {
      installed: true,
      current: {
        version: "0.3.0",
        commit: "def",
        image: "maya:0.3.0",
        image_id: "sha256:2",
      },
      latest: {},
      update_available: false,
      job: null,
    },
    installer: {
      variant: "nemochonk-maya-m",
      engine: "maya",
      stage: "downloading",
      size_on_disk_gb: 37.0,
      disk_need_gb: 45.9,
      progress_pct: 80.6,
      speed_mb_s: 15.8,
      eta_s: 563,
      log_tail: ["NemoChonk-...gguf: 37.00 / 44.44 GB (80%)"],
    },
    container: "exited",
    docker_error: null,
    phase: "stopped",
    health: null,
    engine_telemetry: null,
    desired: {
      id: "nemochonk-maya-m",
      family: "maya_nemochonk",
      model: "maya-m",
      context: 32768,
      vision: true,
      loop: false,
      reinstall_pending: false,
      install_only: false,
      low_ram: "off",
      known: true,
      valid: true,
      origin: "official",
      setup_id: null,
      catalog_key: "strata_maya_nemochonk",
    },
    down_while_owner: false,
    installed: [],
    installed_context: null,
    quants: [nemo],
    families: [
      {
        family: "maya_nemochonk",
        title: "NemoChonk Nano 95B-A7B (Project Maya)",
        about: "MoE",
        catalog_key: "strata_maya_nemochonk",
        engine: "maya",
        supports_vision: true,
      },
    ],
    served_catalog_key: null,
    active_variant_id: null,
    catalog: {
      schema_version: 1,
      source: "remote",
      source_revision: "1",
      feed_revision: null,
      fetched_at: "2026-12-19T00:00:00Z",
      last_attempt_at: null,
      last_error: null,
      warnings: [],
      refreshing: false,
      stale: false,
    },
    ram_plan: {
      reserve_gb: 8,
      limit_gb: null,
      low_ram: "off",
      resident_budget_gib: null,
      mode: "maya",
      fits: true,
    },
    reserve_choices: [0, 8, 16],
    contexts: [32768, 65536],
    disk_free_gb: 200,
    storage_disks: [],
    ram_total_gb: 64,
    log_tail: [],
    switch_revision: null,
    runtime: {
      idle_unload_s: 600,
      free_comfyui: true,
      min_free_vram_mib: 0,
      parallel: 1,
      conversation_cache_mib: 0,
      ram_reserve_gb: 8,
      prompt_cache_spread: true,
      agent_cache_optimize: true,
      qwen4_effort: "high",
      qwen4_mtp_mode: "auto",
      qwen4_loop: false,
      ling32_mtp_mode: "auto",
      ling32_turbo_ssd: true,
      ling32_vision_device: "auto",
      ling32_thinking: "on",
      loop_file_present: false,
      loop_active: false,
    },
    idle_choices: [0, 600],
    parallel_choices: [1, 2],
    conversation_cache_choices: [],
    external_url: null,
    ...overrides,
  };
}

describe("Project Maya download progress parity in StrataPanel & StrataCatalogTab", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("StrataPanel renders Maya badge, metrics, ETA, progress bar, and clean log tail during Maya download", async () => {
    const st = makeDownloadingStatus();
    vi.spyOn(modelsApi, "strataStatus").mockResolvedValue(st);

    render(
      <ToastProvider>
        <StrataPanel />
      </ToastProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText("Скачивается nemochonk-maya-m")).toBeInTheDocument(),
    );

    expect(screen.getAllByText("Maya").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("37 / ~46 ГБ (80.6%)")).toBeInTheDocument();
    expect(screen.getByText("~15.8 МБ/с")).toBeInTheDocument();
    expect(screen.getByText("· осталось ~9 мин")).toBeInTheDocument();
    expect(
      screen.getByText("NemoChonk-...gguf: 37.00 / 44.44 GB (80%)"),
    ).toBeInTheDocument();

    const bars = screen.getAllByRole("progressbar");
    expect(bars.length).toBeGreaterThanOrEqual(1);
    expect(bars[0]).toHaveAttribute("aria-valuenow", "80.6");
  });

  it("StrataPanel renders indeterminate progress bar when progress_pct is null", async () => {
    const st = makeDownloadingStatus({
      installer: {
        variant: "nemochonk-maya-m",
        engine: "maya",
        stage: "downloading",
        size_on_disk_gb: null,
        disk_need_gb: 45.9,
        progress_pct: null,
        speed_mb_s: null,
        eta_s: null,
        log_tail: [],
      },
    });
    vi.spyOn(modelsApi, "strataStatus").mockResolvedValue(st);

    render(
      <ToastProvider>
        <StrataPanel />
      </ToastProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText("Скачивается nemochonk-maya-m")).toBeInTheDocument(),
    );

    expect(screen.getAllByText(/подготовка…/).length).toBeGreaterThanOrEqual(1);
    const bars = screen.getAllByRole("progressbar");
    expect(bars[0]).not.toHaveAttribute("aria-valuenow");
  });

  it("StrataCatalogTab renders compact progress text and progress bar on downloading variant card", () => {
    const st = makeDownloadingStatus();

    render(
      <ToastProvider>
        <StrataCatalogTab st={st} onStatus={vi.fn()} />
      </ToastProvider>,
    );

    expect(
      screen.getByText(/скачивается: 37 из ~46 ГБ \(80\.6%\)/),
    ).toBeInTheDocument();
    const bar = screen.getByRole("progressbar");
    expect(bar).toHaveAttribute("aria-valuenow", "80.6");
  });

  it("renders verifying substage banner and catalog text without speed/ETA", async () => {
    const st = makeDownloadingStatus({
      installer: {
        variant: "nemochonk-maya-m",
        engine: "maya",
        stage: "downloading",
        substage: "verifying",
        size_on_disk_gb: 44.4,
        disk_need_gb: 45.9,
        progress_pct: 96.7,
        speed_mb_s: null,
        eta_s: null,
        log_tail: ["Checking sha256 checksum..."],
      },
    });
    vi.spyOn(modelsApi, "strataStatus").mockResolvedValue(st);

    render(
      <ToastProvider>
        <StrataPanel />
      </ToastProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText(/Проверка SHA-256…/)).toBeInTheDocument(),
    );
    expect(screen.queryByText(/МБ\/с/)).not.toBeInTheDocument();

    expect(screen.getAllByText(/проверка SHA-256…/).length).toBeGreaterThanOrEqual(
      1,
    );
  });

  it("renders loading banner with loading_info.stage_label when phase is loading", async () => {
    const st = makeDownloadingStatus({
      installer: null,
      phase: "loading",
      loading_info: {
        stage_label: "Подготовка KV-кэша и буферов…",
        progress_pct: 64.5,
        engine: "maya",
      },
    });
    vi.spyOn(modelsApi, "strataStatus").mockResolvedValue(st);

    render(
      <ToastProvider>
        <StrataPanel />
      </ToastProvider>,
    );

    await waitFor(() =>
      expect(
        screen.getByText("Подготовка KV-кэша и буферов…"),
      ).toBeInTheDocument(),
    );
    expect(screen.getByText("Загружается nemochonk-maya-m")).toBeInTheDocument();
    expect(screen.getByText("(64.5%)")).toBeInTheDocument();
    const bars = screen.getAllByRole("progressbar");
    expect(bars[0]).toHaveAttribute("aria-valuenow", "64.5");
  });

  it("shows Активировать banner on download completion and calls strataLoad", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const downloadingSt = makeDownloadingStatus();
    const installedNemo = makeNemoQuant({
      installed: true,
      size_on_disk_gb: 44.4,
      loadable: true,
      deletable: true,
    });
    const completedSt = makeDownloadingStatus({
      installer: null,
      installed: ["nemochonk-maya-m"],
      quants: [installedNemo],
    });
    const loadedSt = makeDownloadingStatus({
      owner: "strata",
      phase: "loading",
      installer: null,
      installed: ["nemochonk-maya-m"],
      quants: [installedNemo],
    });

    const statusSpy = vi
      .spyOn(modelsApi, "strataStatus")
      .mockResolvedValueOnce(downloadingSt)
      .mockResolvedValue(completedSt);
    const loadSpy = vi.spyOn(modelsApi, "strataLoad").mockResolvedValue({
      ok: true,
      moved: [],
      restarted: true,
      setup_pass: false,
      status: loadedSt,
    });

    render(
      <ToastProvider>
        <StrataPanel />
      </ToastProvider>,
    );

    await waitFor(() =>
      expect(screen.getByText("Скачивается nemochonk-maya-m")).toBeInTheDocument(),
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });

    await waitFor(() => expect(statusSpy).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(
        screen.getByText("Модель nemochonk-maya-m скачана и готова к запуску."),
      ).toBeInTheDocument(),
    );

    const activateBtn = screen.getByRole("button", { name: "Активировать" });
    fireEvent.click(activateBtn);

    await waitFor(() =>
      expect(loadSpy).toHaveBeenCalledWith("nemochonk-maya-m"),
    );
  });

  it("StrataInstalledTab renders human-readable Maya telemetry labels", () => {
    const installedNemo = makeNemoQuant({
      installed: true,
      size_on_disk_gb: 44.4,
      loadable: true,
      deletable: true,
    });
    const st = makeDownloadingStatus({
      owner: "strata",
      phase: "ready",
      installer: null,
      installed: ["nemochonk-maya-m"],
      quants: [installedNemo],
      engine_telemetry: {
        service: "maya",
        gpu_experts: 48,
        ram_experts: 80,
        kv: "q8",
        uptime_s: 125,
      },
    });

    render(
      <ToastProvider>
        <StrataInstalledTab
          st={st}
          onStatus={vi.fn()}
          onOpenCatalog={vi.fn()}
        />
      </ToastProvider>,
    );

    expect(screen.getByText("Телеметрия движка")).toBeInTheDocument();
    expect(screen.getByText("Эксперты в VRAM:")).toBeInTheDocument();
    expect(screen.getByText("48")).toBeInTheDocument();
    expect(screen.getByText("Эксперты в ОЗУ:")).toBeInTheDocument();
    expect(screen.getByText("80")).toBeInTheDocument();
    expect(screen.getByText("KV-кэш:")).toBeInTheDocument();
    expect(screen.getByText("q8")).toBeInTheDocument();
    expect(screen.getByText("2 мин 5 с")).toBeInTheDocument();
  });

  it("StrataCatalogTab shows up-to-date toast with engine update hint when refresh adds 0 models", async () => {
    const refreshSpy = vi
      .spyOn(modelsApi, "strataRefreshCatalog")
      .mockResolvedValue({
        changed: false,
        added: 0,
        updated: 0,
        retired: 0,
        total_families: 1,
        total_variants: 1,
        status: makeDownloadingStatus().catalog,
      });
    const st = makeDownloadingStatus({
      installer: null,
      server: {
        current: {
          version: "0.2.35",
          commit: "abc",
          image: "strata:0.2.35",
          image_id: "sha256:1",
        },
        latest: { version: "0.2.36" },
        update_available: true,
        job: null,
      },
    });
    vi.spyOn(modelsApi, "strataStatus").mockResolvedValue(st);

    render(
      <ToastProvider>
        <StrataCatalogTab st={st} onStatus={vi.fn()} />
      </ToastProvider>,
    );

    expect(screen.getByText(/Доступна новая версия движка/)).toHaveTextContent(
      "Strata 0.2.36",
    );

    fireEvent.click(screen.getByRole("button", { name: "Обновить модели" }));

    await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByText("Каталог моделей актуален")).toBeInTheDocument(),
    );
    expect(
      screen.getByText(/Доступно обновление Strata 0\.2\.36 на вкладке «Движки»/),
    ).toBeInTheDocument();
  });
});
