"use client";

import { useEffect, useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { select } from "@/components/ui/primitives/tokens";
import { strataAccess, strataRuntime } from "@/lib/models/api";
import type { StrataAccess, StrataStatus } from "@/lib/models/types";
import {
  btnPrimary,
  btnSecondary,
  errText,
  idleLabel,
  RAM_MODE,
} from "./shared";

export function StrataSettingsTab({
  st,
  onStatus,
}: {
  st: StrataStatus;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [idle, setIdle] = useState(st.runtime.idle_unload_s);
  const [freeComfy, setFreeComfy] = useState(st.runtime.free_comfyui);
  const [parallel, setParallel] = useState(st.runtime.parallel);
  const [cacheMib, setCacheMib] = useState(st.runtime.conversation_cache_mib);
  const [reserve, setReserve] = useState(st.runtime.ram_reserve_gb ?? 0);
  const [promptCacheSpread, setPromptCacheSpread] = useState(
    st.runtime.prompt_cache_spread ?? true,
  );
  const [agentCacheOpt, setAgentCacheOpt] = useState(
    st.runtime.agent_cache_optimize ?? true,
  );
  const [qwen4Effort, setQwen4Effort] = useState<
    "off" | "low" | "high" | "xhigh"
  >(st.runtime.qwen4_effort ?? "high");
  const [qwen4MtpMode, setQwen4MtpMode] = useState<"auto" | "on" | "off">(
    st.runtime.qwen4_mtp_mode ?? "auto",
  );
  const [ling32MtpMode, setLing32MtpMode] = useState<"auto" | "on" | "off">(
    st.runtime.ling32_mtp_mode ?? "auto",
  );
  const [ling32VisionDevice, setLing32VisionDevice] = useState<
    "auto" | "gpu" | "cpu"
  >(st.runtime.ling32_vision_device ?? "auto");
  const [ling32TurboSsd, setLing32TurboSsd] = useState(
    st.runtime.ling32_turbo_ssd ?? true,
  );
  const [ling32Thinking, setLing32Thinking] = useState<"on" | "off">(
    st.runtime.ling32_thinking ?? "on",
  );
  const [busy, setBusy] = useState(false);

  // Keep form synchronized when model or server runtime changes.
  useEffect(() => {
    setIdle(st.runtime.idle_unload_s);
    setFreeComfy(st.runtime.free_comfyui);
    setParallel(st.runtime.parallel);
    setCacheMib(st.runtime.conversation_cache_mib);
    setReserve(st.runtime.ram_reserve_gb ?? 0);
    setPromptCacheSpread(st.runtime.prompt_cache_spread ?? true);
    setAgentCacheOpt(st.runtime.agent_cache_optimize ?? true);
    setQwen4Effort(st.runtime.qwen4_effort ?? "high");
    setQwen4MtpMode(st.runtime.qwen4_mtp_mode ?? "auto");
    setLing32MtpMode(st.runtime.ling32_mtp_mode ?? "auto");
    setLing32VisionDevice(st.runtime.ling32_vision_device ?? "auto");
    setLing32TurboSsd(st.runtime.ling32_turbo_ssd ?? true);
    setLing32Thinking(st.runtime.ling32_thinking ?? "on");
  }, [
    st.desired.id,
    st.runtime.idle_unload_s,
    st.runtime.free_comfyui,
    st.runtime.parallel,
    st.runtime.conversation_cache_mib,
    st.runtime.ram_reserve_gb,
    st.runtime.prompt_cache_spread,
    st.runtime.agent_cache_optimize,
    st.runtime.qwen4_effort,
    st.runtime.qwen4_mtp_mode,
    st.runtime.ling32_mtp_mode,
    st.runtime.ling32_vision_device,
    st.runtime.ling32_turbo_ssd,
    st.runtime.ling32_thinking,
  ]);

  const supportsCache = st.conversation_cache_choices.length > 0;
  const total = st.ram_total_gb ?? 0;
  const plan = st.ram_plan;

  const runtimeChanged =
    idle !== st.runtime.idle_unload_s ||
    freeComfy !== st.runtime.free_comfyui ||
    parallel !== st.runtime.parallel ||
    (supportsCache && cacheMib !== st.runtime.conversation_cache_mib) ||
    reserve !== (st.runtime.ram_reserve_gb ?? 0) ||
    promptCacheSpread !== (st.runtime.prompt_cache_spread ?? true) ||
    agentCacheOpt !== (st.runtime.agent_cache_optimize ?? true) ||
    qwen4Effort !== (st.runtime.qwen4_effort ?? "high") ||
    qwen4MtpMode !== (st.runtime.qwen4_mtp_mode ?? "auto") ||
    ling32MtpMode !== (st.runtime.ling32_mtp_mode ?? "auto") ||
    ling32VisionDevice !== (st.runtime.ling32_vision_device ?? "auto") ||
    ling32TurboSsd !== (st.runtime.ling32_turbo_ssd ?? true) ||
    ling32Thinking !== (st.runtime.ling32_thinking ?? "on");

  const applyAll = async () => {
    setBusy(true);
    try {
      const payload: Parameters<typeof strataRuntime>[0] = {
        idle_unload_s: idle,
        free_comfyui: freeComfy,
        parallel,
        ram_reserve_gb: reserve,
        prompt_cache_spread: promptCacheSpread,
        agent_cache_optimize: agentCacheOpt,
        qwen4_effort: qwen4Effort,
        qwen4_mtp_mode: qwen4MtpMode,
        ling32_mtp_mode: ling32MtpMode,
        ling32_vision_device: ling32VisionDevice,
        ling32_turbo_ssd: ling32TurboSsd,
        ling32_thinking: ling32Thinking,
      };
      if (supportsCache) payload.conversation_cache_mib = cacheMib;
      const r = await strataRuntime(payload);
      onStatus(r.status);
      toast.ok(
        "Настройки сохранены",
        r.restarted
          ? "Сервер перезапускается с новыми настройками"
          : "Применятся при следующем включении",
      );
    } catch (e) {
      toast.error("Не удалось сохранить настройки", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4 text-xs">
      {/* Компактная сетка настроек работы и памяти */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
          <div className="font-medium text-slate-200">Работа модели</div>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-slate-300">
              Выгрузка по простою
              <select
                className={`${select} !w-auto`}
                value={idle}
                onChange={(e) => setIdle(Number(e.target.value))}
              >
                {st.idle_choices.map((c) => (
                  <option key={c} value={c}>
                    {idleLabel(c)}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              Параллельно
              <select
                className={`${select} !w-auto`}
                value={parallel}
                disabled={st.parallel_choices.length <= 1}
                onChange={(e) => setParallel(Number(e.target.value))}
              >
                {st.parallel_choices.map((c) => (
                  <option key={c} value={c}>
                    {c === 1 ? "1 — по очереди" : `${c} одновременно`}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {supportsCache ? (
            <label className="flex items-center gap-1.5 text-slate-300">
              Кэш разговоров
              <select
                className={`${select} !w-auto`}
                value={cacheMib}
                onChange={(e) => setCacheMib(Number(e.target.value))}
              >
                {st.conversation_cache_choices.map((c) => (
                  <option key={c} value={c}>
                    {c === 0 ? "выключен" : `${c / 1024} ГБ ОЗУ`}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <div className="text-slate-500">
              Кэш разговоров не используется текущим движком ({st.desired.id}).
            </div>
          )}
          <label className="flex items-center gap-2 text-slate-300">
            <input
              type="checkbox"
              checked={freeComfy}
              disabled={idle === 0}
              onChange={(e) => setFreeComfy(e.target.checked)}
            />
            Перед загрузкой просить ComfyUI освободить VRAM
          </label>
        </div>

        <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
          <div className="font-medium text-slate-200">Оперативная память</div>
          <label className="flex items-center gap-2 text-slate-300">
            Оставлять системе
            <select
              className={`${select} !w-auto`}
              value={reserve}
              onChange={(e) => setReserve(Number(e.target.value))}
            >
              {st.reserve_choices.map((c) => (
                <option key={c} value={c} disabled={!!c && total - c < 24}>
                  {c === 0 ? "без ограничения" : `${c} ГБ`}
                </option>
              ))}
            </select>
          </label>
          {plan && (
            <div className="text-slate-400">
              {plan.limit_gb
                ? `Предел контейнера: ${plan.limit_gb} ГБ из ${total.toFixed(0)} ГБ. `
                : `Всего ОЗУ: ${total.toFixed(0)} ГБ. `}
              {RAM_MODE[plan.mode] && `Режим: ${RAM_MODE[plan.mode]}.`}
            </div>
          )}
          <details className="text-slate-500">
            <summary className="cursor-pointer hover:text-slate-300">
              Как работают выгрузка и запас ОЗУ
            </summary>
            <p className="mt-1 leading-relaxed">
              Выгруженная модель загружается обратно при первом запросе (~30 с).
              Задачи Студии сами выгружают сервер перед запуском. Чем больше
              запас ОЗУ системе, тем меньше экспертов держится в памяти (модель
              переходит в low-RAM или streaming с диска и отвечает медленнее).
            </p>
          </details>
        </div>
      </div>

      {/* Кэширование популярных агентов и параметры Qwen4 */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
          <div className="font-medium text-slate-200">
            Кэширование для агентов
          </div>
          <label className="flex items-start gap-2 text-slate-300">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={promptCacheSpread}
              onChange={(e) => setPromptCacheSpread(e.target.checked)}
            />
            <span>
              Геометрические чекпоинты промпта (<code>--prompt-cache-spread</code>)
              <span className="block text-[11px] text-slate-500">
                При сжатии или правке истории агент продолжает с ближайшего чекпоинта вместо пересчёта с нуля (0 доп. ОЗУ).
              </span>
            </span>
          </label>
          <label className="flex items-start gap-2 text-slate-300">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={agentCacheOpt}
              onChange={(e) => setAgentCacheOpt(e.target.checked)}
            />
            <span>
              Оптимизация префикса популярных агентов
              <span className="block text-[11px] text-slate-500">
                8 слотов и порог 2048 токенов защищают длинные сессии (Claude Code, OpenCode, «Света») от вытеснения короткими вызовами + сохранение KV-префикса при смене рассуждений.
              </span>
            </span>
          </label>
        </div>

        <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
          <div className="font-medium text-slate-200">
            Настройки Qwen4-35B-A3B
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-slate-300">
              Рассуждения (effort)
              <select
                className={`${select} !w-auto`}
                value={qwen4Effort}
                onChange={(e) =>
                  setQwen4Effort(
                    e.target.value as "off" | "low" | "high" | "xhigh",
                  )
                }
              >
                <option value="high">high (по умолчанию)</option>
                <option value="xhigh">xhigh (максимум)</option>
                <option value="low">low (быстрее)</option>
                <option value="off">off (без рассуждений)</option>
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              MTP-драфтер
              <select
                className={`${select} !w-auto`}
                value={qwen4MtpMode}
                onChange={(e) =>
                  setQwen4MtpMode(e.target.value as "auto" | "on" | "off")
                }
              >
                <option value="auto">auto (рекомендуется)</option>
                <option value="on">on (принудительно)</option>
                <option value="off">off (выключен)</option>
              </select>
            </label>
          </div>
          <div className="text-[11px] text-slate-400">
            Режим <span className="text-indigo-300">Loop (2 прохода)</span> включается для всей модели рядом с контекстом и картинками на вкладке «Установленные».
            {st.runtime.loop_active ? (
              <span className="ml-2 text-[10px] px-1.5 py-0.5 rounded bg-emerald-950 text-emerald-300">
                активен
              </span>
            ) : st.runtime.loop_file_present ? (
              <span className="ml-2 text-[10px] px-1.5 py-0.5 rounded bg-blue-950 text-blue-300">
                адаптер скачан (~147 МБ)
              </span>
            ) : null}
          </div>
        </div>
      </div>

      {/* Ускорение Ling-3.2-Air */}
      <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
        <div className="font-medium text-slate-200">
          Ускорение Ling-3.2-Air (104B/124B MoE)
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-1.5 text-slate-300">
            MTP-драфтер
            <select
              className={`${select} !w-auto`}
              value={ling32MtpMode}
              onChange={(e) =>
                setLing32MtpMode(e.target.value as "auto" | "on" | "off")
              }
            >
              <option value="auto">auto (рекомендуется)</option>
              <option value="on">on (принудительно)</option>
              <option value="off">off (выключен)</option>
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-slate-300">
            Устройство Vision
            <select
              className={`${select} !w-auto`}
              value={ling32VisionDevice}
              onChange={(e) =>
                setLing32VisionDevice(
                  e.target.value as "auto" | "gpu" | "cpu",
                )
              }
            >
              <option value="auto">auto (по умолчанию)</option>
              <option value="gpu">gpu (быстрее для изображений)</option>
              <option value="cpu">cpu (экономия VRAM)</option>
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-slate-300">
            Рассуждения
            <select
              className={`${select} !w-auto`}
              value={ling32Thinking}
              onChange={(e) =>
                setLing32Thinking(e.target.value as "on" | "off")
              }
            >
              <option value="on">on (включены)</option>
              <option value="off">off (выключены)</option>
            </select>
          </label>
        </div>
        <label className="flex items-start gap-2 text-slate-300">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={ling32TurboSsd}
            onChange={(e) => setLing32TurboSsd(e.target.checked)}
          />
          <span>
            Ускоренный SSD-стриминг (<code>--turbo-ssd</code>)
            <span className="block text-[11px] text-slate-500">
              Ускоряет подкачку холодных экспертов с NVMe при нехватке ОЗУ.
            </span>
          </span>
        </label>
        {st.engine_telemetry && (
          <div className="rounded border border-slate-800/80 bg-slate-950/50 px-2.5 py-2 text-[11px] text-slate-300 space-y-1">
            <div className="font-medium text-emerald-300">
              Телеметрия движка (<code>/v1/status</code>)
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
              {Object.entries(st.engine_telemetry).map(([k, v]) => (
                <span key={k}>
                  <span className="text-slate-500">{k}:</span>{" "}
                  <code className="text-slate-200">
                    {v === null || v === undefined
                      ? "—"
                      : typeof v === "object"
                        ? JSON.stringify(v)
                        : String(v)}
                  </code>
                </span>
              ))}
            </div>
          </div>
        )}
        <div className="text-[11px] text-slate-500 leading-relaxed">
          Совет: Tier C <code className="text-slate-300">ling-3.2-air-SQ-96</code>{" "}
          (88.7 ГБ, Vision + MTP) даёт максимальное качество со стримингом с диска; для полного размещения в памяти без подкачки на 24 ГБ VRAM + 59 ГБ ОЗУ выбирайте Project Maya{" "}
          <code className="text-slate-300">ling-3.2-air-maya-s</code> (36.9 ГБ) или{" "}
          <code className="text-slate-300">ling-3.2-air-maya-m</code> (46.0 ГБ).
        </div>
      </div>

      <div className="flex items-center gap-2">
        <button
          type="button"
          className={btnPrimary}
          disabled={busy || !runtimeChanged}
          onClick={() => void applyAll()}
        >
          {busy ? "Сохраняю…" : "Применить настройки"}
        </button>
      </div>

      <StrataAccessBlock externalUrl={st.external_url} />
    </div>
  );
}

function StrataAccessBlock({ externalUrl }: { externalUrl: string | null }) {
  const toast = useToast();
  const [access, setAccess] = useState<StrataAccess | null>(null);

  const reveal = async () => {
    try {
      setAccess(await strataAccess());
    } catch (e) {
      toast.error("Не удалось получить ключ", errText(e));
    }
  };

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      toast.ok("Скопировано");
    } catch {
      toast.error("Буфер обмена недоступен", text);
    }
  };

  if (!externalUrl) {
    return (
      <div className="border-t border-slate-800 pt-3 text-slate-500">
        Внешний доступ не настроен: задайте{" "}
        <code className="bg-slate-900 px-1 rounded">STRATA_PUBLIC_URL</code> в{" "}
        <code className="bg-slate-900 px-1 rounded">infra/.env</code>.
      </div>
    );
  }
  const base = `${externalUrl.replace(/\/$/, "")}/v1`;
  return (
    <div className="space-y-2 border-t border-slate-800 pt-3">
      <div className="font-medium text-slate-300">
        Доступ по локальной сети (OpenAI-совместимый API)
      </div>
      <div className="flex flex-wrap items-center gap-2 text-slate-300">
        <code className="bg-slate-900 px-2 py-0.5 rounded break-all">
          {base}
        </code>
        <button className={btnSecondary} onClick={() => void copy(base)}>
          Копировать URL
        </button>
        {access?.api_key ? (
          <>
            <code className="bg-slate-900 px-2 py-0.5 rounded break-all">
              {access.api_key}
            </code>
            <button
              className={btnSecondary}
              onClick={() => void copy(access.api_key ?? "")}
            >
              Копировать ключ
            </button>
          </>
        ) : (
          <button className={btnSecondary} onClick={() => void reveal()}>
            Показать API-ключ
          </button>
        )}
      </div>
    </div>
  );
}
