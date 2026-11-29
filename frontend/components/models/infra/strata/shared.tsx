"use client";

import { useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { btn } from "@/components/ui/primitives/tokens";
import { strataDeleteQuant } from "@/lib/models/api";
import type {
  StrataEngine,
  StrataPhase,
  StrataRamMode,
  StrataStatus,
} from "@/lib/models/types";

export const btnPrimary = `${btn} bg-blue-600 hover:bg-blue-700 text-white disabled:opacity-50`;
export const btnSecondary = `${btn} bg-slate-700 hover:bg-slate-600 text-slate-200 disabled:opacity-50`;
export const btnDanger = `${btn} bg-red-700 hover:bg-red-600 text-white disabled:opacity-50`;

export const PHASE: Record<StrataPhase, { text: string; cls: string }> = {
  not_created: {
    text: "не установлена",
    cls: "bg-slate-700 text-slate-300",
  },
  stopped: { text: "выключена", cls: "bg-slate-700 text-slate-300" },
  installing: {
    text: "скачивание и установка",
    cls: "bg-amber-900/60 text-amber-200",
  },
  loading: { text: "загрузка в память", cls: "bg-amber-900/60 text-amber-200" },
  ready: { text: "работает", cls: "bg-emerald-900/60 text-emerald-200" },
  unloaded: {
    text: "выгружена по простою",
    cls: "bg-slate-700 text-slate-300",
  },
};

export const RAM_MODE: Record<StrataRamMode, string> = {
  auto: "",
  off: "все эксперты в ОЗУ",
  resident: "часть экспертов на GPU (low-RAM)",
  mmap: "через файловый кэш (медленнее)",
  budget: "часть экспертов с SSD",
  own: "почти целиком на GPU",
  mem_total: "ОЗУ + VRAM совместно",
  shape: "официальный shape-движок",
  maya: "стриминг VRAM → RAM → NVMe",
};

export const ctxLabel = (n: number) => `${Math.round(n / 1024)}K`;

export const idleLabel = (sec: number) =>
  sec === 0 ? "никогда" : sec < 60 ? `${sec} с` : `${Math.round(sec / 60)} мин`;

export const familyTitle = (st: StrataStatus, family: string) =>
  st.families.find((f) => f.family === family)?.title ?? family;

export const errText = (e: unknown) => String((e as Error).message ?? e);

export const olderThan = (
  version: string | null | undefined,
  need: string | null,
) => {
  if (!version || !need) return false;
  const a = version.split(".").map(Number);
  const b = need.split(".").map(Number);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const d = (a[i] ?? 0) - (b[i] ?? 0);
    if (d !== 0) return d < 0;
  }
  return false;
};

export function EngineBadge({ engine }: { engine?: StrataEngine }) {
  const isMaya = engine === "maya";
  return (
    <span
      className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${
        isMaya
          ? "bg-purple-900/60 text-purple-200 border border-purple-800/60"
          : "bg-slate-800 text-slate-300 border border-slate-700"
      }`}
    >
      {isMaya ? "Maya" : "Strata"}
    </span>
  );
}

export function QuantDelete({
  model,
  sizeGb,
  onDeleted,
}: {
  model: string;
  sizeGb: number | null;
  onDeleted: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  const remove = async () => {
    setBusy(true);
    try {
      const r = await strataDeleteQuant(model);
      onDeleted(r.status);
      toast.ok(`${model} удалена`, `Освобождено ~${Math.round(r.freed_gb)} ГБ`);
    } catch (e) {
      toast.error("Не удалось удалить", errText(e));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };

  if (!confirming) {
    return (
      <button
        type="button"
        className="text-xs text-red-400 hover:text-red-300"
        aria-label={`Удалить ${model}`}
        onClick={() => setConfirming(true)}
      >
        Удалить
      </button>
    );
  }
  return (
    <span className="flex flex-wrap items-center gap-2">
      <span className="text-red-300">
        Удалить {model}
        {sizeGb != null ? ` (${sizeGb} ГБ)` : ""}?
      </span>
      <button
        type="button"
        className={btnDanger}
        disabled={busy}
        onClick={() => void remove()}
      >
        {busy ? "Удаляю…" : "Да, удалить"}
      </button>
      <button
        type="button"
        className={btnSecondary}
        disabled={busy}
        onClick={() => setConfirming(false)}
      >
        Отмена
      </button>
    </span>
  );
}
