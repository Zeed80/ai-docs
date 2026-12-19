"use client";

export type SketchTool = "select" | "line" | "rectangle" | "circle" | "arc";
export type SketchTargetKind = "boss" | "pocket" | "rib";

const TOOLS: { id: SketchTool; icon: string; label: string; key: string }[] = [
  { id: "select", icon: "⛶", label: "Выбор", key: "V" },
  { id: "line", icon: "╱", label: "Линия", key: "L" },
  { id: "rectangle", icon: "▭", label: "Прямоугольник", key: "R" },
  { id: "circle", icon: "○", label: "Окружность", key: "C" },
  { id: "arc", icon: "◜", label: "Дуга", key: "A" },
];

/** Drawing-tool picker for SketchCanvas with keyboard shortcut hints,
 * snap toggle, fit-to-view, and optional target feature selector. */
export default function SketchToolbar({
  active,
  onChange,
  snapEnabled = true,
  onToggleSnap,
  onFitView,
  targetKind,
  onTargetKindChange,
}: {
  active: SketchTool;
  onChange: (tool: SketchTool) => void;
  snapEnabled?: boolean;
  onToggleSnap?: () => void;
  onFitView?: () => void;
  targetKind?: SketchTargetKind;
  onTargetKindChange?: (kind: SketchTargetKind) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1 border-b border-white/10 bg-zinc-950 px-2 py-1.5">
      {TOOLS.map((tool) => (
        <button
          key={tool.id}
          type="button"
          onClick={() => onChange(tool.id)}
          title={`${tool.label} (${tool.key})`}
          className={`flex items-center gap-1.5 rounded px-2.5 py-1 text-[11px] ${
            active === tool.id
              ? "bg-sky-500/20 text-sky-200"
              : "text-zinc-300 hover:bg-white/5"
          }`}
        >
          <span className="text-sm leading-none">{tool.icon}</span>
          <span>{tool.label}</span>
          <span className="text-[9px] text-zinc-500">{tool.key}</span>
        </button>
      ))}
      <span className="mx-1 h-4 w-px bg-white/10" />
      {onToggleSnap && (
        <button
          type="button"
          onClick={onToggleSnap}
          title="Привязка к сетке и точкам (Alt — временно отключить)"
          className={`rounded px-2 py-1 text-[11px] ${
            snapEnabled
              ? "bg-emerald-500/15 text-emerald-200"
              : "text-zinc-400 hover:bg-white/5"
          }`}
        >
          Привязка: {snapEnabled ? "ВКЛ" : "ВЫКЛ"}
        </button>
      )}
      {onFitView && (
        <button
          type="button"
          onClick={onFitView}
          title="Вписать эскиз в экран (F)"
          className="rounded px-2 py-1 text-[11px] text-zinc-300 hover:bg-white/5"
        >
          ⊡ Вписать (F)
        </button>
      )}
      {targetKind && onTargetKindChange && (
        <label className="ml-auto flex items-center gap-1.5 text-[11px] text-zinc-400">
          Операция:
          <select
            value={targetKind}
            onChange={(e) => onTargetKindChange(e.target.value as SketchTargetKind)}
            className="rounded border border-white/10 bg-zinc-900 px-1.5 py-0.5 text-[11px] text-zinc-200"
          >
            <option value="boss">Выдавить (Бобышка)</option>
            <option value="pocket">Вырезать (Карман)</option>
            <option value="rib">Ребро жёсткости</option>
          </select>
        </label>
      )}
    </div>
  );
}
