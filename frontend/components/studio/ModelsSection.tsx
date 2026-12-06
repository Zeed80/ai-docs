"use client";

import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";

import { getApiBaseUrl } from "@/lib/api-base";
import { apiFetch, mutFetch } from "@/lib/auth";

const ADMIN = `${getApiBaseUrl()}/api/comfyui-admin`;

interface StorageDisk {
  id: "primary" | "extra";
  label: string;
  mount: string;
  total_gb: number | null;
  free_gb: number | null;
  used_gb: number | null;
  available: boolean;
  reason: string | null;
}

interface Recommended {
  filename: string;
  label: string;
  operation: string;
  vram: string;
  why: string;
  installed: boolean;
  storage_disk?: "primary" | "extra" | null;
  available_to_download: boolean;
  size?: string | null;
  type?: string | null;
}

interface ModelsResponse {
  online: boolean;
  error?: string;
  installed: Record<string, string[]>;
  recommended: Recommended[];
  storage_disks?: StorageDisk[];
  file_disks?: Record<string, "primary" | "extra">;
}

interface QueueStatus {
  total_count: number;
  done_count: number;
  in_progress_count: number;
  is_processing: boolean;
}

export default function ModelsSection() {
  const t = useTranslations("studio.models");
  const [data, setData] = useState<ModelsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [queue, setQueue] = useState<QueueStatus | null>(null);
  const [targetDisk, setTargetDisk] = useState<"primary" | "extra">("primary");
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const extraAvailable =
    data?.storage_disks?.find((d) => d.id === "extra")?.available ?? false;
  const effectiveDisk: "primary" | "extra" =
    targetDisk === "extra" && !extraAvailable ? "primary" : targetDisk;

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiFetch(`${ADMIN}/models`);
      setData(await res.json());
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const pollQueue = useCallback(async () => {
    try {
      const res = await apiFetch(`${ADMIN}/models/install-status`);
      const q: QueueStatus = await res.json();
      setQueue(q);
      if (!q.is_processing) {
        if (pollRef.current) {
          clearInterval(pollRef.current);
          pollRef.current = null;
        }
        await load();
      }
    } catch {
      /* ignore transient */
    }
  }, [load]);

  async function install(filename: string) {
    setBusy(filename);
    setErr(null);
    try {
      const res = await mutFetch(`${ADMIN}/models/install`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename, storage: effectiveDisk }),
      });
      if (!res.ok) {
        const b = await res.json().catch(() => ({}));
        throw new Error(b?.detail || `HTTP ${res.status}`);
      }
      if (!pollRef.current) {
        pollRef.current = setInterval(pollQueue, 3000);
      }
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setBusy(null);
    }
  }

  useEffect(
    () => () => {
      if (pollRef.current) clearInterval(pollRef.current);
    },
    [],
  );

  const installedCount = data
    ? Object.values(data.installed).reduce((n, arr) => n + arr.length, 0)
    : 0;

  return (
    <section className="rounded-lg border border-border p-4 space-y-3">
      <div className="flex items-center justify-between">
        <h3 className="font-medium">{t("title")}</h3>
        <button
          onClick={load}
          className="text-xs text-muted-foreground hover:text-foreground"
        >
          {t("refresh")}
        </button>
      </div>

      {loading ? (
        <p className="text-sm text-muted-foreground">{t("loading")}</p>
      ) : !data?.online ? (
        <p className="text-sm text-amber-500">
          {t("offline", { error: data?.error ?? "" })}
        </p>
      ) : (
        <>
          <p className="text-xs text-muted-foreground">
            {t("installed_summary", { count: installedCount })}
          </p>

          {data.storage_disks && data.storage_disks.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 text-xs">
              <span className="text-muted-foreground">{t("disk_target")}</span>
              {data.storage_disks.map((d) => {
                const active = effectiveDisk === d.id;
                return (
                  <button
                    key={d.id}
                    type="button"
                    disabled={!d.available || !!busy || (queue?.is_processing ?? false)}
                    title={d.reason ?? `${d.label} (${d.mount})`}
                    onClick={() => setTargetDisk(d.id)}
                    className={`px-2 py-1 rounded border text-[11px] transition-colors ${
                      active
                        ? "border-primary bg-primary/15 text-foreground"
                        : "border-border text-muted-foreground hover:text-foreground"
                    } disabled:opacity-45 disabled:cursor-not-allowed`}
                  >
                    {d.id === "extra" ? t("disk_extra") : t("disk_primary")}
                    {d.available && d.free_gb != null
                      ? ` · ${t("disk_free", { gb: Math.round(d.free_gb) })}`
                      : ` · ${t("disk_unavailable")}`}
                  </button>
                );
              })}
            </div>
          )}

          {queue && queue.is_processing && (
            <div className="text-xs text-sky-500">
              {t("downloading", {
                done: queue.done_count,
                total: queue.total_count,
              })}
            </div>
          )}

          <ul className="space-y-2">
            {data.recommended.map((m) => (
              <li
                key={m.filename}
                className="flex items-start justify-between gap-3 rounded border border-border px-3 py-2"
              >
                <div className="min-w-0">
                  <div className="text-sm font-medium">{m.label}</div>
                  <div className="text-xs text-muted-foreground">{m.why}</div>
                  <div className="text-[11px] text-muted-foreground/80 mt-0.5">
                    {m.filename} · {m.vram}
                    {m.size ? ` · ${m.size}` : ""}
                  </div>
                </div>
                <div className="shrink-0">
                  {m.installed ? (
                    <span className="inline-flex items-center gap-1.5 text-xs text-emerald-500">
                      {m.storage_disk && (
                        <span className="text-[10px] px-1.5 py-0.5 rounded border border-border text-muted-foreground">
                          {m.storage_disk === "extra"
                            ? t("disk_badge_extra")
                            : t("disk_badge_primary")}
                        </span>
                      )}
                      {t("installed_check")}
                    </span>
                  ) : m.available_to_download ? (
                    <button
                      disabled={!!busy || (queue?.is_processing ?? false)}
                      onClick={() => install(m.filename)}
                      className="px-2.5 py-1 rounded bg-primary text-primary-foreground text-xs disabled:opacity-50"
                    >
                      {busy === m.filename ? "…" : t("download")}
                    </button>
                  ) : (
                    <span className="text-xs text-muted-foreground">
                      {t("not_in_catalog")}
                    </span>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </>
      )}
      {err && <div className="text-sm text-red-500">{err}</div>}
    </section>
  );
}
