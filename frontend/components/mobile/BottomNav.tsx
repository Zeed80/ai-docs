"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { isNative, pickFilesWeb, scanDocument } from "@/lib/native-bridge";
import { scanAndRouteQr } from "@/lib/mobile-qr-router";
import { documents } from "@/lib/api-client";
import { useAgentName } from "@/lib/agent-name";
import { enqueueUpload } from "@/lib/offline-queue";
import { getApiBaseUrl } from "@/lib/api-base";
import { apiFetch } from "@/lib/auth";
import { useToast } from "@/components/ui/primitives/Toast";

type Tab = { href: string; label: string; icon: React.ReactNode; badge?: number };

const DOC_TYPE_CHIPS = [
  { value: "", label: "Авто" },
  { value: "invoice", label: "Счёт" },
  { value: "waybill", label: "Накладная" },
  { value: "act", label: "Акт" },
  { value: "contract", label: "Договор" },
  { value: "drawing", label: "Чертёж" },
];

function I({ d }: { d: string }) {
  return (
    <svg
      className="h-5 w-5"
      fill="none"
      stroke="currentColor"
      viewBox="0 0 24 24"
    >
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        strokeWidth={1.8}
        d={d}
      />
    </svg>
  );
}

function useMobileBadgeCounts() {
  const { data } = useQuery<{ total: number; approval: number }>({
    queryKey: ["mobile", "inbox-badges"],
    queryFn: async () => {
      const r = await apiFetch(`${getApiBaseUrl()}/api/inbox?limit=1`);
      if (!r.ok) return { total: 0, approval: 0 };
      const d = (await r.json()) as { counts?: Record<string, number> };
      const counts = d?.counts ?? {};
      const total = Object.values(counts).reduce(
        (sum, v) => sum + (typeof v === "number" ? v : 0),
        0,
      );
      return {
        total,
        approval: typeof counts.approval === "number" ? counts.approval : 0,
      };
    },
    refetchInterval: 45_000,
    refetchIntervalInBackground: false,
  });
  return data ?? { total: 0, approval: 0 };
}

function NavLink({ tab, active }: { tab: Tab; active: boolean }) {
  return (
    <Link
      href={tab.href}
      className={clsx(
        "relative flex min-h-[52px] flex-1 flex-col items-center justify-center gap-0.5 px-1 py-1.5 text-[11px] font-medium transition-colors",
        active ? "text-sky-400" : "text-slate-400 hover:text-slate-200",
      )}
    >
      <span className="relative">
        {tab.icon}
        {tab.badge != null && tab.badge > 0 && (
          <span className="absolute -right-2.5 -top-1 flex h-4 min-w-[16px] items-center justify-center rounded-full bg-red-500 px-1 text-[9px] font-bold leading-none text-white">
            {tab.badge > 99 ? "99+" : tab.badge}
          </span>
        )}
      </span>
      <span className="truncate max-w-full">{tab.label}</span>
    </Link>
  );
}

/**
 * Bottom tab bar for the mobile shell with live inbox/approval badges and a
 * field-ready action sheet (multi-page camera capture with offline queue
 * fallback, drawing capture, visual tool catalog search, universal QR scanner,
 * and file upload).
 */
export function BottomNav() {
  const pathname = usePathname();
  const router = useRouter();
  const agentName = useAgentName();
  const toast = useToast();
  const badges = useMobileBadgeCounts();

  const [native, setNative] = useState(false);
  const [sheetOpen, setSheetOpen] = useState(false);
  const [docType, setDocType] = useState("");
  const [captured, setCaptured] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setNative(isNative());
  }, []);

  const isActive = (href: string) =>
    href === "/" ? pathname === "/" : pathname.startsWith(href);

  const leftTabs: Tab[] = [
    {
      href: "/inbox",
      label: "Входящие",
      icon: <I d="M4 4h16v10h-5l-3 3-3-3H4z" />,
      badge: badges.total,
    },
    {
      href: "/documents",
      label: "Документы",
      icon: <I d="M7 3h7l5 5v13H7z M14 3v5h5" />,
    },
  ];

  const rightTabs: Tab[] = [
    {
      href: "/approvals",
      label: "Решения",
      icon: <I d="M5 13l4 4L19 7" />,
      badge: badges.approval,
    },
    {
      href: "/assistant",
      label: agentName,
      icon: <I d="M4 5h16v11H8l-4 4z" />,
    },
  ];

  async function ingestOrQueue(
    files: File[],
    source: string,
    requestedDocType?: string,
  ) {
    if (!files.length) return;
    setBusy(true);
    let firstId: string | undefined;
    let queuedCount = 0;

    try {
      for (const f of files) {
        if (typeof navigator !== "undefined" && !navigator.onLine) {
          await enqueueUpload(f, { source, requestedDocType });
          queuedCount++;
          continue;
        }
        try {
          const res = await documents.ingest(f, source, {
            requestedDocType: requestedDocType || undefined,
          });
          firstId = firstId ?? (res?.id as string | undefined);
        } catch {
          await enqueueUpload(f, { source, requestedDocType });
          queuedCount++;
        }
      }

      setCaptured([]);
      setSheetOpen(false);

      if (queuedCount > 0 && !firstId) {
        toast.show(
          `Нет связи: ${queuedCount} файл(ов) сохранены в офлайн-очередь и отправятся при появлении сети.`,
          { tone: "info" },
        );
      } else if (queuedCount > 0 && firstId) {
        toast.show(
          `Часть файлов загружена, ещё ${queuedCount} сохранены в офлайн-очередь.`,
          { tone: "info" },
        );
        router.push(`/documents/${firstId}`);
      } else if (firstId) {
        toast.ok("Документ загружен в обработку");
        router.push(`/documents/${firstId}`);
      } else {
        router.push("/documents");
      }
    } finally {
      setBusy(false);
    }
  }

  async function takePhotoPage() {
    if (busy) return;
    const files = await scanDocument();
    if (!files.length) return;
    setCaptured((prev) => [...prev, ...files]);
  }

  async function captureDrawingNow() {
    if (busy) return;
    const files = await scanDocument();
    if (!files.length) return;
    await ingestOrQueue(files, "mobile_camera", "drawing");
  }

  async function pickLocalFiles() {
    if (busy) return;
    const files = await pickFilesWeb({ multiple: true });
    if (!files.length) return;
    await ingestOrQueue(files, "mobile_upload", docType || undefined);
  }

  async function openQrScanner() {
    setSheetOpen(false);
    const target = await scanAndRouteQr(router);
    if (!target) {
      toast.show("QR-код не распознан", { tone: "info" });
    }
  }

  return (
    <>
      <nav
        aria-label="Мобильная навигация"
        className="fixed inset-x-0 bottom-0 z-40 flex items-stretch border-t border-slate-700/90 bg-slate-900/95 backdrop-blur"
        style={{ paddingBottom: "env(safe-area-inset-bottom)" }}
      >
        {leftTabs.map((t) => (
          <NavLink key={t.href} tab={t} active={isActive(t.href)} />
        ))}

        <div className="relative flex w-16 shrink-0 items-start justify-center">
          <button
            type="button"
            onClick={() => setSheetOpen(true)}
            disabled={busy}
            aria-label="Снять документ или открыть быстрые действия"
            className="-mt-4 flex h-13 w-13 items-center justify-center rounded-full bg-sky-500 text-white shadow-lg shadow-sky-900/50 active:scale-95 disabled:opacity-60"
          >
            {busy ? (
              <svg
                className="h-6 w-6 animate-spin"
                viewBox="0 0 24 24"
                fill="none"
              >
                <circle
                  className="opacity-25"
                  cx="12"
                  cy="12"
                  r="10"
                  stroke="currentColor"
                  strokeWidth="4"
                />
                <path
                  className="opacity-75"
                  fill="currentColor"
                  d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4z"
                />
              </svg>
            ) : (
              <svg
                className="h-6 w-6"
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={1.9}
                  d="M4 7h3l2-2h6l2 2h3v12H4z"
                />
                <circle cx="12" cy="13" r="3.5" strokeWidth={1.9} />
              </svg>
            )}
          </button>
        </div>

        {rightTabs.map((t) => (
          <NavLink key={t.href} tab={t} active={isActive(t.href)} />
        ))}
      </nav>

      {/* Mobile Field Action Sheet */}
      {sheetOpen && (
        <div className="fixed inset-0 z-50 flex items-end justify-center bg-black/60 backdrop-blur-[1px]">
          <div
            className="absolute inset-0"
            onClick={() => !busy && setSheetOpen(false)}
          />
          <div
            className="relative z-10 w-full max-w-md rounded-t-2xl border-t border-slate-700 bg-slate-900 px-4 pt-3 shadow-2xl"
            style={{
              paddingBottom: "calc(1rem + env(safe-area-inset-bottom))",
            }}
          >
            <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-slate-700" />
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-semibold text-slate-100">
                Быстрое действие
              </h2>
              <button
                type="button"
                onClick={() => setSheetOpen(false)}
                disabled={busy}
                aria-label="Закрыть"
                className="flex h-9 w-9 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-200"
              >
                ✕
              </button>
            </div>

            {/* Captured multi-page queue */}
            {captured.length > 0 && (
              <div className="mb-3 rounded-xl border border-sky-500/40 bg-sky-950/30 p-3 space-y-2.5">
                <div className="flex items-center justify-between text-xs">
                  <span className="font-medium text-sky-200">
                    Отснято страниц: {captured.length}
                  </span>
                  <button
                    type="button"
                    onClick={() => setCaptured([])}
                    className="text-slate-400 hover:text-red-400"
                  >
                    Очистить
                  </button>
                </div>

                <div className="flex flex-wrap gap-1.5">
                  {DOC_TYPE_CHIPS.map((chip) => (
                    <button
                      key={chip.value}
                      type="button"
                      onClick={() => setDocType(chip.value)}
                      className={clsx(
                        "rounded-full px-2.5 py-1 text-xs font-medium border",
                        docType === chip.value
                          ? "border-sky-400 bg-sky-500/25 text-sky-100"
                          : "border-slate-700 bg-slate-800 text-slate-300",
                      )}
                    >
                      {chip.label}
                    </button>
                  ))}
                </div>

                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={() => void takePhotoPage()}
                    disabled={busy}
                    className="flex-1 min-h-11 rounded-lg border border-slate-600 bg-slate-800 px-3 py-2 text-xs font-medium text-slate-100"
                  >
                    + Ещё страница
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      void ingestOrQueue(
                        captured,
                        "mobile_camera",
                        docType || undefined,
                      )
                    }
                    disabled={busy}
                    className="flex-1 min-h-11 rounded-lg bg-sky-500 px-3 py-2 text-xs font-semibold text-white disabled:opacity-60"
                  >
                    {busy ? "Отправка…" : `Отправить (${captured.length})`}
                  </button>
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 gap-2">
              <button
                type="button"
                onClick={() => void takePhotoPage()}
                disabled={busy}
                className="flex min-h-12 items-center gap-3 rounded-xl bg-sky-600 px-3.5 py-2.5 text-left text-white hover:bg-sky-500 disabled:opacity-60"
              >
                <span className="text-xl" aria-hidden="true">
                  📸
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-semibold">
                    Снять документ / счёт
                  </span>
                  <span className="block text-[11px] text-sky-100/80">
                    Одна или несколько страниц · с офлайн-очередью
                  </span>
                </span>
              </button>

              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => void captureDrawingNow()}
                  disabled={busy}
                  className="flex min-h-12 items-center gap-2.5 rounded-xl border border-slate-700 bg-slate-800/90 px-3 py-2.5 text-left text-slate-100 hover:bg-slate-800"
                >
                  <span className="text-lg" aria-hidden="true">
                    📐
                  </span>
                  <span className="min-w-0">
                    <span className="block text-xs font-semibold">
                      Снять чертёж
                    </span>
                    <span className="block text-[10px] text-slate-400">
                      Тип «Чертёж»
                    </span>
                  </span>
                </button>

                <button
                  type="button"
                  onClick={() => {
                    setSheetOpen(false);
                    router.push("/catalogs?visual=1");
                  }}
                  className="flex min-h-12 items-center gap-2.5 rounded-xl border border-slate-700 bg-slate-800/90 px-3 py-2.5 text-left text-slate-100 hover:bg-slate-800"
                >
                  <span className="text-lg" aria-hidden="true">
                    🔎
                  </span>
                  <span className="min-w-0">
                    <span className="block text-xs font-semibold">
                      Инструмент по фото
                    </span>
                    <span className="block text-[10px] text-slate-400">
                      Визуальный каталог
                    </span>
                  </span>
                </button>

                {native && (
                  <button
                    type="button"
                    onClick={() => void openQrScanner()}
                    className="flex min-h-12 items-center gap-2.5 rounded-xl border border-slate-700 bg-slate-800/90 px-3 py-2.5 text-left text-slate-100 hover:bg-slate-800"
                  >
                    <span className="text-lg" aria-hidden="true">
                      🎛
                    </span>
                    <span className="min-w-0">
                      <span className="block text-xs font-semibold">
                        Сканер QR цеха
                      </span>
                      <span className="block text-[10px] text-slate-400">
                        Партия / документ
                      </span>
                    </span>
                  </button>
                )}

                <button
                  type="button"
                  onClick={() => void pickLocalFiles()}
                  disabled={busy}
                  className={clsx(
                    "flex min-h-12 items-center gap-2.5 rounded-xl border border-slate-700 bg-slate-800/90 px-3 py-2.5 text-left text-slate-100 hover:bg-slate-800",
                    !native && "col-span-2",
                  )}
                >
                  <span className="text-lg" aria-hidden="true">
                    📎
                  </span>
                  <span className="min-w-0">
                    <span className="block text-xs font-semibold">
                      Выбрать файл
                    </span>
                    <span className="block text-[10px] text-slate-400">
                      PDF, Excel, фото
                    </span>
                  </span>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
