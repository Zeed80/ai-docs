"use client";

import type {
  StrataQuant,
  StrataSlotPlanItem,
  StrataStatus,
} from "@/lib/models/types";
import {
  btnPrimary,
  btnSecondary,
  ctxLabel,
  engineDisplayName,
  familyTitle,
} from "./shared";

export function StrataSwitchDialog({
  st,
  confirm,
  busy,
  plan,
  moveSlots,
  setMoveSlots,
  restore,
  setRestore,
  current,
  needsDownload,
  onConfirm,
  onCancel,
}: {
  st: StrataStatus;
  confirm: "strata" | "ollama";
  busy: boolean;
  plan: StrataSlotPlanItem[] | null;
  moveSlots: Set<string>;
  setMoveSlots: (next: Set<string>) => void;
  restore: boolean;
  setRestore: (v: boolean) => void;
  current: StrataQuant | undefined;
  needsDownload: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const engineName = engineDisplayName(st.active_engine);
  const parallel = st.runtime.parallel;

  if (confirm === "strata") {
    return (
      <div className="rounded border border-blue-800 bg-blue-950/30 p-3 space-y-3">
        <div className="text-sm text-slate-100">
          Отдать видеокарту {engineName} ({familyTitle(st, st.desired.family)}{" "}
          {st.desired.model}, контекст {ctxLabel(st.desired.context)}
          {st.desired.vision ? ", с картинками" : ""})
        </div>
        <ul className="text-xs text-slate-300 list-disc pl-5 space-y-0.5">
          <li>
            Модели Ollama будут выгружены с GPU; узел ollama-cpu продолжит
            работать.
          </li>
          <li>
            Загрузка модели занимает 1–3 минуты; параллельных запросов:{" "}
            {parallel === 1 ? "1 (в очередь)" : `${parallel} одновременно`}.
          </li>
          {needsDownload && current && (
            <li className="text-amber-200">
              {current.id} ещё не скачана: потребуется ~
              {Math.round(current.disk_need_gb ?? 0)} ГБ (свободно{" "}
              {st.disk_free_gb?.toFixed(0) ?? "?"} ГБ). Лучше скачать её заранее
              на вкладке «Каталог».
            </li>
          )}
        </ul>
        {plan && (
          <div className="space-y-1 max-h-48 overflow-auto pr-1">
            <div className="text-xs font-medium text-slate-300">
              Слоты, которые переедут (вернутся при обратном переключении):
            </div>
            {plan.map((p) => (
              <label
                key={p.slot}
                className={`flex flex-wrap items-baseline gap-2 text-xs ${
                  p.move ? "text-slate-200" : "text-slate-500"
                }`}
              >
                <input
                  type="checkbox"
                  disabled={!p.move}
                  checked={moveSlots.has(p.slot)}
                  onChange={(e) => {
                    const next = new Set(moveSlots);
                    if (e.target.checked) next.add(p.slot);
                    else next.delete(p.slot);
                    setMoveSlots(next);
                  }}
                />
                <span className="font-medium">{p.label}</span>
                <span className="font-mono text-slate-500 break-all">
                  {p.current_model ?? "—"}
                </span>
                <span
                  className={
                    !p.move && p.reason.includes("перестанет")
                      ? "text-amber-300"
                      : ""
                  }
                >
                  · {p.reason}
                </span>
              </label>
            ))}
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            className={btnPrimary}
            disabled={busy}
            onClick={onConfirm}
          >
            {busy ? "Переключаю…" : "Отдать видеокарту Strata"}
          </button>
          <button
            className={btnSecondary}
            disabled={busy}
            onClick={onCancel}
          >
            Отмена
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="rounded border border-blue-800 bg-blue-950/30 p-3 space-y-3">
      <div className="text-sm text-slate-100">Вернуть видеокарту Ollama</div>
      <div className="text-xs text-slate-300">
        {engineName} будет остановлена, видеопамять и ОЗУ освободятся. Текущие
        запросы прервутся.
      </div>
      <label className="flex items-center gap-2 text-xs text-slate-200">
        <input
          type="checkbox"
          checked={restore}
          disabled={!st.switch_revision}
          onChange={(e) => setRestore(e.target.checked)}
        />
        {st.switch_revision
          ? "Вернуть слоты, перенесённые при переключении (кроме изменённых вручную)"
          : "Слоты при переключении не переносились — возвращать нечего"}
      </label>
      <div className="flex flex-wrap gap-2">
        <button className={btnPrimary} disabled={busy} onClick={onConfirm}>
          {busy ? "Переключаю…" : "Вернуть Ollama"}
        </button>
        <button className={btnSecondary} disabled={busy} onClick={onCancel}>
          Отмена
        </button>
      </div>
    </div>
  );
}
