"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { csrfHeaders } from "@/lib/auth";
import {
  btn,
  card,
  cardHeader as cardH,
} from "@/components/ui/primitives/tokens";

const API = getApiBaseUrl();
const btnSecondary = `${btn} bg-slate-700 hover:bg-slate-600 text-slate-200`;

/**
 * Полная цепочка моделей каждой задачи.
 *
 * Экран назначения показывает по слоту одну — назначенную — модель. Остальная
 * часть цепочки фолбэков невидима, поэтому мусор в ней может лежать годами:
 * так после перехода gemma4 → qwen3.8 ссылки на gemma4 остались у большинства
 * задач. Пока голова цепочки жива, это не проявляется; как только она
 * недоступна, каждая попытка фолбэка стоит запроса к несуществующей модели.
 */
interface ChainEntry {
  key: string;
  provider_model: string | null;
  provider: string | null;
  availability: "available" | "missing" | "unknown" | "not_in_catalog";
  is_primary: boolean;
}

interface ChainRow {
  task: string;
  models: ChainEntry[];
  dead: number;
}

const AVAIL_LABEL: Record<ChainEntry["availability"], string> = {
  available: "есть на узле",
  missing: "модели нет на узле",
  unknown: "узел не ответил — неизвестно",
  not_in_catalog: "ключа нет в каталоге",
};

export function RoutingChains() {
  const [rows, setRows] = useState<ChainRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  // msg показывался всегда зелёным — сообщение об ошибке выглядело успехом.
  const [msgIsError, setMsgIsError] = useState(false);
  const [open, setOpen] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/providers/routing-health`, {
        credentials: "include",
      });
      if (r.ok) {
        // Ответ обязан быть массивом: объект вместо него ронял весь экран
        // моделей на `rows.reduce` — вместо строки о цепочках человек видел
        // белую страницу.
        const raw: unknown = await r.json();
        setRows(Array.isArray(raw) ? (raw as ChainRow[]) : []);
      }
    } catch (e) {
      // Цепочки — справочная панель на экране назначения: без неё назначать
      // модели можно, поэтому падать не из-за чего. Но и молчать нельзя —
      // пустой список читается как «мёртвых звеньев нет».
      setRows([]);
      setMsgIsError(true);
      setMsg(`Цепочки не загружены: ${String(e)}`);
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const prune = async () => {
    setBusy(true);
    setMsg(null);
    setMsgIsError(false);
    try {
      const r = await fetch(`${API}/api/providers/routing-health/prune`, {
        method: "POST",
        headers: { ...(await csrfHeaders()) },
        credentials: "include",
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok) {
        const failed = Object.keys(d.failed ?? {}).length;
        setMsg(
          failed
            ? `Убрано звеньев: ${d.total ?? 0}; не удалось у задач: ${failed}`
            : `Убрано звеньев: ${d.total ?? 0}`,
        );
        await load();
      } else {
        setMsgIsError(true);
        setMsg(`Ошибка: ${d.detail || r.status}`);
      }
    } catch (e) {
      setMsgIsError(true);
      setMsg(`Ошибка: ${e}`);
    } finally {
      setBusy(false);
    }
  };

  const dead = rows.reduce((n, r) => n + r.dead, 0);

  return (
    <div className="rounded-lg border border-slate-700 bg-slate-900/40 p-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold text-slate-200">
            Цепочки моделей по задачам
          </h3>
          <p className="mt-1 text-xs text-slate-400">
            Выше показана активная модель задачи (models[0]). Автоматический
            перебор запасных моделей отключён (кроме явного второго шага
            ocr_large), чтобы исключить тихую подмену провайдера.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {msg && (
            <span
              className={`text-xs ${msgIsError ? "text-red-400" : "text-emerald-400"}`}
            >
              {msg}
            </span>
          )}
          {dead > 0 && (
            <button
              className={`${btnSecondary} text-xs`}
              disabled={busy}
              onClick={prune}
              title="Убрать из цепочек модели, которых нет на узлах. Назначенную модель не трогает."
            >
              {busy ? "…" : `Убрать мёртвые (${dead})`}
            </button>
          )}
          <button
            className={`${btnSecondary} text-xs`}
            onClick={() => setOpen((o) => !o)}
          >
            {open ? "Свернуть" : "Показать"}
          </button>
        </div>
      </div>

      {loading ? (
        <p className="mt-3 text-xs text-slate-400">Загрузка…</p>
      ) : dead > 0 ? (
        <p className="mt-3 text-xs text-amber-400">
          Недоступных записей в списках: {dead}. На основную модель они не
          влияют, но мешают ручному переключению — их можно очистить.
        </p>
      ) : (
        <p className="mt-3 text-xs text-emerald-400">
          Мёртвых звеньев нет.
        </p>
      )}

      {open && (
        <div className="mt-3 space-y-3">
          {rows.map((r) => (
            <div key={r.task} className="text-xs">
              <div className="font-mono text-slate-300">{r.task}</div>
              <ul className="mt-0.5 space-y-0.5">
                {r.models.map((m) => (
                  <li
                    key={m.key}
                    className={`flex items-center gap-2 ${
                      m.availability === "available"
                        ? "text-slate-400"
                        : m.availability === "unknown"
                          ? "text-slate-400"
                          : "text-amber-400"
                    }`}
                  >
                    <span className="w-3 shrink-0">
                      {m.is_primary ? "★" : "·"}
                    </span>
                    <span className="truncate font-mono">
                      {m.provider_model || m.key}
                    </span>
                    <span className="shrink-0 text-[11px] text-slate-400">
                      {AVAIL_LABEL[m.availability]}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
