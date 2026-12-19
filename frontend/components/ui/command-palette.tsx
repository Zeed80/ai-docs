"use client";

import { getApiBaseUrl } from "@/lib/api-base";

import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { mutFetch } from "@/lib/auth";
import { useAppearance } from "@/lib/appearance";
import { useHelp } from "@/components/help/help-context";
import { useCurrentUser } from "@/lib/auth-context";
import { canUseSection, pathToSectionKey } from "@/lib/nav-catalog";
import { httpDetail, notifyError } from "@/components/ui/primitives/Toast";
import {
  getCadCommands,
  subscribeCadCommands,
  type CadPaletteCommand,
} from "@/lib/cad-command-bus";

const API_BASE = getApiBaseUrl();

type Mode = "nav" | "search" | "nl";

interface NavItem {
  id: string;
  label: string;
  href: string;
  shortcut?: string;
  group?: string;
}

interface ActionItem {
  id: string;
  label: string;
  description?: string;
  group?: string;
  icon?: string;
  action: () => void;
}

const NAV_ITEMS: NavItem[] = [
  {
    id: "inbox",
    label: "Входящие",
    href: "/inbox",
    shortcut: "g i",
    group: "Навигация",
  },
  {
    id: "documents",
    label: "Документы",
    href: "/documents",
    shortcut: "g d",
    group: "Навигация",
  },
  {
    id: "invoices",
    label: "Счета",
    href: "/invoices",
    shortcut: "g v",
    group: "Навигация",
  },
  {
    id: "approvals",
    label: "Согласования",
    href: "/approvals",
    shortcut: "g a",
    group: "Навигация",
  },
  {
    id: "anomalies",
    label: "Аномалии",
    href: "/anomalies",
    group: "Навигация",
  },
  {
    id: "suppliers",
    label: "Поставщики",
    href: "/catalogs/suppliers",
    group: "Навигация",
  },
  {
    id: "procurement",
    label: "Закупки / КП",
    href: "/procurement",
    group: "Навигация",
  },
  { id: "calendar", label: "Календарь", href: "/calendar", group: "Навигация" },
  {
    id: "chat",
    label: "Рабочий стол (Света)",
    href: "/chat",
    group: "Навигация",
  },
  {
    id: "search",
    label: "Поиск",
    href: "/search",
    shortcut: "g s",
    group: "Навигация",
  },
  {
    id: "compare",
    label: "Сравнение КП",
    href: "/compare",
    group: "Навигация",
  },
  { id: "cases", label: "Дела", href: "/cases", group: "Навигация" },
  {
    id: "canonical",
    label: "Canonical Items",
    href: "/canonical",
    group: "Навигация",
  },
  {
    id: "cad",
    label: "Чертежи и CAD (2D/3D)",
    href: "/cad",
    shortcut: "g c",
    group: "Производство",
  },
  {
    id: "drawings",
    label: "Анализ чертежей",
    href: "/drawings",
    group: "Производство",
  },
  {
    id: "studio",
    label: "Графическая студия",
    href: "/studio",
    group: "Производство",
  },
  {
    id: "technology",
    label: "Техпроцессы",
    href: "/technology",
    group: "Производство",
  },
  {
    id: "collections",
    label: "Подборки",
    href: "/collections",
    group: "Навигация",
  },
  { id: "settings", label: "Настройки — поведение агента", href: "/settings", group: "Настройки" },
  { id: "settings-auto-approval", label: "Авто-утверждение документов", href: "/settings/auto-approval", group: "Настройки" },
  { id: "settings-tools", label: "Инструменты и MCP", href: "/settings/tools", group: "Настройки" },
  { id: "settings-memory", label: "Память и граф знаний", href: "/settings/memory", group: "Настройки" },
  { id: "settings-browser", label: "Доступы агенту (пароли и разрешения)", href: "/settings/browser", group: "Настройки" },
  { id: "toggle-theme", label: "Переключить тёмную / светлую тему", href: "#toggle-theme", group: "Оформление" },
  { id: "settings-interface", label: "Интерфейс — темы, шрифты, масштаб и приложение", href: "/settings/interface", group: "Настройки" },
  { id: "work-orders", label: "Поручения", href: "/work-orders", group: "Навигация" },
  {
    id: "norm-rules",
    label: "Нормализация и проверка документов",
    href: "/settings/normalization",
    group: "Настройки",
  },
  { id: "admin", label: "Администратор", href: "/admin", group: "Настройки" },
  {
    id: "models",
    label: "Модели — провайдеры, библиотека, маршрутизация задач",
    href: "/settings/models",
    group: "Настройки",
  },
  {
    id: "help-context",
    label: "Подсказка по текущему экрану",
    href: "#open-context-help",
    shortcut: "?",
    group: "Справка",
  },
  {
    id: "help-center",
    label: "Справочный центр — все возможности и руководство",
    href: "/help",
    group: "Справка",
  },
];

const HISTORY_KEY = "cmd_palette_history";
const HISTORY_MAX = 8;

function loadHistory(): string[] {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_KEY) ?? "[]");
  } catch {
    return [];
  }
}

function pushHistory(itemId: string) {
  try {
    const prev = loadHistory().filter((id) => id !== itemId);
    localStorage.setItem(
      HISTORY_KEY,
      JSON.stringify([itemId, ...prev].slice(0, HISTORY_MAX)),
    );
  } catch {
    // ignore
  }
}

function fuzzyMatch(label: string, query: string): boolean {
  const lq = query.toLowerCase();
  const ll = label.toLowerCase();
  if (ll.includes(lq)) return true;
  // character subsequence match
  let qi = 0;
  for (let li = 0; li < ll.length && qi < lq.length; li++) {
    if (ll[li] === lq[qi]) qi++;
  }
  return qi === lq.length;
}

interface SearchResult {
  id: string;
  file_name: string;
  status: string;
  doc_type: string | null;
  entity_type?: string;
  kind?: "document" | "email";
  thread_id?: string;
}

interface NLResult {
  interpretation: string;
  results: SearchResult[];
  total: number;
}

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
}

export function CommandPalette({ open, onClose }: CommandPaletteProps) {
  const router = useRouter();
  const user = useCurrentUser();
  const { toggleColorScheme } = useAppearance();
  const { openContextualHelp } = useHelp();
  const inputRef = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<Mode>("nav");
  const [selected, setSelected] = useState(0);
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  const [nlResult, setNLResult] = useState<NLResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [history, setHistory] = useState<string[]>([]);
  const [cadCommands, setCadCommands] = useState<CadPaletteCommand[]>(() =>
    getCadCommands(),
  );

  useEffect(() => {
    setCadCommands(getCadCommands());
    return subscribeCadCommands(() => setCadCommands(getCadCommands()));
  }, []);

  useEffect(() => {
    if (open) {
      setQuery("");
      setSelected(0);
      setMode("nav");
      setSearchResults([]);
      setNLResult(null);
      setHistory(loadHistory());
      setTimeout(() => inputRef.current?.focus(), 50);
    }
  }, [open]);

  useEffect(() => {
    if (query.startsWith("/")) {
      setMode("nl");
    } else if (query.length > 0) {
      setMode("search");
    } else {
      setMode("nav");
    }
    setSelected(0);
  }, [query]);

  // Debounced hybrid search
  useEffect(() => {
    if (mode === "search" && query.length >= 2) {
      const timer = setTimeout(async () => {
        setLoading(true);
        try {
          const [docRes, mailRes] = await Promise.all([
            mutFetch(`${API_BASE}/api/search/hybrid`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ query, limit: 8 }),
            }),
            mutFetch(`${API_BASE}/api/email/search`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ query, limit: 5 }),
            }).catch(() => null),
          ]);
          const items: SearchResult[] = [];
          if (docRes.ok) {
            const data = await docRes.json();
            const docs = Array.isArray(data) ? data : (data.results ?? []);
            items.push(...docs.map((d: SearchResult) => ({ ...d, kind: "document" as const })));
          }
          if (mailRes && mailRes.ok) {
            const data = await mailRes.json();
            for (const m of data.results ?? []) {
              items.push({
                id: m.id,
                file_name: m.subject || "(без темы)",
                status: m.from_address || "",
                doc_type: "письмо",
                kind: "email",
                thread_id: m.thread_id ?? m.id,
              });
            }
          }
          setSearchResults(items);
        } catch {
          // ignore
        } finally {
          setLoading(false);
        }
      }, 350);
      return () => clearTimeout(timer);
    }
    if (mode === "nav") setSearchResults([]);
  }, [query, mode]);

  const runNLQuery = useCallback(async () => {
    const nlQuery = query.startsWith("/") ? query.slice(1).trim() : query;
    if (!nlQuery) return;
    setLoading(true);
    try {
      const res = await mutFetch(`${API_BASE}/api/search/nl`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: nlQuery, limit: 10 }),
      });
      if (res.ok) {
        const data = await res.json();
        setNLResult(data);
      } else {
        notifyError(
          "Запрос не выполнен",
          httpDetail(res.status, res.statusText),
        );
      }
    } catch {
      // ignore
    } finally {
      setLoading(false);
    }
  }, [query]);

  // Only surface nav targets the user may actually reach — routes not tied to a
  // section (null key) stay visible; forbidden sections are dropped.
  const visibleNavItems = NAV_ITEMS.filter((n) => {
    const key = pathToSectionKey(n.href);
    return !key || canUseSection(user?.sections, user?.roles, key);
  });

  // Nav items: history-first when query="", fuzzy-filtered otherwise
  const filteredNav: NavItem[] =
    query === ""
      ? [
          ...(history
            .map((id) => visibleNavItems.find((n) => n.id === id))
            .filter(Boolean) as NavItem[]),
          ...visibleNavItems.filter((n) => !history.includes(n.id)),
        ]
      : visibleNavItems.filter((n) => fuzzyMatch(n.label, query));

  const filteredCadCommands =
    query.trim() === ""
      ? cadCommands
      : cadCommands.filter(
          (c) =>
            fuzzyMatch(c.label, query.trim()) ||
            (c.description ? fuzzyMatch(c.description, query.trim()) : false),
        );

  const cadAsNavItems: NavItem[] = filteredCadCommands.map((c) => ({
    id: `cad-cmd:${c.id}`,
    label: c.label,
    href: `#cad-cmd:${c.id}`,
    shortcut: c.shortcut,
    group: "Инструменты CAD",
  }));

  const navWithCad = mode === "nav" ? [...cadAsNavItems, ...filteredNav] : filteredNav;

  const currentItems =
    mode === "nav"
      ? navWithCad
      : mode === "search"
        ? [...cadAsNavItems, ...searchResults]
        : (nlResult?.results ?? []);

  function navigateTo(item: NavItem) {
    if (item.href.startsWith("#cad-cmd:")) {
      const cmdId = item.href.slice("#cad-cmd:".length);
      const cmd = cadCommands.find((c) => c.id === cmdId);
      onClose();
      cmd?.run();
      return;
    }
    if (item.href === "#toggle-theme") {
      toggleColorScheme();
      onClose();
      return;
    }
    if (item.href === "#open-context-help") {
      onClose();
      openContextualHelp();
      return;
    }
    pushHistory(item.id);
    setHistory(loadHistory());
    router.push(item.href);
    onClose();
  }

  function handleSelect(index: number) {
    if (mode === "nav") {
      const item = navWithCad[index];
      if (item) navigateTo(item);
    } else if (mode === "search") {
      if (index < cadAsNavItems.length) {
        const item = cadAsNavItems[index];
        if (item) navigateTo(item);
        return;
      }
      const item = searchResults[index - cadAsNavItems.length];
      if (item?.kind === "email" && item.thread_id) {
        router.push(`/email/${item.thread_id}`);
        onClose();
      } else if (item?.id) {
        router.push(`/documents/${item.id}/review`);
        onClose();
      }
    } else {
      const item = (nlResult?.results ?? [])[index];
      if (item?.kind === "email" && item.thread_id) {
        router.push(`/email/${item.thread_id}`);
        onClose();
      } else if (item?.id) {
        router.push(`/documents/${item.id}/review`);
        onClose();
      }
    }
  }

  function handleKeyDown(e: React.KeyboardEvent) {
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        setSelected((s) => Math.min(s + 1, currentItems.length - 1));
        break;
      case "ArrowUp":
        e.preventDefault();
        setSelected((s) => Math.max(s - 1, 0));
        break;
      case "Enter":
        e.preventDefault();
        if (mode === "nl" && !nlResult) {
          runNLQuery();
        } else {
          handleSelect(selected);
        }
        break;
      case "Escape":
        onClose();
        break;
      case "Tab":
        e.preventDefault();
        setMode((m) =>
          m === "nav" ? "search" : m === "search" ? "nl" : "nav",
        );
        break;
    }
  }

  if (!open) return null;

  const showHistory = mode === "nav" && query === "" && history.length > 0;
  const recentIds = new Set(history);

  return (
    <div
      className="fixed inset-0 bg-black/40 flex items-start justify-center pt-[15vh] z-50"
      onClick={onClose}
    >
      <div
        className="bg-white rounded-xl shadow-2xl w-full max-w-lg overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Input */}
        <div className="flex items-center border-b border-slate-200 px-4">
          <span className="text-slate-400 text-sm mr-2 select-none">
            {mode === "nl" ? "/" : mode === "search" ? ">" : "#"}
          </span>
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={
              mode === "nl"
                ? "Спросите на естественном языке..."
                : mode === "search"
                  ? "Поиск документов..."
                  : "Перейти к... (/ для AI-запроса)"
            }
            className="flex-1 py-3 text-sm outline-none bg-transparent"
          />
          {loading && (
            <span className="text-xs text-slate-400 animate-pulse">...</span>
          )}
        </div>

        {/* Mode tabs */}
        <div className="flex gap-1 px-4 pt-2 pb-1">
          {(["nav", "search", "nl"] as Mode[]).map((m) => (
            <button
              key={m}
              onClick={() => {
                setMode(m);
                inputRef.current?.focus();
              }}
              className={`px-2 py-0.5 text-xs rounded ${
                mode === m
                  ? "bg-slate-200 text-slate-800"
                  : "text-slate-400 hover:text-slate-600"
              }`}
            >
              {m === "nav"
                ? "Навигация"
                : m === "search"
                  ? "Поиск"
                  : "AI запрос"}
            </button>
          ))}
          <span className="flex-1" />
          <span className="text-[10px] text-slate-400 self-center">
            Tab — режим
          </span>
        </div>

        {/* NL interpretation */}
        {mode === "nl" && nlResult && (
          <div className="px-4 py-1.5 bg-blue-50 text-xs text-blue-700">
            {nlResult.interpretation} ({nlResult.total} результатов)
          </div>
        )}

        {/* Results */}
        <div className="max-h-72 overflow-auto">
          {mode === "nav" && (
            <>
              {cadAsNavItems.length > 0 && (
                <>
                  <div className="px-4 pt-2 pb-0.5">
                    <span className="text-[10px] uppercase tracking-wider text-sky-600 font-semibold">
                      Инструменты CAD
                    </span>
                  </div>
                  {cadAsNavItems.map((item, i) => (
                    <button
                      key={item.id}
                      onClick={() => navigateTo(item)}
                      className={`w-full flex items-center justify-between px-4 py-2 text-sm ${
                        i === selected
                          ? "bg-blue-50 text-blue-700"
                          : "text-slate-700 hover:bg-slate-50"
                      }`}
                    >
                      <span>{item.label}</span>
                      {item.shortcut && (
                        <kbd className="text-[10px] px-1.5 py-0.5 bg-slate-100 rounded border text-slate-400">
                          {item.shortcut}
                        </kbd>
                      )}
                    </button>
                  ))}
                </>
              )}
              {showHistory && (
                <div className="px-4 pt-2 pb-0.5">
                  <span className="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">
                    Недавние
                  </span>
                </div>
              )}
              {filteredNav.map((item, i) => {
                const flatIndex = cadAsNavItems.length + i;
                const isRecent = recentIds.has(item.id) && query === "";
                const showGroupLabel =
                  !isRecent &&
                  i > 0 &&
                  filteredNav[i - 1].group !== item.group &&
                  !recentIds.has(filteredNav[i - 1].id);
                const isFirstNonRecent =
                  !isRecent &&
                  (i === 0 || recentIds.has(filteredNav[i - 1].id));

                return (
                  <div key={item.id}>
                    {(showGroupLabel || isFirstNonRecent) &&
                      !isRecent &&
                      history.length > 0 &&
                      query === "" && (
                        <div className="px-4 pt-2 pb-0.5">
                          <span className="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">
                            Все разделы
                          </span>
                        </div>
                      )}
                    <button
                      onClick={() => navigateTo(item)}
                      className={`w-full flex items-center justify-between px-4 py-2 text-sm ${
                        flatIndex === selected
                          ? "bg-blue-50 text-blue-700"
                          : "text-slate-700 hover:bg-slate-50"
                      }`}
                    >
                      <div className="flex items-center gap-2">
                        {isRecent && (
                          <span className="text-slate-300 text-xs">↩</span>
                        )}
                        <span>{item.label}</span>
                      </div>
                      {item.shortcut && (
                        <kbd className="text-[10px] px-1.5 py-0.5 bg-slate-100 rounded border text-slate-400">
                          {item.shortcut}
                        </kbd>
                      )}
                    </button>
                  </div>
                );
              })}
            </>
          )}

          {mode === "search" &&
            cadAsNavItems.map((item, i) => (
              <button
                key={item.id}
                onClick={() => navigateTo(item)}
                className={`w-full flex items-center justify-between px-4 py-2 text-sm ${
                  i === selected
                    ? "bg-blue-50 text-blue-700"
                    : "text-slate-700 hover:bg-slate-50"
                }`}
              >
                <div className="flex items-center gap-2">
                  <span className="text-[10px] px-1.5 py-0.5 bg-sky-100 text-sky-700 rounded">
                    CAD
                  </span>
                  <span>{item.label}</span>
                </div>
                {item.shortcut && (
                  <kbd className="text-[10px] px-1.5 py-0.5 bg-slate-100 rounded border text-slate-400">
                    {item.shortcut}
                  </kbd>
                )}
              </button>
            ))}

          {(mode === "search" || (mode === "nl" && nlResult)) &&
            (mode === "search" ? searchResults : (nlResult?.results ?? [])).map((item, i) => {
              const flatIndex = mode === "search" ? cadAsNavItems.length + i : i;
              return (
              <button
                key={item.id}
                onClick={() => handleSelect(flatIndex)}
                className={`w-full flex items-center justify-between px-4 py-2 text-sm ${
                  flatIndex === selected
                    ? "bg-blue-50 text-blue-700"
                    : "text-slate-700 hover:bg-slate-50"
                }`}
              >
                <div className="flex items-center gap-2">
                  <span className="font-medium">{item.file_name}</span>
                  {item.doc_type && (
                    <span className="text-[10px] px-1 bg-slate-100 rounded">
                      {item.doc_type}
                    </span>
                  )}
                </div>
                <span
                  className={`text-[10px] px-1.5 py-0.5 rounded-full ${
                    item.status === "needs_review"
                      ? "bg-amber-100 text-amber-700"
                      : item.status === "approved"
                        ? "bg-green-100 text-green-700"
                        : "bg-slate-100 text-slate-400"
                  }`}
                >
                  {item.status}
                </span>
              </button>
            );
            })}

          {mode === "search" &&
            query.length >= 2 &&
            searchResults.length === 0 &&
            cadAsNavItems.length === 0 &&
            !loading && (
              <div className="px-4 py-6 text-sm text-slate-400 text-center">
                Ничего не найдено
              </div>
            )}

          {mode === "nl" && !nlResult && query.length > 1 && (
            <div className="px-4 py-6 text-sm text-slate-400 text-center">
              Нажмите Enter для AI-поиска
            </div>
          )}
        </div>

        {/* NL action chips — shown when there are NL results */}
        {mode === "nl" && nlResult && nlResult.total > 0 && (
          <div className="px-4 py-2 border-t border-slate-100 flex flex-wrap gap-1.5">
            <button
              onClick={() => {
                router.push(`/invoices`);
                onClose();
              }}
              className="px-2.5 py-1 rounded-full text-xs bg-slate-100 hover:bg-blue-50 hover:text-blue-700 text-slate-400 border border-slate-200 transition-colors"
            >
              📋 Открыть список
            </button>
            <button
              onClick={async () => {
                const ids = (currentItems as SearchResult[])
                  .filter((r) => r.entity_type === "invoice")
                  .map((r) => r.id);
                if (!ids.length) return;
                await mutFetch(`${API_BASE}/api/invoices/bulk-approve`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ ids }),
                });
                onClose();
              }}
              className="px-2.5 py-1 rounded-full text-xs bg-slate-100 hover:bg-green-50 hover:text-green-700 text-slate-400 border border-slate-200 transition-colors"
            >
              ✓ Утвердить все
            </button>
            <button
              onClick={() => {
                router.push("/collections");
                onClose();
              }}
              className="px-2.5 py-1 rounded-full text-xs bg-slate-100 hover:bg-purple-50 hover:text-purple-700 text-slate-400 border border-slate-200 transition-colors"
            >
              📁 В коллекцию
            </button>
          </div>
        )}

        {/* Footer */}
        <div className="px-4 py-2 border-t border-slate-100 flex gap-3 text-[10px] text-slate-400">
          <span>
            <kbd className="px-1 border rounded">↑↓</kbd> навигация
          </span>
          <span>
            <kbd className="px-1 border rounded">Enter</kbd> выбрать
          </span>
          <span>
            <kbd className="px-1 border rounded">Esc</kbd> закрыть
          </span>
          <span>
            <kbd className="px-1 border rounded">/</kbd> AI-запрос
          </span>
        </div>
      </div>
    </div>
  );
}
