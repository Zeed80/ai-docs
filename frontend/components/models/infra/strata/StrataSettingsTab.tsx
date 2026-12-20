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
  const [cacheMib, setCacheMib] = useState(st.runtime.conversation_cache_mib);
  const [reserve, setReserve] = useState(st.runtime.ram_reserve_gb ?? 0);
  const [promptCacheSpread, setPromptCacheSpread] = useState(
    st.runtime.prompt_cache_spread ?? true,
  );
  const [agentCacheOpt, setAgentCacheOpt] = useState(
    st.runtime.agent_cache_optimize ?? true,
  );
  const [autoRefreshCatalog, setAutoRefreshCatalog] = useState(
    st.runtime.auto_refresh_catalog ?? true,
  );
  const [autoUpdateEngines, setAutoUpdateEngines] = useState(
    st.runtime.auto_update_engines ?? false,
  );
  const [autoUpdateModelFiles, setAutoUpdateModelFiles] = useState(
    st.runtime.auto_update_model_files ?? false,
  );
  const [busy, setBusy] = useState(false);

  // Keep form synchronized when model or server runtime changes.
  useEffect(() => {
    setIdle(st.runtime.idle_unload_s);
    setFreeComfy(st.runtime.free_comfyui);
    setCacheMib(st.runtime.conversation_cache_mib);
    setReserve(st.runtime.ram_reserve_gb ?? 0);
    setPromptCacheSpread(st.runtime.prompt_cache_spread ?? true);
    setAgentCacheOpt(st.runtime.agent_cache_optimize ?? true);
    setAutoRefreshCatalog(st.runtime.auto_refresh_catalog ?? true);
    setAutoUpdateEngines(st.runtime.auto_update_engines ?? false);
    setAutoUpdateModelFiles(st.runtime.auto_update_model_files ?? false);
  }, [
    st.desired.id,
    st.runtime.idle_unload_s,
    st.runtime.free_comfyui,
    st.runtime.conversation_cache_mib,
    st.runtime.ram_reserve_gb,
    st.runtime.prompt_cache_spread,
    st.runtime.agent_cache_optimize,
    st.runtime.auto_refresh_catalog,
    st.runtime.auto_update_engines,
    st.runtime.auto_update_model_files,
  ]);

  const supportsCache = st.conversation_cache_choices.length > 0;
  const total = st.ram_total_gb ?? 0;
  const plan = st.ram_plan;

  const autoRefreshChanged =
    autoRefreshCatalog !== (st.runtime.auto_refresh_catalog ?? true);
  const autoEnginesChanged =
    autoUpdateEngines !== (st.runtime.auto_update_engines ?? false);
  const autoFilesChanged =
    autoUpdateModelFiles !== (st.runtime.auto_update_model_files ?? false);

  const runtimeChanged =
    idle !== st.runtime.idle_unload_s ||
    freeComfy !== st.runtime.free_comfyui ||
    (supportsCache && cacheMib !== st.runtime.conversation_cache_mib) ||
    reserve !== (st.runtime.ram_reserve_gb ?? 0) ||
    promptCacheSpread !== (st.runtime.prompt_cache_spread ?? true) ||
    agentCacheOpt !== (st.runtime.agent_cache_optimize ?? true) ||
    autoRefreshChanged ||
    autoEnginesChanged ||
    autoFilesChanged;

  const applyAll = async () => {
    setBusy(true);
    try {
      const payload: Parameters<typeof strataRuntime>[0] = {
        idle_unload_s: idle,
        free_comfyui: freeComfy,
        ram_reserve_gb: reserve,
        prompt_cache_spread: promptCacheSpread,
        agent_cache_optimize: agentCacheOpt,
      };
      if (supportsCache) payload.conversation_cache_mib = cacheMib;
      if (autoRefreshChanged) payload.auto_refresh_catalog = autoRefreshCatalog;
      if (autoEnginesChanged) payload.auto_update_engines = autoUpdateEngines;
      if (autoFilesChanged) payload.auto_update_model_files = autoUpdateModelFiles;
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
              ComfyUI (и из Студии, и при прямом запуске воркфлоу в ComfyUI) сама
              принудительно выгружает Strata, Project Maya, Ollama, vLLM и llama.cpp
              перед генерацией, поэтому простой можно увеличивать до 1–4 часов или
              ставить «никогда». Чем больше запас ОЗУ системе, тем меньше экспертов
              держится в памяти (модель переходит в low-RAM или streaming с диска и
              отвечает медленнее).
            </p>
          </details>
        </div>
      </div>

      {/* Кэширование популярных агентов */}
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

      {/* Автоматизация обновлений */}
      <div className="rounded border border-slate-800 bg-slate-900/30 p-3 space-y-2.5">
        <div className="font-medium text-slate-200">
          Автоматизация обновлений
        </div>
        <label className="flex items-start gap-2 text-slate-300">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={autoRefreshCatalog}
            onChange={(e) => setAutoRefreshCatalog(e.target.checked)}
          />
          <span>
            Автообновление каталога и проверка релизов (каждые 6 ч)
            <span className="block text-[11px] text-slate-500">
              Обновляет список моделей, поддерживаемые возможности (MTP, контекст, батчинг) и присылает уведомление при выходе новой версии Strata или Project Maya.
            </span>
          </span>
        </label>
        <label className="flex items-start gap-2 text-slate-300">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={autoUpdateEngines}
            onChange={(e) => setAutoUpdateEngines(e.target.checked)}
          />
          <span>
            Автообновление движков ночью в простое (03:15 UTC)
            <span className="block text-[11px] text-slate-500">
              Запускает обновление Strata или Project Maya только когда контейнеры не заняты и нет активных загрузок.
            </span>
          </span>
        </label>
        <label className="flex items-start gap-2 text-slate-300">
          <input
            type="checkbox"
            className="mt-0.5"
            checked={autoUpdateModelFiles}
            onChange={(e) => setAutoUpdateModelFiles(e.target.checked)}
          />
          <span>
            Автообновление устаревших файлов моделей ночью в простое
            <span className="block text-[11px] text-slate-500">
              Последовательно докачивает обновлённые драфтеры (MTP / DMTP-5 / DFlash 2), Vision и шаблоны чата для установленных моделей с пометкой «Обновление файлов».
            </span>
          </span>
        </label>
      </div>

      <div className="rounded border border-slate-800/80 bg-slate-900/20 px-3 py-2 text-[11px] text-slate-400">
        Параметры конкретных моделей (контекст, параллельные агенты, Vision, Loop, MTP-драфтер, Turbo-SSD) теперь настраиваются прямо на карточке нужной модели во вкладке «Установленные».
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
