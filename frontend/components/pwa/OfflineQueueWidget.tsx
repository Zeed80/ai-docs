"use client";

import { useCallback, useEffect, useState } from "react";
import {
  getQueuedUploads,
  flushQueue,
  removeFromQueue,
  subscribeOfflineQueue,
  type QueuedUpload,
} from "@/lib/offline-queue";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";

const API = getApiBaseUrl();

type QueueMeta = Omit<QueuedUpload, "data">;

export function OfflineQueueWidget() {
  const [items, setItems] = useState<QueueMeta[]>([]);
  const [online, setOnline] = useState(true);
  const [expanded, setExpanded] = useState(false);
  const [flushing, setFlushing] = useState(false);
  const [lastResult, setLastResult] = useState<{
    flushed: number;
    failed: number;
  } | null>(null);

  const refresh = useCallback(() => {
    getQueuedUploads()
      .then((list) => setItems(list))
      .catch(() => setItems([]));
  }, []);

  useEffect(() => {
    setOnline(typeof navigator !== "undefined" ? navigator.onLine : true);

    const handleOnline = () => {
      setOnline(true);
      refresh();
    };
    const handleOffline = () => {
      setOnline(false);
      refresh();
    };
    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    const unsub = subscribeOfflineQueue(refresh);
    refresh();
    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
      unsub();
    };
  }, [refresh]);

  const flush = async () => {
    if (!online || flushing) return;
    setFlushing(true);
    try {
      const result = await flushQueue(async (entry) => {
        const blob = new Blob([entry.data], { type: entry.mime });
        const fd = new FormData();
        fd.append("file", blob, entry.filename);
        if (entry.source) fd.append("source_channel", entry.source);
        if (entry.requestedDocType) {
          fd.append("requested_doc_type", entry.requestedDocType);
        }
        const r = await mutFetch(`${API}/api/documents/ingest`, {
          method: "POST",
          body: fd,
        });
        if (!r.ok) throw new Error("upload failed");
      });
      setLastResult(result);
      refresh();
      setTimeout(() => setLastResult(null), 4000);
    } finally {
      setFlushing(false);
    }
  };

  const removeItem = async (id: string) => {
    await removeFromQueue(id);
    refresh();
  };

  if (items.length === 0) return null;

  return (
    <div
      className="fixed right-3 left-3 sm:left-auto sm:w-80 z-40 rounded-xl border border-amber-500/50 bg-slate-900/95 shadow-2xl backdrop-blur text-sm text-slate-200"
      style={{
        bottom: "calc(4.75rem + env(safe-area-inset-bottom))",
      }}
    >
      <div className="flex items-center gap-2.5 px-3.5 py-2.5">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="min-w-0 flex-1 text-left"
        >
          <div className="flex items-center gap-1.5 text-xs font-semibold text-white">
            <span
              className={`h-2 w-2 rounded-full ${
                online ? "bg-amber-400" : "bg-red-400"
              }`}
            />
            <span>
              {online ? "Очередь загрузки" : "Офлайн · ожидает отправки"}
            </span>
            <span className="text-[10px] text-slate-400">
              {expanded ? "▲" : "▼"}
            </span>
          </div>
          <div className="text-xs text-slate-400">
            Файлов в очереди: {items.length}
          </div>
          {lastResult && (
            <div className="mt-0.5 text-xs text-green-400">
              ✓ {lastResult.flushed} отправлено
              {lastResult.failed > 0 && (
                <span className="ml-1 text-red-400">
                  · {lastResult.failed} ошибок
                </span>
              )}
            </div>
          )}
        </button>

        {online && (
          <button
            type="button"
            onClick={() => void flush()}
            disabled={flushing}
            className="shrink-0 rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-amber-500 disabled:opacity-50"
          >
            {flushing ? "…" : "Отправить"}
          </button>
        )}
      </div>

      {expanded && (
        <ul className="max-h-44 divide-y divide-slate-800 overflow-y-auto border-t border-slate-800 px-3 py-1.5 text-xs">
          {items.map((item) => (
            <li
              key={item.id}
              className="flex items-center justify-between gap-2 py-1.5"
            >
              <span className="min-w-0 flex-1 truncate text-slate-300">
                {item.filename}
              </span>
              <button
                type="button"
                onClick={() => void removeItem(item.id)}
                aria-label={`Удалить ${item.filename} из очереди`}
                className="shrink-0 rounded px-1.5 py-0.5 text-[11px] text-slate-400 hover:bg-slate-800 hover:text-red-400"
              >
                Удалить
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
