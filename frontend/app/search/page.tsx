"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { tz } from "@/lib/user-time";
import { httpDetail, notifyError } from "@/components/ui/primitives/Toast";

const API = getApiBaseUrl();

interface SearchResult {
  id: string;
  file_name: string;
  doc_type: string | null;
  status: string;
  created_at: string;
  score: number | null;
  snippet: string | null;
}

interface NLFilter {
  doc_type?: string;
  status?: string;
  search_text?: string;
  supplier_name?: string;
}

const DOC_TYPE_LABELS: Record<string, string> = {
  invoice: "Счёт",
  contract: "Договор",
  act: "Акт",
  specification: "Спецификация",
  drawing: "Чертёж",
  other: "Прочее",
};

const STATUS_STYLES: Record<string, string> = {
  needs_review: "bg-amber-900/40 text-amber-400",
  approved: "bg-green-900/40 text-green-400",
  rejected: "bg-red-900/40 text-red-400",
  processing: "bg-blue-900/40 text-blue-400",
};

interface SavedQuery {
  id: string;
  nl_text: string;
  structured_query: Record<string, unknown>;
  result_count: number | null;
  is_alert: boolean;
  created_at: string;
}

function SearchPageInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const [query, setQuery] = useState(searchParams.get("q") ?? "");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const [mode, setMode] = useState<"text" | "nl" | "similar">("similar");
  const [docTypeFilter, setDocTypeFilter] = useState<string>("");
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [parsedFilter, setParsedFilter] = useState<NLFilter | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [savedQueries, setSavedQueries] = useState<SavedQuery[]>([]);
  const [showSaved, setShowSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  async function loadSavedQueries() {
    const res = await fetch(`${API}/api/search/saved-queries`);
    if (res.ok) setSavedQueries(await res.json());
  }

  async function saveQuery() {
    if (!query.trim()) return;
    setSaving(true);
    try {
      await mutFetch(`${API}/api/search/saved-queries`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          nl_text: query,
          structured_query: parsedFilter ?? { text: query, mode },
          result_count: total,
        }),
      });
      await loadSavedQueries();
      setShowSaved(true);
    } finally {
      setSaving(false);
    }
  }

  async function deleteSavedQuery(id: string) {
    await mutFetch(`${API}/api/search/saved-queries/${id}`, {
      method: "DELETE",
    });
    setSavedQueries((prev) => prev.filter((q) => q.id !== id));
  }

  useEffect(() => {
    loadSavedQueries();
  }, []);

  const search = useCallback(
    async (q: string) => {
      if (!q.trim()) {
        setResults([]);
        setTotal(null);
        setParsedFilter(null);
        return;
      }
      setLoading(true);
      try {
        if (mode === "nl") {
          const res = await mutFetch(`${API}/api/search/nl`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ query: q, limit: 50 }),
          });
          if (res.ok) {
            const data = await res.json();
            setResults(data.results ?? []);
            setTotal(data.total ?? data.results?.length ?? 0);
            setParsedFilter(data.structured_filter ?? null);
          }
        } else if (mode === "similar") {
          const res = await mutFetch(`${API}/api/search/hybrid`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              query: q,
              doc_type: docTypeFilter || undefined,
              status: statusFilter || undefined,
              limit: 50,
            }),
          });
          if (res.ok) {
            const data = await res.json();
            setResults(data.results ?? []);
            setTotal(data.total ?? data.results?.length ?? 0);
            setParsedFilter(null);
          }
        } else {
          // POST /api/search/documents
          const res = await mutFetch(`${API}/api/search/documents`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              q,
              doc_type: docTypeFilter || undefined,
              filters: statusFilter ? { status: statusFilter } : undefined,
              limit: 50,
            }),
          });
          if (res.ok) {
            const data = await res.json();
            setResults(
              Array.isArray(data) ? data : (data.results ?? data.items ?? []),
            );
            setTotal(Array.isArray(data) ? data.length : (data.total ?? null));
            setParsedFilter(null);
          } else {
            notifyError(
              "Поиск не выполнен",
              httpDetail(res.status, res.statusText),
            );
          }
        }
      } finally {
        setLoading(false);
      }
    },
    [mode, docTypeFilter, statusFilter],
  );

  // Search on mount if there's an initial query
  useEffect(() => {
    if (query) search(query);
  }, []);

  // Re-search when mode changes and there's a query
  useEffect(() => {
    if (query) search(query);
  }, [mode]);

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === "Enter") {
      search(query);
      const params = new URLSearchParams({ q: query });
      router.replace(`/search?${params}`);
    }
  }

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  return (
    <div className="p-6 max-w-4xl mx-auto">
      <h1 className="text-xl font-bold text-slate-100 mb-4">Поиск</h1>

      {/* Search bar */}
      <div className="flex gap-2 mb-4">
        <div className="relative flex-1">
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={
              mode === "nl"
                ? "Введите запрос на русском: «счета от ACME за май»"
                : mode === "similar"
                  ? "Найти похожие документы по смыслу..."
                  : "Поиск по файлам и документам..."
            }
            className="w-full px-4 py-2.5 pr-10 text-sm bg-slate-800 border border-slate-600 text-slate-200 placeholder-slate-500 rounded-lg outline-none focus:border-blue-400"
          />
          {loading && (
            <span className="absolute right-3 top-1/2 -translate-y-1/2 text-slate-400 text-xs animate-pulse">
              ...
            </span>
          )}
        </div>
        <button
          onClick={() => search(query)}
          disabled={loading || !query.trim()}
          className="px-4 py-2 text-sm bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:opacity-50 shrink-0"
        >
          Найти
        </button>
        <button
          onClick={() => setShowSaved((v) => !v)}
          title="Сохранённые запросы"
          className={`px-3 py-2 text-sm rounded-lg border transition-colors shrink-0 ${showSaved ? "bg-slate-600 border-slate-500 text-slate-100" : "bg-slate-800 border-slate-600 text-slate-400 hover:text-slate-200"}`}
        >
          ★
        </button>
        <button
          onClick={saveQuery}
          disabled={saving || !query.trim()}
          title="Сохранить запрос"
          className="px-3 py-2 text-sm bg-slate-700 border border-slate-600 text-slate-300 rounded-lg hover:bg-slate-600 disabled:opacity-50 shrink-0"
        >
          {saving ? "..." : "Сохранить"}
        </button>
      </div>

      {/* Saved queries panel */}
      {showSaved && (
        <div className="mb-4 bg-slate-800 border border-slate-700 rounded-lg p-3">
          <h3 className="text-xs font-semibold text-slate-400 uppercase tracking-wider mb-2">
            Сохранённые запросы ({savedQueries.length})
          </h3>
          {savedQueries.length === 0 ? (
            <p className="text-xs text-slate-400">Нет сохранённых запросов</p>
          ) : (
            <div className="space-y-1">
              {savedQueries.map((sq) => (
                <div key={sq.id} className="flex items-center gap-2">
                  <button
                    onClick={() => {
                      setQuery(sq.nl_text);
                      search(sq.nl_text);
                      setShowSaved(false);
                    }}
                    className="flex-1 text-left text-sm text-slate-300 hover:text-slate-100 truncate"
                  >
                    {sq.nl_text}
                    {sq.result_count != null && (
                      <span className="ml-2 text-xs text-slate-400">
                        ({sq.result_count})
                      </span>
                    )}
                  </button>
                  <button
                    onClick={() => deleteSavedQuery(sq.id)}
                    className="text-slate-400 hover:text-red-400 text-xs shrink-0"
                  >
                    ✕
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Mode tabs + Facet filters + Ask Sveta */}
      <div className="flex flex-wrap items-center gap-2 mb-5">
        {(["similar", "text", "nl"] as const).map((m) => (
          <button
            key={m}
            onClick={() => setMode(m)}
            className={`px-3 py-1 text-xs rounded transition-colors ${
              mode === m
                ? "bg-slate-600 text-slate-100"
                : "bg-slate-800 text-slate-400 hover:text-slate-200"
            }`}
          >
            {m === "text"
              ? "По тексту"
              : m === "nl"
                ? "NL-запрос"
                : "Гибридный"}
          </button>
        ))}
        <select
          value={docTypeFilter}
          onChange={(e) => setDocTypeFilter(e.target.value)}
          className="px-2 py-1 text-xs rounded bg-slate-800 border border-slate-700 text-slate-200"
          aria-label="Тип документа"
        >
          <option value="">Все типы</option>
          {Object.entries(DOC_TYPE_LABELS).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        <select
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
          className="px-2 py-1 text-xs rounded bg-slate-800 border border-slate-700 text-slate-200"
          aria-label="Статус документа"
        >
          <option value="">Все статусы</option>
          <option value="approved">Утверждён</option>
          <option value="needs_review">На проверке</option>
          <option value="ingested">Загружен</option>
          <option value="rejected">Отклонён</option>
        </select>
        {query.trim().length > 0 && (
          <button
            onClick={() =>
              window.dispatchEvent(
                new CustomEvent("aidocs:ask", {
                  detail: {
                    text: `Проведи глубокий веб-поиск по запросу: «${query.trim()}». Найди официальные характеристики, документы и поставщиков со ссылками.`,
                  },
                }),
              )
            }
            className="px-3 py-1 text-xs bg-sky-700 text-white rounded hover:bg-sky-600 font-medium"
          >
            🌐 Искать в интернете
          </button>
        )}
        {results.length > 0 && (
          <button
            onClick={() =>
              window.dispatchEvent(
                new CustomEvent("aidocs:ask", {
                  detail: {
                    text: `Проанализируй найденные документы по запросу «${query}» (${results.length} шт.): ${results
                      .slice(0, 8)
                      .map((r) => `@документ:${r.id}`)
                      .join(", ")}`,
                  },
                }),
              )
            }
            className="ml-auto px-3 py-1 text-xs bg-indigo-600 text-white rounded hover:bg-indigo-500 font-medium"
          >
            Спросить Свету ({results.length})
          </button>
        )}
      </div>

      {/* Parsed filter chips (NL mode) */}
      {parsedFilter && (
        <div className="flex flex-wrap gap-2 mb-4">
          {parsedFilter.doc_type && (
            <span className="px-2 py-0.5 text-xs bg-blue-900/30 text-blue-300 border border-blue-700/40 rounded-full">
              Тип:{" "}
              {DOC_TYPE_LABELS[parsedFilter.doc_type] ?? parsedFilter.doc_type}
            </span>
          )}
          {parsedFilter.status && (
            <span className="px-2 py-0.5 text-xs bg-blue-900/30 text-blue-300 border border-blue-700/40 rounded-full">
              Статус: {parsedFilter.status}
            </span>
          )}
          {parsedFilter.search_text && (
            <span className="px-2 py-0.5 text-xs bg-blue-900/30 text-blue-300 border border-blue-700/40 rounded-full">
              Текст: «{parsedFilter.search_text}»
            </span>
          )}
          {parsedFilter.supplier_name && (
            <span className="px-2 py-0.5 text-xs bg-blue-900/30 text-blue-300 border border-blue-700/40 rounded-full">
              Поставщик: {parsedFilter.supplier_name}
            </span>
          )}
        </div>
      )}

      {/* Results */}
      {results.length === 0 && !loading && query && (
        <div className="py-12 text-center text-slate-400 text-sm space-y-3">
          <div>Во внутренних документах ничего не найдено по запросу «{query}»</div>
          <button
            type="button"
            onClick={() =>
              window.dispatchEvent(
                new CustomEvent("aidocs:ask", {
                  detail: {
                    text: `Проведи глубокий веб-поиск по запросу: «${query}». Найди официальные характеристики, документы и поставщиков со ссылками.`,
                  },
                }),
              )
            }
            className="inline-flex items-center gap-1.5 rounded-md bg-sky-600 px-4 py-2 text-xs font-medium text-white hover:bg-sky-500 transition-colors"
          >
            🌐 Искать в интернете через Свету
          </button>
        </div>
      )}

      {!query && !loading && (
        <div className="py-12 text-center text-slate-400 text-sm">
          <p>Введите запрос и нажмите Enter</p>
          <div className="mt-4 grid grid-cols-3 gap-3 max-w-lg mx-auto text-left">
            {[
              { label: "По тексту", ex: "ACME 2024" },
              { label: "NL-запрос", ex: "счета за апрель на проверке" },
              { label: "Семантический", ex: "договор поставки металла" },
            ].map((tip) => (
              <div
                key={tip.label}
                className="px-3 py-2 bg-slate-800 rounded border border-slate-700 cursor-pointer hover:bg-slate-700 transition-colors"
                onClick={() => {
                  setQuery(tip.ex);
                  const modeMap: Record<string, "text" | "nl" | "similar"> = {
                    "По тексту": "text",
                    "NL-запрос": "nl",
                    Семантический: "similar",
                  };
                  setMode(modeMap[tip.label] ?? "text");
                }}
              >
                <p className="text-[10px] text-slate-400 mb-1">{tip.label}</p>
                <p className="text-xs text-slate-300">«{tip.ex}»</p>
              </div>
            ))}
          </div>
        </div>
      )}

      {results.length > 0 && (
        <>
          <p className="text-xs text-slate-400 mb-3">
            {total !== null
              ? `${total} результатов`
              : `${results.length} результатов`}
          </p>
          <div className="bg-slate-800 rounded-lg border border-slate-700 divide-y divide-slate-700">
            {results.map((doc) => (
              <div
                key={doc.id}
                onClick={() => router.push(`/documents/${doc.id}`)}
                className="flex items-center gap-4 px-4 py-3 hover:bg-slate-700/50 cursor-pointer transition-colors"
              >
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-slate-200 truncate">
                    {doc.file_name}
                  </p>
                  {doc.snippet && (
                    <p className="text-xs text-slate-400 mt-0.5 truncate">
                      {doc.snippet}
                    </p>
                  )}
                  <p className="text-xs text-slate-400 mt-0.5">
                    {doc.doc_type
                      ? (DOC_TYPE_LABELS[doc.doc_type] ?? doc.doc_type)
                      : "Документ"}{" "}
                    · {new Date(doc.created_at).toLocaleDateString("ru-RU", { timeZone: tz() })}
                  </p>
                </div>
                {doc.status && (
                  <span
                    className={`text-[10px] px-2 py-0.5 rounded-full shrink-0 ${STATUS_STYLES[doc.status] ?? "bg-slate-700 text-slate-400"}`}
                  >
                    {doc.status}
                  </span>
                )}
                {doc.score !== null && doc.score !== undefined && (
                  <span className="text-[10px] text-slate-400 shrink-0">
                    {(doc.score * 100).toFixed(0)}%
                  </span>
                )}
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

export default function SearchPage() {
  return (
    <Suspense fallback={<div className="p-6 text-slate-400">Загрузка...</div>}>
      <SearchPageInner />
    </Suspense>
  );
}
