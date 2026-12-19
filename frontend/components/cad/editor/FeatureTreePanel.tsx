"use client";

import { useRef, useState } from "react";
import { Eye, EyeOff, Focus } from "lucide-react";

import type { EmgOperationNode } from "@/lib/emg-tree";
import { kindLabel } from "@/lib/emg-tree";
import type { CadTopologyBody } from "@/lib/studio-api";

const KIND_ICON: Record<string, string> = {
  extrude: "▭",
  revolve: "◎",
  loft: "▱",
  sweep: "〰",
  shell: "▢",
  thread: "⌀",
  hole: "◯",
  boss: "⬤",
  pocket: "▣",
  fillet: "◜",
  chamfer: "◤",
  groove: "▬",
  keyway: "▤",
  rib: "▮",
  intersect: "∩",
  cut_prism: "◫",
  boolean: "⊕",
  brep: "◆",
  section_outer: "◐",
  section_bore: "◑",
  cross_hole: "◍",
  axial_hole_pattern: "⁙",
  circular_hole_pattern: "⁘",
  hole_pattern: "⁛",
  slot: "▭",
};

export interface OperationTreeIssue {
  code: string;
  message: string;
  source: "kernel" | "model_graph";
}

function operationSummary(op: EmgOperationNode): string | null {
  const byName = new Map(op.params.map((p) => [p.name, p.value]));
  const num = (k: string) => {
    const v = byName.get(k);
    return typeof v === "number" && Number.isFinite(v) ? v : null;
  };
  if (op.kind === "revolve") {
    const pts = byName.get("profile_points");
    if (Array.isArray(pts) && pts.length >= 2) {
      const maxD = Math.max(...pts.map((p: { r?: number }) => Number(p?.r ?? 0) * 2));
      const zs = pts.map((p: { z?: number }) => Number(p?.z ?? 0));
      const len = Math.max(...zs) - Math.min(...zs);
      return `Ø${maxD.toFixed(1)} × ${len.toFixed(1)} мм`;
    }
  }
  if (op.kind === "extrude") {
    const w = num("width_mm");
    const h = num("height_mm");
    const d = num("depth_mm");
    if (w && h && d) return `${Number(w.toFixed(1))}×${Number(h.toFixed(1))}×${Number(d.toFixed(1))}`;
    if (d) return `h=${Number(d.toFixed(1))} мм`;
  }
  if (op.kind === "hole") {
    const dia = num("diameter_mm");
    const depth = num("depth_mm");
    const through = byName.get("through");
    if (dia) {
      return `Ø${Number(dia.toFixed(1))}${through === false && depth ? ` × ${Number(depth.toFixed(1))}` : " скв."}`;
    }
  }
  if (op.kind === "chamfer" || op.kind === "fillet") {
    const sz = num("size_mm");
    if (sz) return op.kind === "chamfer" ? `${Number(sz.toFixed(1))}×45°` : `R${Number(sz.toFixed(1))}`;
  }
  if (op.kind === "boss" || op.kind === "pocket" || op.kind === "rib") {
    const dia = num("diameter_mm");
    const w = num("width_mm");
    const h = num("height_mm");
    const d = num("depth_mm");
    if (dia && d) return `Ø${Number(dia.toFixed(1))} × ${Number(d.toFixed(1))}`;
    if (w && h && d) return `${Number(w.toFixed(1))}×${Number(h.toFixed(1))}×${Number(d.toFixed(1))}`;
  }
  if (op.kind === "boolean") {
    const opName = String(byName.get("operation") ?? "");
    const labels: Record<string, string> = {
      fuse: "Объединение",
      cut: "Вычитание",
      common: "Пересечение",
    };
    return labels[opName] ?? opName;
  }
  if (op.kind === "thread") {
    const spec = byName.get("spec");
    if (spec) return String(spec);
  }
  if (op.kind === "shell") {
    const th = num("thickness_mm");
    if (th) return `s=${Number(th.toFixed(1))} мм`;
  }
  return null;
}

function DeleteButton({
  op,
  busy,
  onConfirm,
}: {
  op: EmgOperationNode;
  busy: boolean;
  onConfirm: (reason: string) => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [reason, setReason] = useState("");
  if (confirming) {
    return (
      <span
        className="flex shrink-0 items-center gap-1 text-[10px]"
        onClick={(event) => event.stopPropagation()}
      >
        <input
          type="text"
          value={reason}
          autoFocus
          aria-label="Причина удаления операции"
          placeholder="Причина (необяз.)"
          onChange={(event) => setReason(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              setReason("");
              setConfirming(false);
            }
            if (event.key === "Enter") {
              setConfirming(false);
              onConfirm(reason.trim() || "Удалено в 3D-редакторе");
              setReason("");
            }
          }}
          className="w-24 rounded border border-white/10 bg-zinc-950 px-1.5 py-0.5 text-zinc-200 outline-none focus:border-sky-500/60"
        />
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setConfirming(false);
            onConfirm(reason.trim() || "Удалено в 3D-редакторе");
            setReason("");
          }}
          className="rounded bg-red-500/20 px-1.5 py-0.5 text-red-300 hover:bg-red-500/30 disabled:opacity-40"
        >
          Да
        </button>
        <button
          type="button"
          onClick={() => {
            setReason("");
            setConfirming(false);
          }}
          className="rounded px-1.5 py-0.5 text-zinc-400 hover:bg-white/10"
        >
          Отмена
        </button>
      </span>
    );
  }
  return (
    <button
      type="button"
      title={
        op.featureIds.length > 0
          ? "Удалить операцию (отметить как отсутствующую на чертеже)"
          : "Удалить операцию"
      }
      onClick={(event) => {
        event.stopPropagation();
        setConfirming(true);
      }}
      className="shrink-0 rounded px-1 text-zinc-400 opacity-0 hover:bg-red-500/15 hover:text-red-300 group-hover:opacity-100"
    >
      ✕
    </button>
  );
}

export default function FeatureTreePanel({
  operations,
  guessedOperationIds,
  selectedId,
  onSelect,
  onDelete,
  deleteBusyId,
  operationIssues = new Map(),
  bodies = [],
  hiddenBodyIndices,
  onToggleBodyVisibility,
  onIsolateBody,
  onContextMenu,
}: {
  operations: EmgOperationNode[];
  guessedOperationIds: Set<string>;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onDelete?: (id: string, reason: string) => void;
  deleteBusyId?: string | null;
  operationIssues?: Map<string, OperationTreeIssue[]>;
  bodies?: CadTopologyBody[];
  hiddenBodyIndices?: Set<number>;
  onToggleBodyVisibility?: (bodyIndex: number) => void;
  onIsolateBody?: (bodyIndex: number) => void;
  onContextMenu?: (operationId: string, event: React.MouseEvent) => void;
}) {
  const [filter, setFilter] = useState<
    "all" | "review" | "issues" | "without_guess"
  >("all");
  const [issueCode, setIssueCode] = useState("all");
  const listRef = useRef<HTMLUListElement | null>(null);
  const issueOperationCount = operations.filter(
    (operation) => (operationIssues.get(operation.id)?.length ?? 0) > 0,
  ).length;
  const issueCodes = Array.from(
    new Set(
      Array.from(operationIssues.values()).flatMap((issues) =>
        issues.map((issue) => issue.code),
      ),
    ),
  ).sort();
  const visibleOperations = operations.filter((operation) => {
    const guessed = guessedOperationIds.has(operation.id);
    if (filter === "review") return guessed;
    if (filter === "issues") {
      const issues = operationIssues.get(operation.id) ?? [];
      return (
        issues.length > 0 &&
        (issueCode === "all" || issues.some((issue) => issue.code === issueCode))
      );
    }
    if (filter === "without_guess") return !guessed;
    return true;
  });

  if (operations.length === 0) {
    return (
      <p className="p-3 text-xs text-zinc-400">Дерево построения пока пусто.</p>
    );
  }
  return (
    <>
      {bodies.length > 1 && onToggleBodyVisibility && (
        <section className="border-b border-white/10 p-2">
          <div className="mb-1 flex items-center justify-between text-[10px] font-medium uppercase tracking-wide text-zinc-400">
            <span>Тела / Компоненты ({bodies.length})</span>
            {hiddenBodyIndices && hiddenBodyIndices.size > 0 && onIsolateBody && (
              <button
                type="button"
                onClick={() => onIsolateBody(-1)}
                className="text-[10px] normal-case text-sky-300 hover:underline"
              >
                Показать все
              </button>
            )}
          </div>
          <ul className="space-y-1">
            {bodies.map((body) => {
              const hidden = hiddenBodyIndices?.has(body.body_index) ?? false;
              return (
                <li
                  key={body.body_index}
                  className="flex items-center justify-between gap-1 rounded bg-white/5 px-2 py-1 text-[11px]"
                >
                  <span className={hidden ? "text-zinc-500 line-through" : "text-zinc-200"}>
                    Тело #{body.body_index + 1}
                    <span className="ml-1.5 font-mono text-[9px] text-zinc-400">
                      {(body.volume_mm3 / 1000).toFixed(1)} см³
                    </span>
                  </span>
                  <span className="flex items-center gap-0.5">
                    <button
                      type="button"
                      title={hidden ? "Показать тело" : "Скрыть тело"}
                      onClick={() => onToggleBodyVisibility(body.body_index)}
                      className="rounded p-1 text-zinc-400 hover:bg-white/10 hover:text-zinc-100"
                    >
                      {hidden ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
                    </button>
                    {onIsolateBody && (
                      <button
                        type="button"
                        title="Изолировать это тело"
                        onClick={() => onIsolateBody(body.body_index)}
                        className="rounded p-1 text-zinc-400 hover:bg-white/10 hover:text-sky-200"
                      >
                        <Focus className="h-3 w-3" />
                      </button>
                    )}
                  </span>
                </li>
              );
            })}
          </ul>
        </section>
      )}
      <div
        className="flex flex-wrap gap-1 border-b border-white/10 p-2"
        aria-label="Фильтр дерева построения"
      >
        {([
          ["all", `Все ${operations.length}`],
          ["review", `Проверить ${guessedOperationIds.size}`],
          ["issues", `Ошибки ${issueOperationCount}`],
          [
            "without_guess",
            `Без предположений ${operations.length - guessedOperationIds.size}`,
          ],
        ] as const).map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={filter === value}
            onClick={() => setFilter(value)}
            className={`rounded px-2 py-1 text-[10px] transition-colors ${
              filter === value
                ? "bg-sky-500/20 text-sky-200"
                : "bg-white/5 text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
            }`}
          >
            {label}
          </button>
        ))}
        {filter === "issues" && issueCodes.length > 1 && (
          <select
            aria-label="Код ошибки операции"
            value={issueCode}
            onChange={(event) => setIssueCode(event.target.value)}
            className="min-w-0 rounded border border-red-500/20 bg-zinc-950 px-1.5 py-1 font-mono text-[10px] text-red-200 outline-none focus:border-red-400/60"
          >
            <option value="all">Все коды</option>
            {issueCodes.map((code) => (
              <option key={code} value={code}>
                {code}
              </option>
            ))}
          </select>
        )}
      </div>
      {visibleOperations.length === 0 ? (
        <p className="p-3 text-xs text-zinc-400">
          В этой категории операций нет.
        </p>
      ) : (
        <ul ref={listRef} className="divide-y divide-white/5">
          {visibleOperations.map((op, visibleIndex) => {
            const index = operations.findIndex((item) => item.id === op.id);
            const active = op.id === selectedId;
            const guessed = guessedOperationIds.has(op.id);
            const issues = operationIssues.get(op.id) ?? [];
            const summary = operationSummary(op);
            return (
              <li key={op.id} className="group relative">
                <div
                  role="button"
                  tabIndex={0}
                  data-operation-index={visibleIndex}
                  onClick={() => onSelect(op.id)}
                  onContextMenu={(event) => {
                    if (!onContextMenu) return;
                    event.preventDefault();
                    onSelect(op.id);
                    onContextMenu(op.id, event);
                  }}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      onSelect(op.id);
                      return;
                    }
                    const nextIndex =
                      event.key === "ArrowDown"
                        ? Math.min(
                            visibleIndex + 1,
                            visibleOperations.length - 1,
                          )
                        : event.key === "ArrowUp"
                          ? Math.max(visibleIndex - 1, 0)
                          : event.key === "Home"
                            ? 0
                            : event.key === "End"
                              ? visibleOperations.length - 1
                              : null;
                    if (nextIndex === null) return;
                    event.preventDefault();
                    onSelect(visibleOperations[nextIndex].id);
                    listRef.current
                      ?.querySelector<HTMLElement>(
                        `[data-operation-index="${nextIndex}"]`,
                      )
                      ?.focus();
                  }}
                  className={`flex w-full cursor-pointer items-center gap-2 px-3 py-2 text-left text-xs transition-colors ${
                    active
                      ? "bg-sky-500/15 text-sky-100"
                      : "text-zinc-300 hover:bg-white/5"
                  }`}
                >
                  <span className="w-4 shrink-0 text-center text-[10px] text-zinc-500">
                    {index + 1}
                  </span>
                  <span className="w-5 shrink-0 text-center text-sm">
                    {KIND_ICON[op.kind] ?? "•"}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium">
                      {kindLabel(op.kind)}
                    </span>
                    {summary && (
                      <span className="block truncate font-mono text-[10px] text-zinc-400">
                        {summary}
                      </span>
                    )}
                  </span>
                  {guessed && (
                    <span
                      title="Есть предположенные значения — требует проверки"
                      className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-400"
                    />
                  )}
                  {issues.length > 0 && (
                    <span
                      title={issues
                        .map((issue) => `${issue.code}: ${issue.message}`)
                        .join("\n")}
                      className="shrink-0 rounded bg-red-500/15 px-1 py-0.5 font-mono text-[9px] text-red-300"
                    >
                      {issues.length} пробл.
                    </span>
                  )}
                  {onDelete && (
                    <DeleteButton
                      op={op}
                      busy={deleteBusyId === op.id}
                      onConfirm={(reason) => onDelete(op.id, reason)}
                    />
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}
