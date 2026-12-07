"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import QRCode from "qrcode";
import { apiFetch, mutFetch } from "@/lib/auth";

/**
 * Authenticated desktop page that shows a QR code for logging a phone in.
 * The phone scans it (in the app's login screen) and is signed in without typing
 * credentials. Polls /api/auth/qr-login/status so the desktop immediately confirms
 * when the phone has successfully connected.
 */
export default function QrLoginPage() {
  const [qr, setQr] = useState<string | null>(null);
  const [tokenHash, setTokenHash] = useState<string | null>(null);
  const [redeemed, setRedeemed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [secondsLeft, setSecondsLeft] = useState(0);

  const refresh = useCallback(async () => {
    setError(null);
    setRedeemed(false);
    try {
      const res = await mutFetch("/api/auth/qr-login/create", {
        method: "POST",
      });
      if (!res.ok) {
        setError("Не удалось создать QR-код. Войдите заново.");
        return;
      }
      const data = (await res.json()) as {
        token: string;
        token_hash?: string;
        expires_in: number;
      };
      const url = `${window.location.origin}/auth/qr-redeem?t=${data.token}`;
      const img = await QRCode.toDataURL(url, { width: 260, margin: 1 });
      setQr(img);
      setTokenHash(data.token_hash ?? null);
      setSecondsLeft(data.expires_in);
    } catch {
      setError("Ошибка сети.");
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // Countdown + auto-refresh shortly before the token expires.
  useEffect(() => {
    if (redeemed || secondsLeft <= 0) return;
    const t = setInterval(() => {
      setSecondsLeft((s) => {
        if (s <= 1) {
          void refresh();
          return 0;
        }
        return s - 1;
      });
    }, 1000);
    return () => clearInterval(t);
  }, [secondsLeft, redeemed, refresh]);

  // Poll status every 2s so the desktop immediately confirms pairing.
  useEffect(() => {
    if (!tokenHash || redeemed) return;
    const t = setInterval(async () => {
      try {
        const res = await apiFetch(
          `/api/auth/qr-login/status?token_hash=${encodeURIComponent(tokenHash)}`,
        );
        if (!res.ok) return;
        const d = (await res.json()) as { status?: string };
        if (d.status === "redeemed") {
          setRedeemed(true);
        }
      } catch {
        /* transient poll error — next tick will retry */
      }
    }, 2000);
    return () => clearInterval(t);
  }, [tokenHash, redeemed]);

  if (redeemed) {
    return (
      <div className="mx-auto flex min-h-screen max-w-md flex-col items-center justify-center gap-5 p-6 text-slate-100 text-center">
        <div className="flex h-16 w-16 items-center justify-center rounded-full bg-emerald-600/20 text-3xl text-emerald-400 border border-emerald-500/40">
          ✓
        </div>
        <h1 className="text-xl font-semibold">Телефон успешно подключён</h1>
        <p className="max-w-sm text-sm text-slate-400">
          Вход в мобильное приложение выполнен. Вы можете управлять привязанными
          устройствами и сессиями в настройках.
        </p>
        <div className="flex flex-wrap justify-center gap-3">
          <button
            type="button"
            onClick={() => void refresh()}
            className="rounded-lg border border-slate-700 px-4 py-2.5 text-sm font-medium text-slate-200 hover:bg-slate-800"
          >
            Подключить ещё устройство
          </button>
          <Link
            href="/settings/interface"
            className="rounded-lg bg-sky-600 px-4 py-2.5 text-sm font-medium text-white hover:bg-sky-500"
          >
            Настройки устройств
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto flex min-h-screen max-w-md flex-col items-center justify-center gap-5 p-6 text-slate-100">
      <h1 className="text-xl font-semibold">Вход на телефоне по QR-коду</h1>
      <p className="max-w-sm text-center text-sm text-slate-400">
        Откройте приложение «AI-DOCS» на телефоне, нажмите «Войти по QR-коду» и
        отсканируйте этот код. Вход выполнится без ввода пароля.
      </p>

      <div className="rounded-2xl bg-white p-4">
        {qr ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img src={qr} alt="QR-код для входа" width={260} height={260} />
        ) : (
          <div className="flex h-[260px] w-[260px] items-center justify-center text-slate-400">
            …
          </div>
        )}
      </div>

      {error ? (
        <p className="text-sm text-red-400">{error}</p>
      ) : (
        <p className="text-xs text-slate-400">
          Одноразовый код · обновится через {secondsLeft} с
        </p>
      )}

      <div className="flex items-center gap-3">
        <button
          type="button"
          onClick={() => void refresh()}
          className="rounded-lg border border-slate-700 px-5 py-2.5 text-sm font-medium text-slate-200 hover:bg-slate-800"
        >
          Обновить код
        </button>
        <Link
          href="/settings/interface"
          className="text-sm text-slate-400 hover:text-slate-200"
        >
          Назад в настройки
        </Link>
      </div>
    </div>
  );
}
