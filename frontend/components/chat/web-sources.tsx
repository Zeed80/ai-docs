"use client";

/**
 * W6: what the employee read on the web, visible in the chat.
 *
 * - `CitedText` turns the answer's `[n]` marks into footnotes: hover shows the
 *   page, click opens it. The pages come from the message (`web_sources` in
 *   its metadata, or the live `web.sources` event).
 * - `WebToolDetails` opens a search / browser tool card: which queries, which
 *   pages with their kind and read status, and for a deep research the table
 *   of facts with their agreement.
 */

import { useState, type ReactNode } from "react";
import { mutFetch } from "@/lib/auth";

export interface WebSource {
  n: number;
  url: string;
  title?: string | null;
  domain?: string | null;
  kind?: string | null;
  read_status?: string | null;
}

export function asWebSources(raw: unknown): WebSource[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const out = raw
    .filter(
      (s): s is Record<string, unknown> =>
        !!s &&
        typeof s === "object" &&
        typeof (s as { url?: unknown }).url === "string",
    )
    .map((s) => ({
      n: Number(s.n),
      url: String(s.url),
      title: typeof s.title === "string" ? s.title : null,
      domain: typeof s.domain === "string" ? s.domain : null,
      kind: typeof s.kind === "string" ? s.kind : null,
      read_status: typeof s.read_status === "string" ? s.read_status : null,
    }))
    .filter((s) => Number.isFinite(s.n) && /^https?:\/\//.test(s.url));
  return out.length ? out : undefined;
}

export const KIND_LABEL: Record<string, string> = {
  manufacturer: "производитель",
  official_distributor: "официальный дилер",
  distributor: "дистрибьютор",
  marketplace: "магазин",
  catalog: "каталог",
  directory: "справочник компаний",
  forum: "форум",
  news: "новости",
  reference: "справочник",
  unknown: "источник",
};

const STATUS_LABEL: Record<string, string> = {
  ok: "прочитан",
  blocked: "проверка на бота",
  empty: "пустая страница",
  error: "не открылся",
};

const AGREEMENT: Record<string, { label: string; className: string }> = {
  confirmed: { label: "подтверждено", className: "text-emerald-300" },
  single: { label: "один источник", className: "text-amber-300" },
  conflict: { label: "расхождение", className: "text-red-300" },
  missing: { label: "не найдено", className: "text-slate-400" },
};

const CITE_RE = /\[(\d{1,3})\]/g;

/** Plain text with `[n]` marks as footnote links (unknown numbers stay text). */
export function citeText(
  text: string,
  sources: WebSource[] | undefined,
  keyBase: number,
): ReactNode[] {
  if (!sources?.length) return [text];
  const byN = new Map(sources.map((s) => [s.n, s]));
  const out: ReactNode[] = [];
  let last = 0;
  for (const match of text.matchAll(CITE_RE)) {
    const source = byN.get(Number(match[1]));
    const start = match.index ?? 0;
    if (!source) continue;
    if (start > last) out.push(text.slice(last, start));
    const name = source.title || source.domain || source.url;
    out.push(
      <a
        key={`${keyBase}-c${start}`}
        href={source.url}
        target="_blank"
        rel="noopener noreferrer"
        title={`${name}${source.kind ? ` · ${KIND_LABEL[source.kind] ?? source.kind}` : ""}\n${source.url}`}
        aria-label={`Источник ${source.n}: ${name}`}
        className="mx-0.5 align-super text-[10px] font-semibold text-sky-300 no-underline hover:text-sky-200"
      >
        [{source.n}]
      </a>,
    );
    last = start + match[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

type Obj = Record<string, unknown>;

function payload(result: unknown): Obj | null {
  if (!result || typeof result !== "object") return null;
  const r = result as Obj;
  if (r.version === 1 && r.data && typeof r.data === "object")
    return r.data as Obj;
  if (r.result && typeof r.result === "object" && "action_id" in r)
    return r.result as Obj;
  return r;
}

function domainOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

/** Extract owner handoff URL from a computer_use.desktop_handoff tool result. */
export function extractHandoffUrl(result: unknown): {
  url: string;
  reason?: string;
} | null {
  const data = payload(result);
  if (!data) return null;
  const inner =
    data.result && typeof data.result === "object"
      ? (data.result as Obj)
      : data;
  const ownerUrl =
    typeof inner.owner_url === "string"
      ? inner.owner_url
      : typeof data.owner_url === "string"
        ? data.owner_url
        : null;
  if (!ownerUrl) return null;
  const reason =
    typeof inner.reason === "string"
      ? inner.reason
      : typeof data.reason === "string"
        ? data.reason
        : undefined;
  return { url: ownerUrl, reason };
}

/** Prominent CTA card when the agent hands off a browser session for CAPTCHA/MFA. */
export function BrowserHandoffCard({ result }: { result: unknown }) {
  const handoff = extractHandoffUrl(result);
  if (!handoff) return null;
  return (
    <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/50 bg-amber-950/40 px-3 py-2 text-xs text-amber-100">
      <div className="min-w-0">
        <div className="font-medium text-amber-200">
          Требуется участие в браузере
        </div>
        {handoff.reason && (
          <div className="text-[11px] text-amber-300/90 truncate">
            {handoff.reason}
          </div>
        )}
      </div>
      <a
        href={handoff.url}
        target="_blank"
        rel="noopener noreferrer"
        className="shrink-0 rounded-md bg-amber-500 px-2.5 py-1 text-xs font-medium text-slate-950 hover:bg-amber-400 transition-colors"
      >
        Открыть браузер →
      </a>
    </div>
  );
}

/** Compact source strip rendered beneath assistant messages with web citations. */
export function WebSourcesFooter({ sources }: { sources: WebSource[] }) {
  const [savedUrls, setSavedUrls] = useState<Record<string, string>>({});
  const [trustedUrls, setTrustedUrls] = useState<Record<string, boolean>>({});
  if (!sources.length) return null;

  async function saveToDocuments(src: WebSource) {
    setSavedUrls((prev) => ({ ...prev, [src.url]: "saving" }));
    try {
      const res = await mutFetch("/api/documents/import-url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: src.url, title: src.title || undefined }),
      });
      setSavedUrls((prev) => ({
        ...prev,
        [src.url]: res.ok ? "saved" : "error",
      }));
    } catch {
      setSavedUrls((prev) => ({ ...prev, [src.url]: "error" }));
    }
  }

  async function trustDomain(src: WebSource) {
    const dom = src.domain || domainOf(src.url);
    try {
      const res = await mutFetch("/api/memory/sources", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: src.url,
          domain: dom,
          title: src.title || dom,
          rationale: "Отмечено пользователем как надёжный источник из чата",
        }),
      });
      if (res.ok) {
        setTrustedUrls((prev) => ({ ...prev, [src.url]: true }));
      }
    } catch {
      // ignore
    }
  }

  return (
    <details className="mt-1.5 rounded-lg border border-slate-700/80 bg-slate-900/50 px-2.5 py-1.5 text-[11px] text-slate-300">
      <summary className="flex cursor-pointer list-none items-center justify-between gap-2 text-slate-400 hover:text-slate-200">
        <span>Источники ({sources.length})</span>
        <span className="truncate text-[10px] text-slate-500">
          {sources
            .slice(0, 3)
            .map((s) => s.domain || domainOf(s.url))
            .join(" · ")}
          {sources.length > 3 ? ` +${sources.length - 3}` : ""}
        </span>
      </summary>
      <ul className="mt-2 space-y-1.5 border-t border-slate-800 pt-2">
        {sources.map((s) => {
          const dom = s.domain || domainOf(s.url);
          const saveState = savedUrls[s.url];
          const isTrusted = trustedUrls[s.url];
          return (
            <li
              key={`${s.n}-${s.url}`}
              className="flex flex-wrap items-center justify-between gap-1.5"
            >
              <div className="flex min-w-0 items-baseline gap-1.5">
                <span className="font-mono text-sky-400">[{s.n}]</span>
                <a
                  href={s.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={s.url}
                  className="truncate text-sky-300 hover:underline max-w-[220px]"
                >
                  {s.title || dom}
                </a>
                <span className="text-slate-500">{dom}</span>
                {s.kind && (
                  <span className="rounded bg-slate-800 px-1 text-[10px] text-slate-300">
                    {KIND_LABEL[s.kind] ?? s.kind}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-1 shrink-0">
                <button
                  type="button"
                  disabled={saveState === "saving" || saveState === "saved"}
                  onClick={() => void saveToDocuments(s)}
                  className="rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300 hover:border-sky-500 hover:text-sky-200 disabled:opacity-60"
                  title="Сохранить страницу в библиотеку документов"
                >
                  {saveState === "saving"
                    ? "…"
                    : saveState === "saved"
                      ? "В документах ✓"
                      : saveState === "error"
                        ? "Ошибка"
                        : "В документы"}
                </button>
                <button
                  type="button"
                  disabled={isTrusted}
                  onClick={() => void trustDomain(s)}
                  className="rounded border border-slate-700 bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300 hover:border-emerald-500 hover:text-emerald-200 disabled:opacity-60"
                  title="Предложить домен в реестр доверенных источников"
                >
                  {isTrusted ? "В реестре ✓" : "+ В реестр"}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

/** Whether a tool card has web details to open. */
export function hasWebDetails(
  tool: string | undefined,
  result: unknown,
): boolean {
  if (!tool || !/^(search|computer_use)/.test(tool)) return false;
  const data = payload(result);
  return (
    !!data &&
    (Array.isArray(data.sources) ||
      Array.isArray(data.results) ||
      typeof data.url === "string")
  );
}

export function WebToolDetails({ result }: { result: unknown }) {
  const data = payload(result);
  if (!data) return null;
  const sources = (Array.isArray(data.sources) ? data.sources : []) as Obj[];
  const results = (Array.isArray(data.results) ? data.results : []) as Obj[];
  const facts = (Array.isArray(data.facts) ? data.facts : []) as Obj[];
  const queries = (Array.isArray(data.queries) ? data.queries : []) as string[];
  const single =
    !sources.length && !results.length && typeof data.url === "string"
      ? [data]
      : [];
  return (
    <div className="mt-1 space-y-2 rounded-md border border-slate-700 bg-slate-900/60 p-2 text-[11px] text-slate-300 min-w-0">
      {queries.length > 0 && (
        <p className="break-words text-slate-400">
          Запросы: {queries.slice(0, 8).join(" · ")}
        </p>
      )}
      {facts.length > 0 && (
        <table className="w-full table-fixed text-left">
          <tbody>
            {facts.map((fact, i) => {
              const values = (
                Array.isArray(fact.values) ? fact.values : []
              ) as Obj[];
              const agreement =
                AGREEMENT[String(fact.status)] ?? AGREEMENT.missing;
              return (
                <tr key={i} className="align-top border-t border-slate-800">
                  <td className="w-1/3 break-words pr-2">
                    {String(fact.name)}
                  </td>
                  <td className="break-words pr-2">
                    {values.length
                      ? values
                          .map(
                            (v) =>
                              `${String(v.value)}${v.unit && !String(v.value).includes(String(v.unit)) ? ` ${String(v.unit)}` : ""} ${((v.sources as number[]) || []).map((n) => `[${n}]`).join("")}`,
                          )
                          .join("; ")
                      : "—"}
                  </td>
                  <td className={`w-24 ${agreement.className}`}>
                    {agreement.label}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {[...sources, ...single].length > 0 && (
        <ol className="space-y-1">
          {[...sources, ...single].map((s, i) => {
            const url = String(s.url ?? s.final_url ?? "");
            const status = String(s.read_status ?? "ok");
            return (
              <li
                key={i}
                className="flex min-w-0 flex-wrap items-baseline gap-x-1.5"
              >
                <span className="font-mono text-slate-500">
                  {s.cite_as ? String(s.cite_as) : `${i + 1}.`}
                </span>
                <a
                  href={url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="min-w-0 max-w-full truncate text-sky-300 hover:underline"
                  title={url}
                >
                  {String(s.title || domainOf(url))}
                </a>
                <span className="text-slate-500">{domainOf(url)}</span>
                {typeof s.kind === "string" && (
                  <span className="rounded bg-slate-800 px-1 text-slate-300">
                    {KIND_LABEL[s.kind] ?? s.kind}
                  </span>
                )}
                {s.trusted === true && (
                  <span className="rounded bg-emerald-900/50 px-1 text-emerald-300">
                    в реестре
                  </span>
                )}
                <span
                  className={
                    status === "ok" ? "text-emerald-400" : "text-amber-300"
                  }
                >
                  {STATUS_LABEL[status] ?? status}
                  {s.challenge ? ` (${String(s.challenge)})` : ""}
                </span>
                {typeof s.duplicate_of === "number" && (
                  <span className="text-slate-500">
                    копия [{s.duplicate_of}]
                  </span>
                )}
              </li>
            );
          })}
        </ol>
      )}
      {results.length > 0 && (
        <ol className="space-y-0.5">
          {results.slice(0, 10).map((r, i) => (
            <li key={i} className="min-w-0 truncate">
              <a
                href={String(r.url)}
                target="_blank"
                rel="noopener noreferrer"
                className="text-sky-300 hover:underline"
                title={String(r.url)}
              >
                {String(r.title || r.url)}
              </a>{" "}
              <span className="text-slate-500">{domainOf(String(r.url))}</span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
