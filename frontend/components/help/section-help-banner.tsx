"use client";

import { useEffect, useState } from "react";
import { ArrowRight, ChevronDown, HelpCircle, X } from "lucide-react";
import { useHelp } from "@/components/help/help-context";

export interface SectionHelpBannerProps {
  sectionKey: string;
  title: string;
  summary: string;
  tips: string[];
  articleId?: string;
  defaultCollapsed?: boolean;
  className?: string;
}

export function SectionHelpBanner({
  sectionKey,
  title,
  summary,
  tips,
  articleId,
  defaultCollapsed = false,
  className = "",
}: SectionHelpBannerProps) {
  const { openHelp } = useHelp();
  const storageKey = `help_hint_hidden:${sectionKey}`;
  const [collapsed, setCollapsed] = useState(defaultCollapsed);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(storageKey);
      if (stored === "1") setCollapsed(true);
      else if (stored === "0") setCollapsed(false);
    } catch {
      // Ignore storage errors in restricted browsing modes.
    }
  }, [storageKey]);

  function toggleCollapsed(next: boolean) {
    setCollapsed(next);
    try {
      localStorage.setItem(storageKey, next ? "1" : "0");
    } catch {
      // Ignore storage errors.
    }
  }

  if (collapsed) {
    return (
      <div className={`flex items-center justify-end ${className}`}>
        <button
          type="button"
          onClick={() => toggleCollapsed(false)}
          className="inline-flex items-center gap-1.5 rounded-full border border-slate-700/80 bg-slate-900/70 px-3 py-1 text-[11px] font-medium text-slate-300 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white transition-colors"
        >
          <HelpCircle className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
          <span>Подсказка раздела</span>
          <ChevronDown className="h-3 w-3" aria-hidden="true" />
        </button>
      </div>
    );
  }

  return (
    <section
      aria-label={title}
      className={`rounded-xl border border-sky-500/25 bg-slate-900/75 p-3.5 sm:p-4 ${className}`}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-2.5">
          <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-400/30">
            <HelpCircle className="h-4 w-4" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <h2 className="font-display text-sm font-semibold text-slate-100">
              {title}
            </h2>
            <p className="mt-0.5 text-xs leading-relaxed text-slate-300">
              {summary}
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => toggleCollapsed(true)}
          aria-label="Свернуть подсказку раздела"
          title="Свернуть подсказку"
          className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>

      {tips.length > 0 && (
        <div className="mt-3 grid gap-2 sm:grid-cols-3">
          {tips.map((tip, idx) => (
            <div
              key={idx}
              className="rounded-lg border border-slate-800/90 bg-slate-900/80 px-3 py-2 text-xs leading-snug text-slate-300"
            >
              {tip}
            </div>
          ))}
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 pt-2.5 text-xs">
        <span className="text-slate-400">
          В любой точке программы нажмите{" "}
          <kbd className="rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-200">
            ?
          </kbd>{" "}
          или{" "}
          <kbd className="rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-200">
            Ctrl+K
          </kbd>
        </span>
        <button
          type="button"
          onClick={() =>
            openHelp(
              articleId
                ? { tab: "catalog", articleId }
                : { tab: "catalog" },
            )
          }
          className="inline-flex items-center gap-1 font-medium text-sky-300 hover:text-sky-200 transition-colors"
        >
          <span>Открыть полную справку</span>
          <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
    </section>
  );
}
