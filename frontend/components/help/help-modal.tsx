"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import clsx from "clsx";
import {
  ArrowRight,
  BookOpen,
  Check,
  Compass,
  Copy,
  ExternalLink,
  HelpCircle,
  Keyboard,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import { useAgentName } from "@/lib/agent-name";
import { useHelp, type HelpModalTab } from "@/components/help/help-context";
import {
  getContextualHelp,
  getHelpArticle,
  HELP_ARTICLES,
  HELP_ROLE_FILTERS,
  resolveAgentName,
  searchHelpArticles,
  SHORTCUT_GROUPS,
  type HelpArticle,
  type HelpRoleFilter,
} from "@/lib/help-catalog";

function CopyPromptButton({ prompt }: { prompt: string }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(prompt);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard API unavailable in restricted context.
    }
  }

  return (
    <button
      type="button"
      onClick={handleCopy}
      aria-label="Скопировать пример запроса"
      className="inline-flex shrink-0 items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2 py-1 text-[11px] font-medium text-slate-200 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white transition-colors"
    >
      {copied ? (
        <>
          <Check className="h-3 w-3 text-emerald-400" aria-hidden="true" />
          <span>Скопировано</span>
        </>
      ) : (
        <>
          <Copy className="h-3 w-3" aria-hidden="true" />
          <span>Копировать</span>
        </>
      )}
    </button>
  );
}

function AvailabilityBadge({ article }: { article: HelpArticle }) {
  const tone =
    article.availability === "core"
      ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
      : article.availability === "gpu"
        ? "border-sky-500/35 bg-sky-500/10 text-sky-300"
        : "border-amber-500/35 bg-amber-500/10 text-amber-300";
  const label =
    article.availability === "core"
      ? "Из коробки"
      : article.availability === "gpu"
        ? "Локальный GPU"
        : "Опционально";
  return (
    <span
      className={clsx(
        "inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-medium",
        tone,
      )}
      title={article.availabilityNote}
    >
      {label}
    </span>
  );
}

export function HelpTopButton({
  collapsed = false,
  compact = false,
  className,
}: {
  collapsed?: boolean;
  compact?: boolean;
  className?: string;
}) {
  const { open, openContextualHelp } = useHelp();

  return (
    <button
      type="button"
      onClick={openContextualHelp}
      aria-label="Справка и подсказки"
      aria-expanded={open}
      aria-haspopup="dialog"
      title="Справка и подсказки по текущему разделу (?)"
      className={clsx(
        "flex shrink-0 items-center justify-center rounded-lg border transition-colors",
        compact
          ? "h-9 w-9 border-transparent text-slate-300 hover:bg-slate-800 hover:text-white"
          : collapsed
            ? "h-7 w-7 border-slate-800/90 bg-slate-900/80 text-slate-300 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white"
            : "h-7 w-7 border-slate-800/90 bg-slate-900/80 text-slate-300 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white",
        open && "border-sky-400/70 bg-sky-500/20 text-sky-200",
        className,
      )}
    >
      <HelpCircle
        className={compact ? "h-4 w-4" : "h-3.5 w-3.5"}
        aria-hidden="true"
      />
    </button>
  );
}

export function HelpModal() {
  const pathname = usePathname();
  const router = useRouter();
  const agentName = useAgentName();
  const { open, tab, articleId, closeHelp, setTab, setArticleId } = useHelp();
  const [query, setQuery] = useState("");
  const [roleFilter, setRoleFilter] = useState<HelpRoleFilter>("all");
  const searchInputRef = useRef<HTMLInputElement>(null);

  const contextHelp = useMemo(() => getContextualHelp(pathname), [pathname]);

  const filteredArticles = useMemo(
    () => searchHelpArticles(query, roleFilter, agentName),
    [query, roleFilter, agentName],
  );

  const selectedArticle = useMemo(() => {
    const byId = getHelpArticle(articleId);
    if (byId && filteredArticles.some((a) => a.id === byId.id)) {
      return byId;
    }
    return filteredArticles[0] ?? HELP_ARTICLES[0];
  }, [articleId, filteredArticles]);

  useEffect(() => {
    if (open && tab === "catalog") {
      setTimeout(() => searchInputRef.current?.focus(), 40);
    }
  }, [open, tab]);

  if (!open || typeof document === "undefined") {
    return null;
  }

  function navigateTo(href: string) {
    closeHelp();
    router.push(href);
  }

  const tabs: { id: HelpModalTab; label: string; icon: typeof Compass }[] = [
    { id: "context", label: "Этот экран", icon: Compass },
    { id: "catalog", label: "Все возможности", icon: BookOpen },
    { id: "shortcuts", label: "Клавиши", icon: Keyboard },
  ];

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-3 sm:p-6 backdrop-blur-[2px]"
      onClick={closeHelp}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Справка и возможности системы"
        onClick={(e) => e.stopPropagation()}
        className="flex max-h-[min(86dvh,760px)] w-full max-w-4xl flex-col overflow-hidden rounded-2xl border border-slate-700/90 bg-[var(--shell-popover)] text-slate-100 shadow-2xl ring-1 ring-black/40"
      >
        {/* Header */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-slate-800/90 px-4 py-3 sm:px-5">
          <div className="flex min-w-0 items-center gap-2.5">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-sky-500/15 text-sky-300 ring-1 ring-inset ring-sky-400/30">
              <HelpCircle className="h-4 w-4" aria-hidden="true" />
            </div>
            <div className="min-w-0">
              <h2 className="font-display truncate text-sm font-bold text-slate-100 sm:text-base">
                Справка и возможности AI-DOCS
              </h2>
              <p className="truncate text-[11px] text-slate-400">
                Нажмите <kbd className="rounded border border-slate-700 bg-slate-800 px-1 py-0.5 font-mono text-[10px] text-slate-200">?</kbd> в любом разделе для контекстной подсказки
              </p>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <Link
              href="/help"
              onClick={closeHelp}
              className="hidden sm:inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white transition-colors"
            >
              <span>Полный справочник</span>
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </Link>
            <button
              type="button"
              onClick={closeHelp}
              aria-label="Закрыть справку"
              className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* Tabs */}
        <div
          role="tablist"
          aria-label="Разделы справки"
          className="flex shrink-0 items-center gap-1 border-b border-slate-800/80 px-4 py-2 sm:px-5"
        >
          {tabs.map((item) => {
            const Icon = item.icon;
            const active = tab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setTab(item.id)}
                className={clsx(
                  "inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors",
                  active
                    ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                    : "text-slate-300 hover:bg-slate-800 hover:text-white",
                )}
              >
                <Icon className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{item.label}</span>
              </button>
            );
          })}
        </div>

        {/* Body */}
        <div className="shell-scroll min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
          {tab === "context" && (
            <div className="space-y-5">
              <div className="rounded-xl border border-slate-700/80 bg-slate-900/70 p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <span className="text-[11px] font-semibold uppercase tracking-wider text-sky-300">
                      Текущий раздел · {pathname || "/"}
                    </span>
                    <h3 className="mt-1 font-display text-base font-bold text-slate-100">
                      {resolveAgentName(contextHelp.title, agentName)}
                    </h3>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      setArticleId(contextHelp.articleId);
                      setTab("catalog");
                    }}
                    className="inline-flex items-center gap-1 rounded-lg bg-sky-700 px-3 py-1.5 text-xs font-medium text-white hover:bg-sky-600 transition-colors"
                  >
                    <span>Подробное руководство</span>
                    <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                  </button>
                </div>
                <p className="mt-2 text-sm leading-relaxed text-slate-300">
                  {resolveAgentName(contextHelp.summary, agentName)}
                </p>
              </div>

              {/* Practical tips */}
              <div className="space-y-2.5">
                <h4 className="font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                  Что можно сделать на этом экране
                </h4>
                <ul className="space-y-2">
                  {contextHelp.tips.map((tip, idx) => (
                    <li
                      key={idx}
                      className="flex items-start gap-2.5 rounded-lg border border-slate-800/90 bg-slate-900/50 px-3.5 py-2.5 text-xs leading-relaxed text-slate-200"
                    >
                      <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-sky-500/15 font-mono text-[10px] font-bold text-sky-300">
                        {idx + 1}
                      </span>
                      <span>{resolveAgentName(tip, agentName)}</span>
                    </li>
                  ))}
                </ul>
              </div>

              {/* Example agent prompts */}
              {contextHelp.agentPrompts.length > 0 && (
                <div className="space-y-2.5">
                  <h4 className="flex items-center gap-1.5 font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                    <Sparkles className="h-3.5 w-3.5 text-sky-300" aria-hidden="true" />
                    <span>Что можно попросить у {agentName}</span>
                  </h4>
                  <div className="grid gap-2 sm:grid-cols-2">
                    {contextHelp.agentPrompts.map((ex, idx) => (
                      <div
                        key={idx}
                        className="flex flex-col justify-between gap-2 rounded-xl border border-slate-800 bg-slate-900/70 p-3"
                      >
                        <div>
                          <p className="text-xs font-semibold text-slate-100">
                            {ex.label}
                          </p>
                          <p className="mt-1 text-xs leading-relaxed text-slate-300">
                            «{resolveAgentName(ex.prompt, agentName)}»
                          </p>
                        </div>
                        <div className="flex justify-end">
                          <CopyPromptButton
                            prompt={resolveAgentName(ex.prompt, agentName)}
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Contextual shortcuts */}
              {contextHelp.shortcuts && contextHelp.shortcuts.length > 0 && (
                <div className="space-y-2">
                  <h4 className="font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                    Клавиши на этом экране
                  </h4>
                  <div className="flex flex-wrap gap-2">
                    {contextHelp.shortcuts.map((s) => (
                      <div
                        key={s.keys}
                        className="inline-flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/70 px-2.5 py-1.5 text-xs"
                      >
                        <kbd className="rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-slate-100">
                          {s.keys}
                        </kbd>
                        <span className="text-slate-300">{s.label}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          {tab === "catalog" && (
            <div className="space-y-4">
              {/* Search + role filter */}
              <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                <div className="relative flex-1">
                  <Search
                    className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
                    aria-hidden="true"
                  />
                  <input
                    ref={searchInputRef}
                    type="search"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="Поиск по возможностям: счета, 1С, CAD, LoRA, Strata, почта…"
                    aria-label="Поиск по справке"
                    className="w-full rounded-lg border border-slate-700 bg-slate-900 py-2 pl-9 pr-3 text-xs text-slate-100 placeholder-slate-400 outline-none focus:border-sky-500"
                  />
                </div>
                <div className="flex flex-wrap gap-1">
                  {HELP_ROLE_FILTERS.map((rf) => (
                    <button
                      key={rf.id}
                      type="button"
                      onClick={() => setRoleFilter(rf.id)}
                      className={clsx(
                        "rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition-colors",
                        roleFilter === rf.id
                          ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                          : "border-slate-700 bg-slate-900 text-slate-300 hover:bg-slate-800",
                      )}
                    >
                      {rf.label}
                    </button>
                  ))}
                </div>
              </div>

              {filteredArticles.length === 0 ? (
                <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-8 text-center">
                  <p className="text-sm font-medium text-slate-200">
                    Ничего не найдено по запросу «{query}»
                  </p>
                  <button
                    type="button"
                    onClick={() => {
                      setQuery("");
                      setRoleFilter("all");
                    }}
                    className="mt-2 text-xs text-sky-300 hover:text-sky-200"
                  >
                    Сбросить фильтры
                  </button>
                </div>
              ) : (
                <div className="grid gap-4 md:grid-cols-[240px_1fr]">
                  {/* Article list */}
                  <div className="space-y-1">
                    {filteredArticles.map((art) => {
                      const active = selectedArticle?.id === art.id;
                      return (
                        <button
                          key={art.id}
                          type="button"
                          onClick={() => setArticleId(art.id)}
                          className={clsx(
                            "w-full rounded-lg border px-3 py-2 text-left transition-colors",
                            active
                              ? "border-sky-400/60 bg-sky-500/15 text-slate-100"
                              : "border-transparent bg-slate-900/40 text-slate-300 hover:border-slate-700 hover:bg-slate-800/70",
                          )}
                        >
                          <p className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                            {art.category}
                          </p>
                          <p className="mt-0.5 text-xs font-medium leading-snug">
                            {art.shortTitle}
                          </p>
                        </button>
                      );
                    })}
                  </div>

                  {/* Selected article details */}
                  {selectedArticle && (
                    <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/60 p-4">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-[11px] font-semibold uppercase tracking-wider text-sky-300">
                              {selectedArticle.category}
                            </span>
                            <AvailabilityBadge article={selectedArticle} />
                          </div>
                          <h3 className="mt-1 font-display text-base font-bold text-slate-100">
                            {resolveAgentName(selectedArticle.title, agentName)}
                          </h3>
                        </div>
                        <button
                          type="button"
                          onClick={() => navigateTo(selectedArticle.primaryHref)}
                          className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-sky-700 px-3 py-1.5 text-xs font-medium text-white hover:bg-sky-600 transition-colors"
                        >
                          <span>{selectedArticle.primaryHrefLabel}</span>
                          <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                        </button>
                      </div>

                      <p className="text-xs leading-relaxed text-slate-300">
                        {resolveAgentName(selectedArticle.summary, agentName)}
                      </p>

                      <p className="text-[11px] text-slate-400">
                        Условие работы: {selectedArticle.availabilityNote}
                      </p>

                      <div className="space-y-1.5">
                        <h4 className="font-display text-[11px] font-semibold uppercase tracking-wider text-slate-300">
                          Ключевые возможности
                        </h4>
                        <ul className="space-y-1.5">
                          {selectedArticle.highlights.map((h, i) => (
                            <li
                              key={i}
                              className="flex items-start gap-2 text-xs leading-relaxed text-slate-200"
                            >
                              <span
                                aria-hidden="true"
                                className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-sky-400"
                              />
                              <span>{resolveAgentName(h, agentName)}</span>
                            </li>
                          ))}
                        </ul>
                      </div>

                      {selectedArticle.agentPrompts.length > 0 && (
                        <div className="space-y-2 border-t border-slate-800 pt-3">
                          <h4 className="font-display text-[11px] font-semibold uppercase tracking-wider text-slate-300">
                            Примеры запросов для {agentName}
                          </h4>
                          <div className="space-y-2">
                            {selectedArticle.agentPrompts.map((p, i) => (
                              <div
                                key={i}
                                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/90 px-3 py-2"
                              >
                                <span className="text-xs text-slate-200">
                                  «{resolveAgentName(p.prompt, agentName)}»
                                </span>
                                <CopyPromptButton
                                  prompt={resolveAgentName(p.prompt, agentName)}
                                />
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {tab === "shortcuts" && (
            <div className="grid gap-4 md:grid-cols-2">
              {SHORTCUT_GROUPS.map((group) => (
                <div
                  key={group.id}
                  className={clsx(
                    "rounded-xl border border-slate-800 bg-slate-900/60 p-4",
                    group.id === "review" && "md:col-span-2",
                  )}
                >
                  <h3 className="font-display text-xs font-semibold uppercase tracking-wider text-sky-300">
                    {group.title}
                  </h3>
                  <ul className="mt-3 grid gap-2 sm:grid-cols-2">
                    {group.items.map((item) => (
                      <li
                        key={item.keys}
                        className="flex items-center justify-between gap-3 rounded-lg border border-slate-800/80 bg-slate-900/70 px-3 py-2 text-xs"
                      >
                        <span className="text-slate-200">{item.description}</span>
                        <kbd className="shrink-0 rounded border border-slate-700 bg-slate-800 px-2 py-0.5 font-mono text-[11px] font-semibold text-slate-100">
                          {item.keys}
                        </kbd>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-t border-slate-800/90 px-4 py-2.5 text-xs text-slate-400 sm:px-5">
          <span>
            Подсказки разделов также доступны по иконкам{" "}
            <HelpCircle className="inline h-3.5 w-3.5 text-sky-300" aria-hidden="true" />{" "}
            возле заголовков
          </span>
          <Link
            href="/help"
            onClick={closeHelp}
            className="inline-flex items-center gap-1 font-medium text-sky-300 hover:text-sky-200 transition-colors"
          >
            <span>Открыть Справочный центр (/help)</span>
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </Link>
        </div>
      </div>
    </div>,
    document.body,
  );
}
