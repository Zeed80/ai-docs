"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import clsx from "clsx";
import { ArrowRight, HelpCircle, X } from "lucide-react";
import { useHelp } from "@/components/help/help-context";

export interface HelpTooltipProps {
  title: string;
  description: string;
  bullets?: string[];
  shortcut?: string;
  articleId?: string;
  label?: string;
  compact?: boolean;
  className?: string;
}

interface PopoverCoords {
  top: number;
  left: number;
  width: number;
}

export function HelpTooltip({
  title,
  description,
  bullets,
  shortcut,
  articleId,
  label,
  compact = false,
  className,
}: HelpTooltipProps) {
  const { openHelp } = useHelp();
  const [open, setOpen] = useState(false);
  const [coords, setCoords] = useState<PopoverCoords>({
    top: 48,
    left: 12,
    width: 304,
  });
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);

  const computeCoords = useCallback(() => {
    const el = triggerRef.current;
    if (!el || typeof window === "undefined") return;
    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const width = Math.min(320, Math.max(240, vw - margin * 2));
    const estHeight = 220;

    let left = rect.left;
    if (left + width > vw - margin) {
      left = rect.right - width;
    }
    left = Math.max(margin, Math.min(left, vw - width - margin));

    let top = rect.bottom + 8;
    if (top + estHeight > vh - margin && rect.top - estHeight - 8 > margin) {
      top = Math.max(margin, rect.top - estHeight - 8);
    } else {
      top = Math.max(margin, Math.min(top, vh - 120));
    }

    setCoords({ top, left, width });
  }, []);

  useEffect(() => {
    if (!open) return;
    computeCoords();
    function onDocMouseDown(e: MouseEvent) {
      const target = e.target as Node | null;
      if (
        popoverRef.current?.contains(target) ||
        triggerRef.current?.contains(target)
      ) {
        return;
      }
      setOpen(false);
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    }
    window.addEventListener("resize", computeCoords);
    window.addEventListener("scroll", computeCoords, true);
    document.addEventListener("mousedown", onDocMouseDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("resize", computeCoords);
      window.removeEventListener("scroll", computeCoords, true);
      document.removeEventListener("mousedown", onDocMouseDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, computeCoords]);

  const ariaLabel = label ?? `Подсказка: ${title}`;

  return (
    <span className={clsx("inline-flex items-center align-middle", className)}>
      <button
        ref={triggerRef}
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          setOpen((v) => !v);
        }}
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-haspopup="dialog"
        title={ariaLabel}
        className={clsx(
          "inline-flex items-center justify-center rounded-full border transition-colors focus:outline-none focus:ring-2 focus:ring-sky-500/60",
          compact ? "h-5 w-5" : "h-6 w-6",
          open
            ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
            : "border-slate-700/90 bg-slate-900/80 text-slate-300 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white",
        )}
      >
        <HelpCircle
          className={compact ? "h-3 w-3" : "h-3.5 w-3.5"}
          aria-hidden="true"
        />
      </button>

      {open &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={popoverRef}
            role="dialog"
            aria-label={`Подсказка: ${title}`}
            style={{
              position: "fixed",
              top: coords.top,
              left: coords.left,
              width: coords.width,
              maxWidth: "calc(100vw - 24px)",
            }}
            className="z-50 rounded-xl border border-slate-700/90 bg-[var(--shell-popover)] p-3.5 text-left text-slate-100 shadow-2xl ring-1 ring-black/40"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <p className="font-display text-xs font-bold text-slate-100 leading-snug">
                  {title}
                </p>
                {shortcut && (
                  <kbd className="mt-1 inline-block rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-200">
                    {shortcut}
                  </kbd>
                )}
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Закрыть подсказку"
                className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
              </button>
            </div>

            <p className="mt-2 text-xs leading-relaxed text-slate-300">
              {description}
            </p>

            {bullets && bullets.length > 0 && (
              <ul className="mt-2 space-y-1 border-t border-slate-800/90 pt-2">
                {bullets.map((item, idx) => (
                  <li
                    key={idx}
                    className="flex items-start gap-1.5 text-[11px] leading-snug text-slate-300"
                  >
                    <span
                      aria-hidden="true"
                      className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-sky-400"
                    />
                    <span>{item}</span>
                  </li>
                ))}
              </ul>
            )}

            {articleId && (
              <div className="mt-2.5 border-t border-slate-800/90 pt-2">
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    openHelp({ tab: "catalog", articleId });
                  }}
                  className="inline-flex items-center gap-1 text-[11px] font-medium text-sky-300 hover:text-sky-200 transition-colors"
                >
                  <span>Подробнее в справке</span>
                  <ArrowRight className="h-3 w-3" aria-hidden="true" />
                </button>
              </div>
            )}
          </div>,
          document.body,
        )}
    </span>
  );
}
