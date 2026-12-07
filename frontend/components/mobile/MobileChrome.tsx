"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import {
  checkForUpdate,
  consumePendingPath,
  consumeSharedIntent,
  installUpdate,
  isNative,
  registerForPush,
  subscribeUpdateProgress,
  type UpdateInfo,
  type UpdateProgress,
} from "@/lib/native-bridge";
import { setPendingShare } from "@/lib/mobile-share-store";
import { BiometricGate } from "@/components/mobile/BiometricGate";
import { QuickLoginPrompt } from "@/components/mobile/QuickLoginPrompt";

const APP_VERSION = process.env.NEXT_PUBLIC_APP_VERSION ?? undefined;

function formatMb(bytes: number): string {
  return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
}

function humanizeUpdateError(raw: string): string {
  if (/Downloaded APK signature does not match/i.test(raw)) {
    return "Подпись APK не совпала с установленной версией. Скачайте APK напрямую по ссылке справа (если Android сообщит о конфликте — удалите старую версию и установите новую).";
  }
  if (/Update manifest signature does not match/i.test(raw)) {
    return "Подпись манифеста обновления не совпадает с ключом установленного приложения. Скачайте APK напрямую.";
  }
  if (/Update manifest is not signed/i.test(raw)) {
    return "Манифест обновления на сервере не подписан.";
  }
  if (/Checksum mismatch/i.test(raw)) {
    return "Файл повредился при загрузке (контрольная сумма не совпала). Нажмите «Повторить».";
  }
  return raw;
}

/**
 * Native-shell-only chrome: push registration, app-update check/banner with
 * download progress & error surfacing, biometric lock, shared-file intake,
 * push deep-links. Renders nothing in a desktop browser.
 */
export function MobileChrome() {
  const [native, setNative] = useState(false);
  const [update, setUpdate] = useState<UpdateInfo | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [progress, setProgress] = useState<UpdateProgress | null>(null);
  const [installError, setInstallError] = useState<string | null>(null);
  const router = useRouter();

  const runUpdateCheck = useCallback(async () => {
    try {
      const u = await checkForUpdate();
      if (u.available) {
        setUpdate(u);
        setDismissed(false);
      }
    } catch {
      /* ignore */
    }
  }, []);

  useEffect(() => {
    if (!isNative()) return;
    setNative(true);
    document.documentElement.classList.add("is-native");

    void registerForPush(APP_VERSION);
    void runUpdateCheck();

    // Files or text shared from other apps (Email/Telegram/MAX…) → confirmation screen.
    void (async () => {
      const shared = await consumeSharedIntent();
      if (
        shared &&
        (shared.files.length > 0 || (shared.text && shared.text.trim().length > 0))
      ) {
        setPendingShare(shared);
        router.push("/mobile/share");
      }
    })();

    // Deep-link path stashed by a push tap during cold start.
    void (async () => {
      const path = await consumePendingPath();
      if (path && path.startsWith("/")) router.push(path);
    })();
  }, [router, runUpdateCheck]);

  // Re-check for updates each time the app comes back to the foreground.
  useEffect(() => {
    if (!native) return;
    function onVisible() {
      if (document.visibilityState === "visible") void runUpdateCheck();
    }
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [native, runUpdateCheck]);

  async function doInstall() {
    if (installing) return;
    setInstalling(true);
    setInstallError(null);
    setProgress(null);
    const unsub = subscribeUpdateProgress((p) => setProgress(p));
    try {
      await installUpdate();
    } catch (e) {
      const msg =
        e instanceof Error
          ? e.message
          : typeof e === "object" && e !== null && "message" in e
            ? String((e as { message?: unknown }).message)
            : String(e || "Не удалось установить обновление");
      setInstallError(humanizeUpdateError(msg));
    } finally {
      unsub();
      setInstalling(false);
    }
  }

  if (!native) return null;

  const pct = progress && progress.percent >= 0 ? progress.percent : null;

  return (
    <>
      <BiometricGate />
      <QuickLoginPrompt />

      {update && !dismissed && (
        <div
          className="fixed inset-x-0 top-0 z-[60] bg-sky-700 px-3.5 py-2.5 text-sm text-white shadow-lg"
          style={{ paddingTop: "calc(0.6rem + env(safe-area-inset-top))" }}
        >
          <div className="flex items-center gap-2">
            <span className="min-w-0 flex-1 font-medium truncate">
              Доступно обновление
              {update.versionName ? ` ${update.versionName}` : ""}
            </span>
            <button
              type="button"
              onClick={() => void doInstall()}
              disabled={installing}
              className="shrink-0 rounded-md bg-white/20 px-3 py-1.5 text-xs font-semibold hover:bg-white/30 disabled:opacity-70"
            >
              {installing
                ? pct != null
                  ? `${pct}%`
                  : "Загрузка…"
                : installError
                  ? "Повторить"
                  : "Обновить"}
            </button>
            <button
              type="button"
              onClick={() => setDismissed(true)}
              disabled={installing}
              className="px-1.5 text-white/80 disabled:opacity-40"
              aria-label="Позже"
            >
              ✕
            </button>
          </div>

          {installing && (
            <div className="mt-2 space-y-1">
              <div className="h-1.5 w-full overflow-hidden rounded-full bg-white/20">
                {pct != null ? (
                  <div
                    className="h-full bg-white transition-all duration-200"
                    style={{ width: `${pct}%` }}
                  />
                ) : (
                  <div className="h-full w-1/3 animate-pulse rounded-full bg-white/90" />
                )}
              </div>
              <p className="text-[11px] text-white/90">
                {progress && progress.downloaded > 0
                  ? `Скачивание APK: ${formatMb(progress.downloaded)}${
                      progress.total > 0 ? ` из ${formatMb(progress.total)}` : ""
                    }…`
                  : "Скачивание APK… Не закрывайте приложение, после загрузки откроется установщик Android."}
              </p>
            </div>
          )}

          {installError && !installing && (
            <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 rounded bg-black/25 px-2.5 py-1.5 text-xs">
              <span className="text-amber-100">{installError}</span>
              <a
                href="/download/latest.apk"
                download={`AI-DOCS_${update.versionName ?? "latest"}.apk`}
                className="shrink-0 underline font-medium text-white"
              >
                Скачать APK напрямую →
              </a>
            </div>
          )}

          {!installing && !installError && update.changelog && (
            <p className="mt-0.5 line-clamp-2 text-xs text-white/85">
              {update.changelog}
            </p>
          )}
        </div>
      )}
    </>
  );
}
