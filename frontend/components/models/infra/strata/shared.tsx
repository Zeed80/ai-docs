"use client";

import { useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { btn } from "@/components/ui/primitives/tokens";
import { strataDeleteQuant } from "@/lib/models/api";
import type {
  StorageDiskId,
  StorageDiskInfo,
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
  seppia: "C++20/CUDA LRU VRAM → pinned RAM → NVMe",
};

export const ctxLabel = (n: number) =>
  n >= 1048576 ? `${Math.round(n / 1048576)}M` : `${Math.round(n / 1024)}K`;

export const idleLabel = (sec: number) =>
  sec === 0
    ? "никогда"
    : sec < 60
      ? `${sec} с`
      : sec >= 3600 && sec % 3600 === 0
        ? `${sec / 3600} ч`
        : `${Math.round(sec / 60)} мин`;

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

export function engineDisplayName(engine?: StrataEngine): string {
  if (engine === "maya") return "Project Maya";
  if (engine === "seppia") return "Seppia";
  return "Strata";
}

export function EngineBadge({ engine }: { engine?: StrataEngine }) {
  const cls =
    engine === "seppia"
      ? "bg-amber-900/60 text-amber-200 border border-amber-700/60"
      : engine === "maya"
        ? "bg-purple-900/60 text-purple-200 border border-purple-800/60"
        : "bg-slate-800 text-slate-300 border border-slate-700";
  const label =
    engine === "seppia" ? "Seppia" : engine === "maya" ? "Maya" : "Strata";
  return (
    <span className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${cls}`}>
      {label}
    </span>
  );
}

export function DiskBadge({ disk }: { disk?: StorageDiskId | null }) {
  if (!disk) return null;
  const isExtra = disk === "extra";
  return (
    <span
      className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${
        isExtra
          ? "bg-violet-950/70 text-violet-200 border border-violet-700/60"
          : "bg-slate-800/80 text-slate-300 border border-slate-700/80"
      }`}
      title={isExtra ? "Дополнительный NVMe (/mnt/scratch-nvme)" : "Основной NVMe (/)"}
    >
      {isExtra ? "Доп. диск" : "Основной"}
    </span>
  );
}

export function StorageDiskPicker({
  disks,
  value,
  onChange,
  disabled,
}: {
  disks?: StorageDiskInfo[];
  value: StorageDiskId;
  onChange: (disk: StorageDiskId) => void;
  disabled?: boolean;
}) {
  if (!disks || disks.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-xs">
      <span className="text-slate-400">Диск для скачивания:</span>
      {disks.map((d) => {
        const active = value === d.id;
        const isDisabled = disabled || !d.available;
        return (
          <button
            key={d.id}
            type="button"
            disabled={isDisabled}
            title={d.reason ?? `${d.label} (${d.mount})`}
            onClick={() => onChange(d.id)}
            className={`px-2 py-1 rounded border text-[11px] transition-colors ${
              active
                ? "border-blue-500 bg-blue-950/50 text-blue-100"
                : "border-slate-700 bg-slate-900/60 text-slate-300 hover:bg-slate-800"
            } disabled:opacity-45 disabled:cursor-not-allowed`}
          >
            {d.label}
            {d.available && d.free_gb != null
              ? ` · ${Math.round(d.free_gb)} ГБ своб.`
              : " · не смонтирован"}
          </button>
        );
      })}
    </div>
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
