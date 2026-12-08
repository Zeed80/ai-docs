"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { getApiBaseUrl, getWebSocketBaseUrl } from "@/lib/api-base";
import { apiFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import { HelpTooltip } from "@/components/help/help-tooltip";

const API = getApiBaseUrl();

interface FeedItem {
  id: string;
  kind: "approval" | "work_order" | "handover" | "email" | "document" | "anomaly";
  title: string;
  subtitle: string | null;
  at: string | null;
  url: string;
  unread: boolean;
  severity: string | null;
  badge: string | null;
}

const ALL_KINDS = "approval,work_order,handover,email,document,anomaly";

const KIND_FILTERS = [
  { key: "all", label: "Всё" },
  { key: "approval", label: "Решения" },
  { key: "work_order", label: "Поручения" },
  { key: "handover", label: "Передачи" },
  { key: "email", label: "Письма" },
  { key: "document", label: "Документы" },
  { key: "anomaly", label: "Аномалии" },
] as const;

const KIND_ICON: Record<FeedItem["kind"], string> = {
  approval: "✓",
  work_order: "⚡",
  handover: "↪",
  email: "✉",
  document: "📄",
  anomaly: "⚠",
};

function relTime(iso: string | null): string {
  if (!iso) return "";
  const diff = Date.now() - new Date(iso).getTime();
  const minutes = Math.floor(diff / 60000);
  if (minutes < 1) return "только что";
  if (minutes < 60) return `${minutes} мин`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ч`;
  return new Date(iso).toLocaleDateString("ru-RU", {
    timeZone: tz(),
    day: "numeric",
    month: "short",
  });
}

export default function InboxPage() {
  const [items, setItems] = useState<FeedItem[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [kind, setKind] = useState<(typeof KIND_FILTERS)[number]["key"]>("all");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [loading, setLoading] = useState(true);

  const load = useCallback(() => {
    const kinds = kind === "all" ? ALL_KINDS : kind;
    setLoading(true);
    apiFetch(`${API}/api/inbox?kinds=${kinds}&limit=80`)
      .then((r) => (r.ok ? r.json() : { items: [], counts: {} }))
      .then((data) => {
        setItems(data.items ?? []);
        setCounts(data.counts ?? {});
      })
      .catch(() => setItems([]))
      .finally(() => setLoading(false));
  }, [kind]);

  useEffect(load, [load]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement
      )
        return;
      if (e.key === "j") setSelectedIndex((i) => Math.min(i + 1, items.length - 1));
      else if (e.key === "k") setSelectedIndex((i) => Math.max(i - 1, 0));
      else if (e.key === "Enter") {
        const sel = items[selectedIndex];
        if (sel) window.location.href = sel.url;
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, selectedIndex]);

  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    const ws = new WebSocket(`${getWebSocketBaseUrl()}/api/notifications/ws`);
    ws.onmessage = () => {
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(load, 800);
    };
    ws.onerror = () => {};
    return () => ws.close();
  }, [load]);

  return (
    <div className="p-3 sm:p-4 md:p-6">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h1 className="text-xl font-bold md:text-2xl">Входящие</h1>
          <HelpTooltip
            compact
            title="Входящие и быстрый разбор"
            description="Все новые документы, счета, письма и аномалии, ожидающие проверки."
            bullets={[
              "Фильтруйте поток по типу кнопками под заголовком.",
              "В карточке проверки работают клавиши: j/k (поля), a (утвердить), r (отклонить), e (править).",
            ]}
            shortcut="g i"
            articleId="documents-inbox"
          />
        </div>
        <button
          type="button"
          onClick={load}
          disabled={loading}
          aria-label="Обновить ленту"
          className="flex min-h-10 items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
        >
          <span className={loading ? "animate-spin" : ""}>↻</span>
          <span className="hidden sm:inline">Обновить</span>
        </button>
      </div>

      <div className="mb-4 flex items-center gap-1.5 overflow-x-auto pb-1 no-scrollbar">
        {KIND_FILTERS.map((f) => {
          const n =
            f.key === "all"
              ? Object.values(counts).reduce((a, b) => a + b, 0)
              : counts[f.key] ?? 0;
          return (
            <button
              key={f.key}
              type="button"
              onClick={() => setKind(f.key)}
              className={`min-h-9 shrink-0 rounded-lg px-3 py-1.5 text-xs sm:text-sm font-medium transition-colors ${
                kind === f.key
                  ? "bg-sky-600 text-white"
                  : "border border-slate-700 bg-slate-800 text-slate-300 hover:bg-slate-700"
              }`}
            >
              {f.label}
              {n > 0 && <span className="ml-1.5 opacity-80">{n}</span>}
            </button>
          );
        })}
      </div>

      {loading && items.length === 0 ? (
        <p className="py-10 text-center text-sm text-slate-400">Загрузка…</p>
      ) : items.length === 0 ? (
        <p className="py-10 text-center text-sm text-slate-400">
          Ничего не ждёт вашего внимания.
        </p>
      ) : (
        <ul className="divide-y divide-slate-800 overflow-hidden rounded-xl border border-slate-700 bg-slate-900/40">
          {items.map((item, i) => (
            <li key={`${item.kind}:${item.id}`}>
              <Link
                href={item.url}
                onMouseEnter={() => setSelectedIndex(i)}
                className={`flex items-start gap-3 px-3 py-3 transition-colors md:px-4 ${
                  i === selectedIndex ? "bg-slate-800" : "hover:bg-slate-800/60"
                }`}
              >
                <span
                  className={`mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-sm ${
                    item.kind === "anomaly" && item.severity === "critical"
                      ? "bg-red-950/60 text-red-400"
                      : item.kind === "approval"
                        ? "bg-emerald-950/60 text-emerald-400"
                        : item.kind === "work_order"
                          ? "bg-amber-950/60 text-amber-400"
                          : "bg-slate-800 text-slate-300"
                  }`}
                >
                  {KIND_ICON[item.kind] ?? "•"}
                </span>
                <span className="min-w-0 flex-1">
                  <span
                    className={`block truncate text-sm ${
                      item.unread ? "font-semibold text-slate-100" : "text-slate-200"
                    }`}
                  >
                    {item.title}
                  </span>
                  {item.subtitle && (
                    <span className="mt-0.5 block truncate text-xs text-slate-400">
                      {item.subtitle}
                    </span>
                  )}
                  {item.badge && (
                    <span className="mt-1 inline-block rounded bg-slate-800 border border-slate-700 px-1.5 py-0.5 text-[10px] text-slate-300">
                      {item.badge}
                    </span>
                  )}
                </span>
                <span className="shrink-0 text-[11px] text-slate-400">
                  {relTime(item.at)}
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
