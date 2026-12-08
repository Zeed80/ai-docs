"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import clsx from "clsx";
import {
  ArrowRight,
  BookOpen,
  Check,
  Copy,
  HelpCircle,
  Keyboard,
  Search,
  Sparkles,
} from "lucide-react";
import { useAgentName } from "@/lib/agent-name";
import {
  HELP_ARTICLES,
  HELP_FAQ,
  HELP_ROLE_FILTERS,
  resolveAgentName,
  searchHelpArticles,
  SHORTCUT_GROUPS,
  type HelpArticle,
  type HelpRoleFilter,
} from "@/lib/help-catalog";

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);

  async function onCopy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard unavailable.
    }
  }

  return (
    <button
      type="button"
      onClick={onCopy}
      className="inline-flex shrink-0 items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2.5 py-1 text-[11px] font-medium text-slate-200 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white transition-colors"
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

function StatusPill({ article }: { article: HelpArticle }) {
  const tone =
    article.availability === "core"
      ? "border-emerald-500/35 bg-emerald-500/10 text-emerald-300"
      : article.availability === "gpu"
        ? "border-sky-500/35 bg-sky-500/10 text-sky-300"
        : "border-amber-500/35 bg-amber-500/10 text-amber-300";
  const label =
    article.availability === "core"
      ? "Работает из коробки"
      : article.availability === "gpu"
        ? "Локальный GPU"
        : "Опциональный модуль";

  return (
    <span
      className={clsx(
        "inline-flex items-center rounded-full border px-2.5 py-0.5 text-[11px] font-medium",
        tone,
      )}
    >
      {label}
    </span>
  );
}

export default function HelpCenterPage() {
  const agentName = useAgentName();
  const [query, setQuery] = useState("");
  const [roleFilter, setRoleFilter] = useState<HelpRoleFilter>("all");

  const articles = useMemo(
    () => searchHelpArticles(query, roleFilter, agentName),
    [query, roleFilter, agentName],
  );

  return (
    <div className="mx-auto w-full max-w-6xl space-y-6 px-4 py-6 sm:px-6">
      {/* Hero */}
      <header className="rounded-2xl border border-slate-800 bg-slate-900/75 p-5 sm:p-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 max-w-3xl">
            <div className="inline-flex items-center gap-2 rounded-full border border-sky-500/30 bg-sky-500/10 px-3 py-1 text-xs font-medium text-sky-300">
              <BookOpen className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Справочный центр AI-DOCS</span>
            </div>
            <h1 className="mt-3 font-display text-2xl font-bold text-slate-100 sm:text-3xl">
              Руководство по всем возможностям платформы
            </h1>
            <p className="mt-2 text-sm leading-relaxed text-slate-300">
              Здесь собраны проверенные в работе сценарии: обработка счетов и экспорт в 1С,
              общение с ИИ-сотрудником {agentName}, веб-поиск со сносками и браузер, 2D/3D CAD-оцифровка,
              техпроцессы ГОСТ ЕСТД, поиск инструмента по фото, Студия LoRA и управление моделями Strata/Ollama.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs text-slate-300">
            <span className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2">
              Быстрая подсказка экрана:{" "}
              <kbd className="ml-1 rounded border border-slate-600 bg-slate-800 px-1.5 py-0.5 font-mono text-slate-100">
                ?
              </kbd>
            </span>
            <span className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2">
              Команды и поиск:{" "}
              <kbd className="ml-1 rounded border border-slate-600 bg-slate-800 px-1.5 py-0.5 font-mono text-slate-100">
                Ctrl+K
              </kbd>
            </span>
          </div>
        </div>

        {/* Search & role filter */}
        <div className="mt-5 flex flex-col gap-3 md:flex-row md:items-center">
          <div className="relative flex-1">
            <Search
              className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400"
              aria-hidden="true"
            />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Найти возможность: счета, 1С, CAD, ЕСТД, поиск по фото, OAuth2, Strata…"
              aria-label="Поиск по справочному центру"
              className="w-full rounded-xl border border-slate-700 bg-slate-950/70 py-2.5 pl-10 pr-4 text-sm text-slate-100 placeholder-slate-400 outline-none focus:border-sky-500"
            />
          </div>
          <div className="flex flex-wrap gap-1.5">
            {HELP_ROLE_FILTERS.map((rf) => (
              <button
                key={rf.id}
                type="button"
                onClick={() => setRoleFilter(rf.id)}
                className={clsx(
                  "rounded-lg border px-3 py-2 text-xs font-medium transition-colors",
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
      </header>

      {/* Quick TOC pills */}
      <nav
        aria-label="Оглавление возможностей"
        className="flex flex-wrap gap-2"
      >
        {HELP_ARTICLES.map((art) => (
          <a
            key={art.id}
            href={`#help-${art.id}`}
            className="rounded-lg border border-slate-800 bg-slate-900/70 px-3 py-1.5 text-xs font-medium text-slate-300 hover:border-sky-500/50 hover:bg-slate-800 hover:text-white transition-colors"
          >
            {art.shortTitle}
          </a>
        ))}
        <a
          href="#help-shortcuts"
          className="rounded-lg border border-slate-800 bg-slate-900/70 px-3 py-1.5 text-xs font-medium text-sky-300 hover:border-sky-500/50 hover:bg-slate-800 transition-colors"
        >
          Горячие клавиши
        </a>
        <a
          href="#help-faq"
          className="rounded-lg border border-slate-800 bg-slate-900/70 px-3 py-1.5 text-xs font-medium text-sky-300 hover:border-sky-500/50 hover:bg-slate-800 transition-colors"
        >
          Частые вопросы (FAQ)
        </a>
      </nav>

      {/* Articles grid */}
      {articles.length === 0 ? (
        <div className="rounded-2xl border border-slate-800 bg-slate-900/60 p-10 text-center">
          <p className="text-base font-medium text-slate-200">
            По запросу «{query}» ничего не найдено
          </p>
          <button
            type="button"
            onClick={() => {
              setQuery("");
              setRoleFilter("all");
            }}
            className="mt-3 rounded-lg bg-sky-700 px-4 py-2 text-xs font-medium text-white hover:bg-sky-600 transition-colors"
          >
            Показать все разделы
          </button>
        </div>
      ) : (
        <div className="space-y-5">
          {articles.map((article) => (
            <article
              key={article.id}
              id={`help-${article.id}`}
              className="scroll-mt-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 sm:p-6"
            >
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-xs font-semibold uppercase tracking-wider text-sky-300">
                      {article.category}
                    </span>
                    <StatusPill article={article} />
                  </div>
                  <h2 className="mt-1.5 font-display text-lg font-bold text-slate-100 sm:text-xl">
                    {resolveAgentName(article.title, agentName)}
                  </h2>
                  <p className="mt-1.5 text-sm leading-relaxed text-slate-300">
                    {resolveAgentName(article.summary, agentName)}
                  </p>
                  <p className="mt-1 text-xs text-slate-400">
                    {article.availabilityNote}
                  </p>
                </div>
                <Link
                  href={article.primaryHref}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-sky-700 px-3.5 py-2 text-xs font-medium text-white hover:bg-sky-600 transition-colors"
                >
                  <span>{article.primaryHrefLabel}</span>
                  <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>

              <div className="mt-4 grid gap-4 lg:grid-cols-2">
                <div className="space-y-2 rounded-xl border border-slate-800/90 bg-slate-950/40 p-4">
                  <h3 className="font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                    Что работает и как помогает
                  </h3>
                  <ul className="space-y-2">
                    {article.highlights.map((item, idx) => (
                      <li
                        key={idx}
                        className="flex items-start gap-2 text-xs leading-relaxed text-slate-200"
                      >
                        <span
                          aria-hidden="true"
                          className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-sky-400"
                        />
                        <span>{resolveAgentName(item, agentName)}</span>
                      </li>
                    ))}
                  </ul>
                </div>

                <div className="space-y-4">
                  <div className="space-y-2 rounded-xl border border-slate-800/90 bg-slate-950/40 p-4">
                    <h3 className="font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                      Пошаговый сценарий
                    </h3>
                    <ol className="space-y-2">
                      {article.workflowSteps.map((step, idx) => (
                        <li
                          key={idx}
                          className="flex items-start gap-2.5 text-xs leading-relaxed text-slate-200"
                        >
                          <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-sky-500/15 font-mono text-[10px] font-bold text-sky-300">
                            {idx + 1}
                          </span>
                          <span>{resolveAgentName(step, agentName)}</span>
                        </li>
                      ))}
                    </ol>
                  </div>

                  {article.agentPrompts.length > 0 && (
                    <div className="space-y-2 rounded-xl border border-slate-800/90 bg-slate-950/40 p-4">
                      <h3 className="flex items-center gap-1.5 font-display text-xs font-semibold uppercase tracking-wider text-slate-300">
                        <Sparkles
                          className="h-3.5 w-3.5 text-sky-300"
                          aria-hidden="true"
                        />
                        <span>Примеры команд для {agentName}</span>
                      </h3>
                      <div className="space-y-2">
                        {article.agentPrompts.map((p, idx) => (
                          <div
                            key={idx}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/90 px-3 py-2"
                          >
                            <div className="min-w-0 flex-1">
                              <p className="text-[11px] font-semibold text-slate-200">
                                {p.label}
                              </p>
                              <p className="mt-0.5 text-xs text-slate-300">
                                «{resolveAgentName(p.prompt, agentName)}»
                              </p>
                            </div>
                            <CopyButton
                              text={resolveAgentName(p.prompt, agentName)}
                            />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </div>
            </article>
          ))}
        </div>
      )}

      {/* Shortcuts */}
      <section
        id="help-shortcuts"
        className="scroll-mt-4 space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 sm:p-6"
      >
        <div className="flex items-center gap-2">
          <Keyboard className="h-5 w-5 text-sky-300" aria-hidden="true" />
          <h2 className="font-display text-lg font-bold text-slate-100">
            Горячие клавиши
          </h2>
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          {SHORTCUT_GROUPS.map((group) => (
            <div
              key={group.id}
              className={clsx(
                "rounded-xl border border-slate-800 bg-slate-950/40 p-4",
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
                    className="flex items-center justify-between gap-3 rounded-lg border border-slate-800/80 bg-slate-900/80 px-3 py-2 text-xs"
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
      </section>

      {/* FAQ */}
      <section
        id="help-faq"
        className="scroll-mt-4 space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 p-5 sm:p-6"
      >
        <div className="flex items-center gap-2">
          <HelpCircle className="h-5 w-5 text-sky-300" aria-hidden="true" />
          <h2 className="font-display text-lg font-bold text-slate-100">
            Частые вопросы (FAQ)
          </h2>
        </div>
        <div className="space-y-3">
          {HELP_FAQ.map((item) => (
            <div
              key={item.id}
              className="rounded-xl border border-slate-800 bg-slate-950/40 p-4"
            >
              <h3 className="font-display text-sm font-semibold text-slate-100">
                {item.question}
              </h3>
              <p className="mt-1.5 text-xs leading-relaxed text-slate-300">
                {item.answer}
              </p>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
