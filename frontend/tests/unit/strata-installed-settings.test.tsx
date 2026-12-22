import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StrataCatalogTab } from "@/components/models/infra/strata/StrataCatalogTab";
import { StrataInstalledTab } from "@/components/models/infra/strata/StrataInstalledTab";
import { StrataSettingsTab } from "@/components/models/infra/strata/StrataSettingsTab";
import * as modelsApi from "@/lib/models/api";
import type { StrataQuant, StrataStatus } from "@/lib/models/types";

function makeQuant(overrides: Partial<StrataQuant>): StrataQuant {
  return {
    id: "qwen4-35b-a3b-IQ4_XS",
    family: "qwen4-35b-a3b",
    engine: "strata",
    model: "Qwen4-35B-A3B-IQ4_XS",
    label: "IQ4_XS",
    download_gb: 20,
    disk_need_gb: 22,
    experts_gb: 12,
    ram_gb: 24,
    installed: true,
    storage_disk: "primary",
    size_on_disk_gb: 20.5,
    supports_vision: true,
    supports_loop: false,
    low_ram_mode: false,
    ram_mode: "own",
    fits_ram: true,
    catalog_key: "strata/qwen4-35b-a3b-IQ4_XS",
    origin: "official",
    upstream_present: true,
    supported: true,
    unsupported_reason: null,
    downloadable: true,
    loadable: true,
    deletable: true,
    download_blocker: null,
    load_blocker: null,
    delete_blocker: null,
    min_version: null,
    installed_settings: {
      context: 32768,
      vision: true,
      loop: false,
    },
    ...overrides,
  };
}

function makeStatus(overrides: Partial<StrataStatus> = {}): StrataStatus {
  const ling = makeQuant({
    id: "ling-3.2-air-SQ-96",
    family: "ling-3.2-air",
    model: "Ling-3.2-Air-SQ-96",
    label: "SQ-96",
    supports_vision: true,
    supports_loop: false,
    context_choices: [32768, 65536],
    installed_settings: { context: 32768, vision: true },
  });
  const qwen4 = makeQuant({
    id: "qwen4-35b-a3b-IQ4_XS",
    family: "qwen4-35b-a3b",
    model: "Qwen4-35B-A3B-IQ4_XS",
    label: "IQ4_XS",
    supports_vision: true,
    supports_loop: true,
    context_choices: [32768, 131072],
    installed_settings: { context: 32768, vision: true, loop: false },
  });
  return {
    owner: "strata",
    active_engine: "strata",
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
    installer: null,
    container: "running",
    docker_error: null,
    phase: "ready",
    health: { model: "ling-3.2-air-SQ-96", images: true, loaded: true },
    engine_telemetry: { experts_gpu: 400, turbo_ssd: true },
    desired: {
      id: "ling-3.2-air-SQ-96",
      family: "ling-3.2-air",
      model: "Ling-3.2-Air-SQ-96",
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
      catalog_key: null,
    },
    down_while_owner: false,
    installed: ["ling-3.2-air-SQ-96", "qwen4-35b-a3b-IQ4_XS"],
    installed_context: 32768,
    quants: [ling, qwen4],
    families: [
      {
        family: "ling-3.2-air",
        title: "Ling-3.2-Air",
        about: "MoE",
        catalog_key: "ling-3.2-air",
      },
      {
        family: "qwen4-35b-a3b",
        title: "Qwen4-35B-A3B",
        about: "MoE",
        catalog_key: "qwen4-35b-a3b",
      },
    ],
    served_catalog_key: null,
    active_variant_id: "ling-3.2-air-SQ-96",
    catalog: {
      schema_version: 1,
      source: "remote",
      source_revision: "1",
      feed_revision: null,
      fetched_at: "2026-12-09T00:00:00Z",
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
      mode: "own",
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
      loop_file_present: true,
      loop_active: false,
    },
    idle_choices: [0, 600],
    parallel_choices: [1, 2],
    conversation_cache_choices: [],
    external_url: null,
    ...overrides,
  };
}

describe("StrataSettingsTab & StrataInstalledTab per-model settings", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("StrataSettingsTab renders only server-wide settings and hint, without Qwen4 or Ling-3.2-Air cards", () => {
    const st = makeStatus();
    render(<StrataSettingsTab st={st} onStatus={vi.fn()} />);

    expect(screen.getByText("Работа модели")).toBeInTheDocument();
    expect(screen.getByText("Оперативная память")).toBeInTheDocument();
    expect(screen.getByText("Кэширование для агентов")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Параметры конкретных моделей (контекст, параллельные агенты, Vision, Loop, MTP-драфтер, Turbo-SSD) теперь настраиваются прямо на карточке нужной модели во вкладке «Установленные».",
      ),
    ).toBeInTheDocument();

    expect(screen.queryByText("Настройки Qwen4-35B-A3B")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Ускорение Ling-3\.2-Air/),
    ).not.toBeInTheDocument();
  });

  it("StrataInstalledTab expands active Ling-3.2-Air settings without Qwen4 controls, and switches to Qwen4 settings without --turbo-ssd", async () => {
    const st = makeStatus();
    const onStatus = vi.fn();
    const setParams = vi.fn();

    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({
        ok: true,
        restarted: false,
        moved: [],
        status: st,
      });
    const runtimeSpy = vi
      .spyOn(modelsApi, "strataRuntime")
      .mockResolvedValue({
        ok: true,
        restarted: false,
        status: st,
      });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 32768, vision: true, loop: false }}
        setParams={setParams}
        onStatus={onStatus}
        onOpenCatalog={vi.fn()}
      />,
    );

    // Active model ling-3.2-air-SQ-96 is auto-expanded
    expect(
      screen.getByText("Настройки модели Ling-3.2-Air · Ling-3.2-Air-SQ-96"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Ускорение Ling-3.2-Air (104B/124B MoE)"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/MTP-драфтер/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Устройство Vision/)).toBeInTheDocument();
    expect(screen.getByText("--turbo-ssd")).toBeInTheDocument();
    expect(screen.getByText(/Телеметрия движка/)).toBeInTheDocument();
    expect(
      screen.queryByLabelText(/Рассуждения \(effort\)/),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/Loop \(2 прохода, \+ум\)/)).not.toBeInTheDocument();

    // Expand qwen4-35b-a3b-IQ4_XS instead
    fireEvent.click(
      screen.getByRole("button", { name: "Настройки qwen4-35b-a3b-IQ4_XS" }),
    );

    expect(
      screen.getByText("Настройки модели Qwen4-35B-A3B · Qwen4-35B-A3B-IQ4_XS"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Ускорение и рассуждения Qwen4-35B-A3B"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Рассуждения \(effort\)/)).toBeInTheDocument();
    expect(screen.getByText(/Loop \(2 прохода, \+ум\)/)).toBeInTheDocument();
    expect(screen.queryByText("--turbo-ssd")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Устройство Vision/)).not.toBeInTheDocument();

    // Toggle Loop and change Qwen4 effort, then save
    fireEvent.click(screen.getByLabelText(/Loop \(2 прохода, \+ум\)/));
    fireEvent.change(screen.getByLabelText(/Рассуждения \(effort\)/), {
      target: { value: "xhigh" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));

    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "qwen4-35b-a3b-IQ4_XS",
      context: 32768,
      vision: true,
      loop: true,
    });
    expect(runtimeSpy).toHaveBeenCalledTimes(1);
    expect(runtimeSpy).toHaveBeenCalledWith({ qwen4_effort: "xhigh" });
    expect(onStatus).toHaveBeenCalledWith(st);
  });

  it("focusModelId expands qwen4-35b-a3b-UD-IQ4_XS and «Обновить файлы» calls strataUpdateModel", async () => {
    const qwenUd = makeQuant({
      id: "qwen4-35b-a3b-UD-IQ4_XS",
      family: "qwen4-35b-a3b",
      model: "Qwen4-35B-A3B-UD-IQ4_XS",
      label: "UD-IQ4_XS",
      supports_vision: true,
      supports_loop: true,
      context_choices: [32768, 131072],
      installed_settings: { context: 32768, vision: true, loop: false },
    });
    const st = makeStatus({
      installed: ["ling-3.2-air-SQ-96", "qwen4-35b-a3b-UD-IQ4_XS"],
      quants: [
        makeQuant({
          id: "ling-3.2-air-SQ-96",
          family: "ling-3.2-air",
          model: "Ling-3.2-Air-SQ-96",
          label: "SQ-96",
          supports_vision: true,
          supports_loop: false,
          context_choices: [32768, 65536],
          installed_settings: { context: 32768, vision: true },
        }),
        qwenUd,
      ],
    });
    const onStatus = vi.fn();
    const updateSpy = vi
      .spyOn(modelsApi, "strataUpdateModel")
      .mockResolvedValue({
        ok: true,
        id: "qwen4-35b-a3b-UD-IQ4_XS",
        status: st,
      });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 32768, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={onStatus}
        onOpenCatalog={vi.fn()}
        focusModelId="qwen4-35b-a3b-UD-IQ4_XS"
      />,
    );

    expect(
      screen.getByText("Ускорение и рассуждения Qwen4-35B-A3B"),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Обновить файлы qwen4-35b-a3b-UD-IQ4_XS" }),
    );

    await waitFor(() => expect(updateSpy).toHaveBeenCalledTimes(1));
    expect(updateSpy).toHaveBeenCalledWith("qwen4-35b-a3b-UD-IQ4_XS");
    expect(onStatus).toHaveBeenCalledWith(st);
  });

  it("StrataCatalogTab download sends quant recommended_settings instead of desired params", async () => {
    const nemoQuant = makeQuant({
      id: "nemochonk-maya-s",
      family: "maya_nemochonk",
      engine: "maya",
      model: "NemoChonk-Nano-95B-Maya-S",
      label: "NemoChonk-Nano-95B · Maya-S",
      installed: false,
      loadable: false,
      deletable: false,
      downloadable: true,
      recommended_settings: {
        context: 32768,
        vision: true,
        loop: false,
        recommended: true,
        sampling: { temperature: 1.0, top_p: 1.0, min_p: 0.005 },
        thinking_enabled: true,
        thinking_level: "high",
      },
    });
    const st = makeStatus({
      desired: {
        ...makeStatus().desired,
        family: "maya_nemochonk",
        context: 131072,
        vision: false,
        loop: true,
      },
      maya_server: {
        installed: true,
        current: {
          version: "1.2.28",
          commit: "abc123",
          image: "ai-workspace/project-maya:current",
          image_id: "sha256:1",
        },
        latest: { version: "1.2.28" },
        update_available: false,
        job: null,
      },
      families: [
        {
          family: "maya_nemochonk",
          title: "NemoChonk-Nano-95B (Project Maya)",
          about: "Официальное семейство Project Maya (nemochonk)",
          catalog_key: "strata_maya_nemochonk",
          engine: "maya",
          supports_vision: true,
        },
      ],
      quants: [nemoQuant],
    });
    const installSpy = vi
      .spyOn(modelsApi, "strataInstall")
      .mockResolvedValue({
        ok: true,
        id: "nemochonk-maya-s",
        recommended_applied: nemoQuant.recommended_settings ?? undefined,
        status: st,
      });

    render(
      <StrataCatalogTab
        st={st}
        params={{ context: 131072, vision: false, loop: true }}
        onStatus={vi.fn()}
      />,
    );

    expect(screen.getByText("рекомендуется")).toBeInTheDocument();
    expect(screen.getByText(/Рек\.: 32K · картинки · T=1 · effort=high/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Скачать nemochonk-maya-s" }));

    await waitFor(() => expect(installSpy).toHaveBeenCalledTimes(1));
    expect(installSpy).toHaveBeenCalledWith({
      id: "nemochonk-maya-s",
      context: 32768,
      vision: true,
      loop: false,
      storage: "primary",
    });
  });

  it("StrataInstalledTab «Сбросить к рекомендуемым» resets context, vision, loop, and effort", async () => {
    const qwenQuant = makeQuant({
      id: "qwen4-35b-a3b-IQ4_XS",
      family: "qwen4-35b-a3b",
      model: "Qwen4-35B-A3B-IQ4_XS",
      label: "IQ4_XS",
      supports_vision: true,
      supports_loop: true,
      context_choices: [32768, 131072],
      installed_settings: { context: 131072, vision: false, loop: true },
      recommended_settings: {
        context: 32768,
        vision: true,
        loop: false,
        sampling: { temperature: 1.0 },
        thinking_level: "high",
        runtime: { qwen4_effort: "high", qwen4_mtp_mode: "auto" },
      },
    });
    const st = makeStatus({
      desired: {
        ...makeStatus().desired,
        id: "qwen4-35b-a3b-IQ4_XS",
        family: "qwen4-35b-a3b",
        context: 131072,
        vision: false,
        loop: true,
      },
      runtime: {
        ...makeStatus().runtime,
        qwen4_effort: "low",
        qwen4_loop: true,
      },
      installed: ["qwen4-35b-a3b-IQ4_XS"],
      quants: [qwenQuant],
    });
    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({ ok: true, restarted: false, moved: [], status: st });
    const runtimeSpy = vi
      .spyOn(modelsApi, "strataRuntime")
      .mockResolvedValue({ ok: true, restarted: false, status: st });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 131072, vision: false, loop: true }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Сбросить к рекомендуемым" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));

    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "qwen4-35b-a3b-IQ4_XS",
      context: 32768,
      vision: true,
      loop: false,
      reset_recommended: true,
    });
    expect(runtimeSpy).toHaveBeenCalledWith({ qwen4_effort: "high" });
  });

  it("StrataInstalledTab renders generation, thinking, GPU vision, VRAM reserve, and KV settings for NemoChonk", async () => {
    const nemoQuant = makeQuant({
      id: "nemochonk-maya-l",
      family: "maya_nemochonk",
      engine: "maya",
      model: "maya-l",
      label: "NemoChonk Nano 95B-A7B · Maya-L",
      supports_vision: true,
      supports_loop: false,
      context_choices: [32768, 65536, 131072, 262144],
      installed_settings: {
        context: 262144,
        vision: true,
        loop: null,
        sampling: { temperature: 1.0, top_p: 1.0, min_p: 0.005 },
        thinking_enabled: true,
        thinking_level: "high",
        thinking_levels: ["low", "medium", "high", "max"],
        thinking_budget: 0,
        vision_device: "gpu",
        vision_device_choices: ["gpu", "cpu"],
        vram_reserve_gb: 2.5,
        supports_vram_reserve: true,
        kv_type: "f16",
        supports_kv_type: true,
        drafting: "off",
        drafting_choices: ["off", "auto", "mtp", "lookup", "mtp+lookup"],
        supports_min_p: true,
      },
      recommended_settings: {
        context: 32768,
        vision: true,
        loop: false,
        sampling: { temperature: 1.0, top_p: 1.0, min_p: 0.005 },
        thinking_enabled: true,
        thinking_level: "high",
        vision_device: "gpu",
        vram_reserve_gb: 2.5,
        kv_type: "f16",
        drafting: "off",
      },
    });
    const st = makeStatus({
      desired: {
        ...makeStatus().desired,
        id: "nemochonk-maya-l",
        family: "maya_nemochonk",
        context: 262144,
        vision: true,
        loop: false,
      },
      families: [
        {
          family: "maya_nemochonk",
          title: "NemoChonk Nano 95B-A7B (Project Maya)",
          about: "Официальное семейство Project Maya (nemochonk)",
          catalog_key: "strata_maya_nemochonk",
          engine: "maya",
          supports_vision: true,
        },
      ],
      installed: ["nemochonk-maya-l"],
      quants: [nemoQuant],
    });
    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({ ok: true, restarted: true, moved: [], status: st });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 262144, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    expect(screen.getByLabelText("Температура")).toHaveValue(1);
    expect(screen.getByLabelText("Top-P")).toHaveValue(1);
    expect(screen.getByLabelText("Min-P")).toHaveValue(0.005);
    expect(screen.getByLabelText("Устройство Vision")).toHaveValue("gpu");
    expect(screen.getByLabelText("Резерв VRAM (ГБ)")).toHaveValue(2.5);
    expect(screen.getByLabelText("KV-кэш")).toHaveValue("f16");

    fireEvent.change(screen.getByLabelText("Температура"), {
      target: { value: "0.7" },
    });
    fireEvent.change(screen.getByLabelText("KV-кэш"), {
      target: { value: "q8" },
    });
    fireEvent.change(screen.getByLabelText("Резерв VRAM (ГБ)"), {
      target: { value: "3" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));

    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "nemochonk-maya-l",
      context: 262144,
      vision: true,
      loop: false,
      temperature: 0.7,
      vram_reserve_gb: 3,
      kv_type: "q8",
    });
  });

  it("StrataInstalledTab renders DMTP-5 and Q4 KV cache options for Strata NemoChonk", async () => {
    const strataNemoQuant = makeQuant({
      id: "nemochonk-Compact",
      family: "nemochonk",
      engine: "strata",
      model: "Compact",
      label: "NemoChonk Nano 95B-A7B · Compact",
      supports_vision: true,
      supports_loop: false,
      context_choices: [8192, 32768, 65536, 131072, 262144],
      installed_settings: {
        context: 65536,
        vision: true,
        loop: null,
        sampling: { temperature: 1.0, top_p: 1.0, min_p: 0.005 },
        thinking_enabled: true,
        thinking_level: "high",
        thinking_levels: ["low", "medium", "high"],
        thinking_budget: 0,
        vision_device: "gpu",
        vision_device_choices: ["gpu", "cpu"],
        vram_reserve_gb: 4.5,
        supports_vram_reserve: true,
        kv_type: "f16",
        kv_type_choices: ["f16", "q8", "q4"],
        supports_kv_type: true,
        drafting: "off",
        drafting_choices: ["off", "mtp"],
        supports_min_p: true,
      },
      recommended_settings: {
        context: 65536,
        vision: true,
        loop: false,
        sampling: { temperature: 1.0, top_p: 1.0, min_p: 0.005 },
        thinking_enabled: true,
        thinking_level: "high",
        vision_device: "gpu",
        vram_reserve_gb: 4.5,
      },
    });
    const st = makeStatus({
      desired: {
        ...makeStatus().desired,
        id: "nemochonk-Compact",
        family: "nemochonk",
        context: 65536,
        vision: true,
        loop: false,
      },
      families: [
        {
          family: "nemochonk",
          title: "NemoChonk Nano 95B-A7B",
          about: "Mistral 5 NemoChonk in Strata",
          catalog_key: "strata_nemochonk",
          engine: "strata",
          supports_vision: true,
        },
      ],
      installed: ["nemochonk-Compact"],
      quants: [strataNemoQuant],
    });
    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({ ok: true, restarted: true, moved: [], status: st });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 65536, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Ускорители (MTP / драфтинг), Vision и память GPU"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "DMTP-5 (драфтер, +1 ГБ)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", {
        name: "Q4 (минимум VRAM для длинного контекста)",
      }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Драфтинг (MTP)"), {
      target: { value: "mtp" },
    });
    fireEvent.change(screen.getByLabelText("KV-кэш"), {
      target: { value: "q8" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));

    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "nemochonk-Compact",
      context: 65536,
      vision: true,
      loop: false,
      kv_type: "q8",
      drafting: "mtp",
    });
  });

  it("StrataInstalledTab supports preset and custom parallel agents count per model", async () => {
    const multiQuant = makeQuant({
      id: "swift-IQ3_XXS",
      family: "swift",
      engine: "strata",
      model: "IQ3_XXS",
      label: "Swift IQ3_XXS",
      supports_vision: true,
      supports_loop: false,
      context_choices: [32768, 65536, 131072],
      installed_settings: {
        context: 65536,
        vision: true,
        loop: null,
        parallel: 2,
        parallel_choices: [1, 2, 4, 8],
        parallel_max: 8,
      },
      recommended_settings: {
        context: 65536,
        vision: true,
        loop: false,
        parallel: 2,
      },
    });
    const soloQuant = makeQuant({
      id: "nemochonk-Compact",
      family: "nemochonk",
      engine: "strata",
      model: "Compact",
      label: "NemoChonk Compact",
      supports_vision: true,
      supports_loop: false,
      context_choices: [32768, 65536],
      installed_settings: {
        context: 65536,
        vision: true,
        loop: null,
        parallel: 1,
        parallel_choices: [1],
        parallel_max: 1,
      },
    });
    const st = makeStatus({
      desired: {
        ...makeStatus().desired,
        id: "swift-IQ3_XXS",
        family: "swift",
        context: 65536,
        vision: true,
        loop: false,
      },
      families: [
        {
          family: "swift",
          title: "Swift",
          about: "Swift family",
          catalog_key: "strata_swift",
          engine: "strata",
          supports_vision: true,
        },
        {
          family: "nemochonk",
          title: "NemoChonk",
          about: "NemoChonk family",
          catalog_key: "strata_nemochonk",
          engine: "strata",
          supports_vision: true,
        },
      ],
      installed: ["swift-IQ3_XXS", "nemochonk-Compact"],
      quants: [multiQuant, soloQuant],
    });
    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({ ok: true, restarted: true, moved: [], status: st });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 65536, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    // Multi-slot model exposes preset select and arbitrary integer input.
    const numInput = screen.getByLabelText("Параллельные агенты");
    const presetSelect = screen.getByLabelText("Параллельные агенты (пресет)");
    expect(numInput).toHaveValue(2);
    expect(presetSelect).toHaveValue("2");

    fireEvent.change(numInput, { target: { value: "3" } });
    expect(presetSelect).toHaveValue("custom");
    expect(screen.getByRole("option", { name: "Своё (3)" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));
    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "swift-IQ3_XXS",
      context: 65536,
      vision: true,
      loop: false,
      parallel: 3,
    });

    // Single-slot model shows read-only engine limitation badge without input.
    fireEvent.click(screen.getByRole("button", { name: "Настройки nemochonk-Compact" }));
    expect(
      screen.getByText("Параллельные агенты: 1 (ограничение движка)"),
    ).toBeInTheDocument();
  });

  it("StrataInstalledTab renders file update badge and bulk update controls", async () => {
    const outdatedQuant = makeQuant({
      id: "swift-IQ3_XXS",
      family: "swift",
      engine: "strata",
      model: "IQ3_XXS",
      label: "Swift IQ3_XXS",
      supports_vision: true,
      file_update_available: true,
      file_update_reason: "Обновился движок",
    });
    const st = makeStatus({
      desired: { ...makeStatus().desired, id: "swift-IQ3_XXS", family: "swift" },
      families: [
        {
          family: "swift",
          title: "Swift",
          about: "Swift family",
          catalog_key: "strata_swift",
          engine: "strata",
          supports_vision: true,
        },
      ],
      installed: ["swift-IQ3_XXS"],
      quants: [outdatedQuant],
    });
    const bulkSpy = vi
      .spyOn(modelsApi, "strataUpdateAllModels")
      .mockResolvedValue({
        ok: true,
        bulk_update: {
          running: true,
          current: "swift-IQ3_XXS",
          total: 1,
          completed: [],
          failed: [],
          remaining: [],
        },
        status: st,
      });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 65536, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    expect(screen.getByText("Обновление файлов")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Обновить устаревшие (1)" }));
    await waitFor(() => expect(bulkSpy).toHaveBeenCalledWith(true));
  });

  it("StrataSettingsTab renders and saves update automation toggles", async () => {
    const st = makeStatus();
    const rtSpy = vi
      .spyOn(modelsApi, "strataRuntime")
      .mockResolvedValue({ ok: true, restarted: false, status: st });

    render(<StrataSettingsTab st={st} onStatus={vi.fn()} />);

    expect(screen.getByText("Автоматизация обновлений")).toBeInTheDocument();
    fireEvent.click(
      screen.getByLabelText(/Автообновление движков ночью в простое/),
    );
    fireEvent.click(screen.getByRole("button", { name: "Применить настройки" }));
    await waitFor(() => expect(rtSpy).toHaveBeenCalledTimes(1));
    expect(rtSpy).toHaveBeenCalledWith(
      expect.objectContaining({ auto_update_engines: true }),
    );
  });

  it("StrataInstalledTab renders and saves Seppia SealKV, drafter, vision mode, and parallel up to 64", async () => {
    const seppiaQuant = makeQuant({
      id: "seppia-qwen4-35b-a3b-UD-Q4_K_XL",
      family: "seppia_qwen4",
      engine: "seppia",
      model: "UD-Q4_K_XL",
      label: "Qwen4-35B-A3B · UD-Q4_K_XL",
      supports_vision: true,
      supports_loop: false,
      ram_mode: "seppia",
      context_choices: [32768, 131072, 262144, 1048576],
      installed_settings: {
        context: 131072,
        vision: true,
        loop: null,
        sampling: { temperature: 1.0, top_p: 0.95 },
        thinking_enabled: true,
        thinking_level: "high",
        thinking_levels: ["low", "medium", "high"],
        thinking_budget: 0,
        vision_device: "auto",
        vision_device_choices: ["auto", "dynamic", "resident"],
        vram_reserve_gb: 2,
        supports_vram_reserve: true,
        kv_type: "int8",
        kv_type_choices: [
          "int8",
          "fp8",
          "seal4",
          "seal42",
          "seal3",
          "seal2",
          "k8v4",
          "tq4",
          "tq3",
          "bf16",
        ],
        supports_kv_type: true,
        drafting: "mtp",
        drafting_choices: ["auto", "mtp", "hybrid", "dflash2", "dspark", "suffix", "none"],
        parallel: 4,
        parallel_choices: [1, 2, 4, 8, 16, 32, 64],
        parallel_max: 64,
      },
      recommended_settings: {
        context: 131072,
        vision: true,
        loop: false,
        vision_device: "auto",
        vram_reserve_gb: 2,
        kv_type: "int8",
        drafting: "auto",
        parallel: 4,
      },
    });
    const st = makeStatus({
      active_engine: "seppia",
      desired: {
        ...makeStatus().desired,
        id: "seppia-qwen4-35b-a3b-UD-Q4_K_XL",
        family: "seppia_qwen4",
        engine: "seppia",
        context: 131072,
        vision: true,
        loop: false,
      },
      families: [
        {
          family: "seppia_qwen4",
          title: "Qwen4-35B-A3B (Seppia)",
          about: "Bare-metal C++20/CUDA",
          catalog_key: "strata_seppia_qwen4_35b_a3b",
          engine: "seppia",
          supports_vision: true,
        },
      ],
      installed: ["seppia-qwen4-35b-a3b-UD-Q4_K_XL"],
      quants: [seppiaQuant],
    });
    const configSpy = vi
      .spyOn(modelsApi, "strataConfig")
      .mockResolvedValue({ ok: true, restarted: true, moved: [], status: st });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 131072, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
      />,
    );

    expect(screen.getAllByText("Seppia").length).toBeGreaterThan(0);
    expect(screen.getByText(/KV: INT8/)).toBeInTheDocument();
    expect(screen.getByText(/драфтер: mtp/)).toBeInTheDocument();
    expect(screen.getByText(/C\+\+20\/CUDA LRU VRAM → pinned RAM → NVMe/)).toBeInTheDocument();

    expect(screen.getByLabelText("KV-кэш")).toHaveValue("int8");
    expect(
      screen.getByRole("option", { name: "SealKV 2-bit (макс. контекст до 1M)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Hybrid (DFlash2 + MTP)" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Режим Vision")).toHaveValue("auto");
    expect(
      screen.getByRole("option", { name: "dynamic (подгрузка в VRAM по запросу)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "resident (всегда в VRAM)" }),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("KV-кэш"), {
      target: { value: "seal2" },
    });
    fireEvent.change(screen.getByLabelText("Драфтинг (MTP)"), {
      target: { value: "hybrid" },
    });
    fireEvent.change(screen.getByLabelText("Режим Vision"), {
      target: { value: "dynamic" },
    });
    fireEvent.change(screen.getByLabelText("Параллельные агенты"), {
      target: { value: "64" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить настройки" }));

    await waitFor(() => expect(configSpy).toHaveBeenCalledTimes(1));
    expect(configSpy).toHaveBeenCalledWith({
      model: "seppia-qwen4-35b-a3b-UD-Q4_K_XL",
      context: 131072,
      vision: true,
      loop: false,
      vision_device: "dynamic",
      kv_type: "seal2",
      drafting: "hybrid",
      parallel: 64,
    });
  });

  it("shows direct GPU activation button on selected model when GPU is owned by Ollama", () => {
    const onSwitchToStrata = vi.fn();
    const st = makeStatus({
      owner: "ollama",
      active_engine: "seppia",
      container: "exited",
      phase: "stopped",
      down_while_owner: false,
      active_variant_id: null,
      desired: {
        ...makeStatus().desired,
        id: "seppia-qwen4-35b-a3b-UD-Q4_K_XL",
        family: "seppia_qwen4",
        model: "UD-Q4_K_XL",
        engine: "seppia",
      },
      families: [
        {
          family: "seppia_qwen4",
          title: "Qwen4-35B-A3B (Seppia)",
          about: "Bare-metal C++20/CUDA",
          catalog_key: "strata_seppia_qwen4_35b_a3b",
          engine: "seppia",
          supports_vision: true,
        },
      ],
      installed: ["seppia-qwen4-35b-a3b-UD-Q4_K_XL"],
      quants: [
        makeQuant({
          id: "seppia-qwen4-35b-a3b-UD-Q4_K_XL",
          family: "seppia_qwen4",
          engine: "seppia",
          model: "UD-Q4_K_XL",
          installed: true,
          loadable: true,
        }),
      ],
    });

    render(
      <StrataInstalledTab
        st={st}
        params={{ context: 131072, vision: true, loop: false }}
        setParams={vi.fn()}
        onStatus={vi.fn()}
        onOpenCatalog={vi.fn()}
        onSwitchToStrata={onSwitchToStrata}
      />,
    );

    const btn = screen.getByRole("button", {
      name: "Включить Seppia для seppia-qwen4-35b-a3b-UD-Q4_K_XL",
    });
    expect(btn).toBeInTheDocument();
    fireEvent.click(btn);
    expect(onSwitchToStrata).toHaveBeenCalledTimes(1);
  });
});
