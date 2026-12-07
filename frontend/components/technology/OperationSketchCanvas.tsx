"use client";

import { useState } from "react";
import clsx from "clsx";

export interface SketchMarker {
  id: string;
  kind: "datum" | "clamp" | "surface";
  label: string;
  x: number; // 0..1 normalized
  y: number; // 0..1 normalized
}

interface Props {
  operationLabel: string;
  initialMarkers?: SketchMarker[];
  onSave: (title: string, markers: SketchMarker[], svg: string) => Promise<void>;
}

export default function OperationSketchCanvas({
  operationLabel,
  initialMarkers = [],
  onSave,
}: Props) {
  const [markers, setMarkers] = useState<SketchMarker[]>(initialMarkers);
  const [tool, setTool] = useState<"datum" | "clamp" | "surface">("surface");
  const [title, setTitle] = useState(`Эскиз к оп. ${operationLabel}`);
  const [saving, setSaving] = useState(false);

  const handleCanvasClick = (e: React.MouseEvent<SVGSVGElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const x = Math.max(0.05, Math.min(0.95, (e.clientX - rect.left) / rect.width));
    const y = Math.max(0.08, Math.min(0.92, (e.clientY - rect.top) / rect.height));
    const nextIdx = markers.filter((m) => m.kind === tool).length + 1;
    const label =
      tool === "datum" ? `Б${nextIdx}` : tool === "clamp" ? `W${nextIdx}` : `${nextIdx}`;
    setMarkers((prev) => [
      ...prev,
      { id: `${Date.now()}-${Math.random()}`, kind: tool, label, x, y },
    ]);
  };

  const buildSvg = () => {
    const elems = markers
      .map((m) => {
        const cx = (m.x * 600).toFixed(1);
        const cy = (m.y * 260).toFixed(1);
        if (m.kind === "datum") {
          return `<g><polygon points="${cx},${Number(cy) - 10} ${Number(cx) - 9},${Number(cy) + 8} ${Number(cx) + 9},${Number(cy) + 8}" fill="#dc2626" /><text x="${cx}" y="${Number(cy) + 21}" font-size="11" text-anchor="middle" fill="#fca5a5">${m.label}</text></g>`;
        }
        if (m.kind === "clamp") {
          return `<g><line x1="${cx}" y1="${Number(cy) - 16}" x2="${cx}" y2="${cy}" stroke="#f59e0b" stroke-width="2.5"/><polygon points="${cx},${Number(cy) + 4} ${Number(cx) - 5},${Number(cy) - 4} ${Number(cx) + 5},${Number(cy) - 4}" fill="#f59e0b"/><text x="${cx}" y="${Number(cy) - 20}" font-size="11" text-anchor="middle" fill="#fcd34d">${m.label}</text></g>`;
        }
        return `<g><circle cx="${cx}" cy="${cy}" r="11" fill="#1d4ed8" stroke="#93c5fd" stroke-width="1.5"/><text x="${cx}" y="${Number(cy) + 4}" font-size="11" text-anchor="middle" fill="#fff">${m.label}</text></g>`;
      })
      .join("");
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 260"><rect width="600" height="260" fill="#18181b"/><rect x="140" y="65" width="320" height="130" fill="none" stroke="#71717a" stroke-width="2" stroke-dasharray="6 3"/>${elems}</svg>`;
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      await onSave(title, markers, buildSvg());
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <input
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          aria-label="Название эскиза КЭ"
          className="flex-1 min-w-[200px] bg-zinc-800 border border-white/10 text-white rounded px-3 py-1.5 text-xs"
        />
        <div className="flex flex-wrap gap-1.5">
          {(
            [
              ["surface", "① Поверхность", "bg-blue-600/25 border-blue-500 text-blue-200"],
              ["datum", "🔺 Опора (ГОСТ 21495)", "bg-red-600/25 border-red-500 text-red-200"],
              ["clamp", "⬇ Зажим W", "bg-amber-600/25 border-amber-500 text-amber-200"],
            ] as const
          ).map(([k, lbl, activeCls]) => (
            <button
              key={k}
              type="button"
              onClick={() => setTool(k)}
              className={clsx(
                "px-2.5 py-1 rounded border text-xs font-medium",
                tool === k ? activeCls : "bg-zinc-800 border-white/10 text-zinc-400",
              )}
            >
              {lbl}
            </button>
          ))}
          <button
            type="button"
            onClick={() => setMarkers([])}
            className="px-2.5 py-1 rounded bg-zinc-800 hover:bg-zinc-700 text-zinc-300 text-xs"
          >
            Очистить
          </button>
          <button
            type="button"
            onClick={handleSave}
            disabled={saving}
            className="px-3 py-1 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-medium disabled:opacity-50"
          >
            {saving ? "Сохранение..." : "Сохранить КЭ"}
          </button>
        </div>
      </div>

      <p className="text-[11px] text-zinc-400">
        Кликните по полю эскиза, чтобы расставить обрабатываемые поверхности ①②③, опоры базирования 🔺 и силы зажима W (сохраняется в Карту эскизов PDF).
      </p>

      <div className="border border-white/10 rounded-lg overflow-hidden bg-zinc-950">
        <svg
          viewBox="0 0 600 260"
          onClick={handleCanvasClick}
          className="w-full h-56 cursor-crosshair select-none"
        >
          {/* Reference grid */}
          <defs>
            <pattern id="keGrid" width="20" height="20" patternUnits="userSpaceOnUse">
              <path d="M 20 0 L 0 0 0 20" fill="none" stroke="#27272a" strokeWidth="0.6" />
            </pattern>
          </defs>
          <rect width="600" height="260" fill="url(#keGrid)" />
          {/* Schematic workpiece contour */}
          <rect
            x="140"
            y="65"
            width="320"
            height="130"
            fill="none"
            stroke="#71717a"
            strokeWidth="2"
            strokeDasharray="6 3"
          />
          <line x1="110" y1="130" x2="490" y2="130" stroke="#52525b" strokeWidth="1" strokeDasharray="12 4 2 4" />
          {markers.map((m) => {
            const cx = m.x * 600;
            const cy = m.y * 260;
            if (m.kind === "datum") {
              return (
                <g key={m.id}>
                  <polygon
                    points={`${cx},${cy - 10} ${cx - 9},${cy + 8} ${cx + 9},${cy + 8}`}
                    fill="#dc2626"
                  />
                  <text x={cx} y={cy + 21} fontSize="11" textAnchor="middle" fill="#fca5a5">
                    {m.label}
                  </text>
                </g>
              );
            }
            if (m.kind === "clamp") {
              return (
                <g key={m.id}>
                  <line x1={cx} y1={cy - 18} x2={cx} y2={cy} stroke="#f59e0b" strokeWidth="2.5" />
                  <polygon points={`${cx},${cy + 4} ${cx - 5},${cy - 4} ${cx + 5},${cy - 4}`} fill="#f59e0b" />
                  <text x={cx} y={cy - 22} fontSize="11" textAnchor="middle" fill="#fcd34d">
                    {m.label}
                  </text>
                </g>
              );
            }
            return (
              <g key={m.id}>
                <circle cx={cx} cy={cy} r="11" fill="#1d4ed8" stroke="#93c5fd" strokeWidth="1.5" />
                <text x={cx} y={cy + 4} fontSize="11" textAnchor="middle" fill="#fff">
                  {m.label}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
    </div>
  );
}
