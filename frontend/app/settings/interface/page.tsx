"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  isNative,
  getServerConfig,
  clearServerConfig,
  checkForUpdate,
  installUpdate,
  getAppVersion,
} from "@/lib/native-bridge";
import AppLockSettings from "@/components/mobile/AppLockSettings";
import { useAgentName } from "@/lib/agent-name";
import { apiFetch, mutFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import {
  GpuBarToggleCard,
  SectionCard,
  SettingsPageHeader,
} from "@/components/settings/settings-ui";
import { AppearanceStudioCard } from "@/components/ui/appearance-controls";

interface PushDevice {
  id: string;
  platform: string;
  app_version: string | null;
  enabled: boolean;
  last_seen_at: string | null;
  created_at: string;
}

interface UnlockCred {
  id: string;
  handle: string;
  method: string;
  label: string | null;
  platform: string;
  app_version: string | null;
  created_at: string | null;
  last_used_at: string | null;
}

function fmtDate(iso: string | null): string {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("ru-RU", {
    timeZone: tz(),
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export default function InterfaceSettingsPage() {
  const agentName = useAgentName();
  const [native, setNative] = useState(false);
  const [serverUrl, setServerUrl] = useState<string | null>(null);
  const [appVersion, setAppVersion] = useState<string | null>(null);
  const [updateState, setUpdateState] = useState<
    "idle" | "checking" | "latest" | "available" | "installing"
  >("idle");
  const [updateVersion, setUpdateVersion] = useState<string | null>(null);
  const [updateError, setUpdateError] = useState<string | null>(null);

  const [devices, setDevices] = useState<PushDevice[]>([]);
  const [unlockCreds, setUnlockCreds] = useState<UnlockCred[]>([]);
  const [deviceMsg, setDeviceMsg] = useState<string | null>(null);
  const [testingPush, setTestingPush] = useState(false);
  const [revokingAll, setRevokingAll] = useState(false);

  const loadMobileDevices = useCallback(async () => {
    try {
      const [devRes, credRes] = await Promise.all([
        apiFetch("/api/devices"),
        apiFetch("/api/auth/device-unlock/status"),
      ]);
      if (devRes.ok) {
        const list = await devRes.json();
        if (Array.isArray(list)) setDevices(list);
      }
      if (credRes.ok) {
        const data = (await credRes.json()) as { items?: UnlockCred[] };
        if (Array.isArray(data.items)) setUnlockCreds(data.items);
      }
    } catch {
      /* ignore transient fetch errors */
    }
  }, []);

  useEffect(() => {
    const isNat = isNative();
    setNative(isNat);
    void loadMobileDevices();
    if (!isNat) return;
    void getServerConfig().then(setServerUrl);
    void getAppVersion().then((v) => v?.version && setAppVersion(v.version));
  }, [loadMobileDevices]);

  async function changeServer() {
    if (
      !confirm(
        "Сменить сервер? Приложение сбросит текущую сессию, push-настройки и вернётся к экрану ввода нового адреса.",
      )
    ) {
      return;
    }
    await clearServerConfig();
  }

  async function checkUpdates() {
    setUpdateState("checking");
    try {
      const u = await checkForUpdate();
      if (u.available) {
        setUpdateVersion(u.versionName ?? null);
        setUpdateState("available");
      } else {
        setUpdateState("latest");
      }
    } catch {
      setUpdateState("idle");
    }
  }

  async function applyUpdate() {
    setUpdateState("installing");
    setUpdateError(null);
    try {
      await installUpdate();
    } catch (e) {
      setUpdateError(
        e instanceof Error ? e.message : String(e || "Не удалось установить обновление"),
      );
    } finally {
      setUpdateState("available");
    }
  }

  async function testPush() {
    setTestingPush(true);
    setDeviceMsg(null);
    try {
      const r = await mutFetch("/api/devices/test-push", { method: "POST" });
      if (!r.ok) {
        setDeviceMsg("Не удалось отправить тестовое уведомление.");
        return;
      }
      const d = (await r.json()) as {
        sent?: number;
        ntfy_enabled?: boolean;
        detail?: string;
      };
      if (d.detail) setDeviceMsg(d.detail);
      else if (!d.ntfy_enabled)
        setDeviceMsg("Push-сервер ntfy отключён в настройках сервера.");
      else
        setDeviceMsg(`Тестовый push отправлен (${d.sent ?? 0} устр.).`);
    } finally {
      setTestingPush(false);
    }
  }

  async function unlinkDevice(id: string) {
    const r = await mutFetch(`/api/devices/${id}`, { method: "DELETE" });
    if (r.ok) {
      setDevices((prev) => prev.filter((d) => d.id !== id));
      setDeviceMsg("Устройство отвязано от push-уведомлений.");
    }
  }

  async function revokeUnlock(handle: string) {
    const r = await mutFetch("/api/auth/device-unlock/revoke", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ handle }),
    });
    if (r.ok) {
      setUnlockCreds((prev) => prev.filter((c) => c.handle !== handle));
      setDeviceMsg("Быстрый вход для устройства отозван.");
    }
  }

  async function revokeAllMobileSessions() {
    if (
      !confirm(
        "Завершить все мобильные сессии и отозвать все ключи быстрого входа (отпечаток/PIN)? Потребуется войти заново.",
      )
    ) {
      return;
    }
    setRevokingAll(true);
    setDeviceMsg(null);
    try {
      const r = await mutFetch("/api/auth/revoke-my-sessions", {
        method: "POST",
      });
      if (r.ok) {
        setUnlockCreds([]);
        setDeviceMsg("Все мобильные сессии и ключи быстрого входа отозваны.");
      } else {
        setDeviceMsg("Не удалось отозвать сессии.");
      }
    } finally {
      setRevokingAll(false);
    }
  }

  return (
    <div className="max-w-3xl space-y-6">
      <SettingsPageHeader
        title="Интерфейс и приложение"
        subtitle="Темы оформления, шрифты, масштаб интерфейса, установка Android-приложения и управление привязанными мобильными устройствами."
      />

      <AppearanceStudioCard />

      <GpuBarToggleCard />

      <SectionCard
        title="Мобильное приложение AI-DOCS"
        subtitle="Установите приложение на Android, чтобы получать push-уведомления, снимать документы камерой, сканировать цеховые QR-коды и принимать файлы из других приложений."
      >
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-3">
            <a
              href="/get-app"
              className="inline-flex min-h-10 items-center gap-2 rounded-lg bg-sky-600 px-3.5 py-2 text-sm font-medium text-white hover:bg-sky-500"
            >
              Установить Android APK (QR) →
            </a>
            <Link
              href="/auth/qr-login"
              className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-slate-600 bg-slate-800 px-3.5 py-2 text-sm font-medium text-slate-100 hover:bg-slate-700"
            >
              Войти на телефоне по QR-коду →
            </Link>
          </div>

          {native && (
            <>
              <div className="flex items-center justify-between gap-2 border-t border-slate-700 pt-4">
                <div className="min-w-0">
                  <div className="text-sm font-medium text-slate-200">
                    Сервер
                  </div>
                  <div className="truncate text-xs text-slate-400">
                    {serverUrl ?? "не задан"}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void changeServer()}
                  className="shrink-0 rounded-md border border-slate-600 px-3 py-1.5 text-sm font-medium text-slate-200 hover:bg-slate-700"
                >
                  Сменить
                </button>
              </div>

              <AppLockSettings />

              <div className="flex items-center justify-between gap-2 border-t border-slate-700 pt-4">
                <div className="min-w-0">
                  <div className="text-sm font-medium text-slate-200">
                    Обновления приложения
                  </div>
                  <div className="truncate text-xs text-slate-400">
                    {appVersion
                      ? `Текущая версия: ${appVersion}`
                      : "Версия неизвестна"}
                    {updateState === "latest" && " · установлена последняя"}
                    {updateState === "available" &&
                      ` · доступна ${updateVersion ?? "новая"}`}
                  </div>
                  {updateError && (
                    <div className="mt-1 text-xs text-red-400">
                      {updateError}{" "}
                      <a
                        href="/download/latest.apk"
                        className="underline text-sky-400"
                      >
                        Скачать APK напрямую
                      </a>
                    </div>
                  )}
                </div>
                {updateState === "available" || updateState === "installing" ? (
                  <button
                    type="button"
                    onClick={() => void applyUpdate()}
                    disabled={updateState === "installing"}
                    className="shrink-0 rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white disabled:opacity-60"
                  >
                    {updateState === "installing" ? "Загрузка…" : "Обновить"}
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => void checkUpdates()}
                    disabled={updateState === "checking"}
                    className="shrink-0 rounded-md border border-slate-600 px-3 py-1.5 text-sm font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-60"
                  >
                    {updateState === "checking" ? "Проверяю…" : "Проверить"}
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      </SectionCard>

      <SectionCard
        title="Привязанные устройства и мобильные сессии"
        subtitle="Управляйте push-подписками, ключами быстрого входа (биометрия/PIN) и активными мобильными сессиями."
      >
        <div className="space-y-4">
          {deviceMsg && (
            <div className="rounded-lg border border-sky-700/60 bg-sky-950/40 px-3 py-2 text-xs text-sky-200">
              {deviceMsg}
            </div>
          )}

          {/* Push devices */}
          <div className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm font-medium text-slate-200">
                Push-устройства ({devices.length})
              </div>
              {devices.length > 0 && (
                <button
                  type="button"
                  onClick={() => void testPush()}
                  disabled={testingPush}
                  className="rounded-md border border-slate-600 px-2.5 py-1 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                >
                  {testingPush ? "Отправка…" : "Проверить push"}
                </button>
              )}
            </div>
            {devices.length === 0 ? (
              <p className="text-xs text-slate-400">
                Нет подключённых мобильных устройств для push-уведомлений.
              </p>
            ) : (
              <ul className="divide-y divide-slate-800 rounded-lg border border-slate-700/80">
                {devices.map((d) => (
                  <li
                    key={d.id}
                    className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="font-medium text-slate-200">
                        {d.platform.toUpperCase()}
                        {d.app_version ? ` · v${d.app_version}` : ""}
                      </div>
                      <div className="text-slate-400">
                        Активность: {fmtDate(d.last_seen_at ?? d.created_at)}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => void unlinkDevice(d.id)}
                      className="rounded px-2 py-1 text-xs text-red-400 hover:bg-red-950/50"
                    >
                      Отвязать
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          {/* Quick-login keys */}
          <div className="space-y-2 border-t border-slate-700/80 pt-3">
            <div className="text-sm font-medium text-slate-200">
              Ключи быстрого входа ({unlockCreds.length})
            </div>
            {unlockCreds.length === 0 ? (
              <p className="text-xs text-slate-400">
                Быстрый вход по отпечатку или PIN не настроен ни на одном устройстве.
              </p>
            ) : (
              <ul className="divide-y divide-slate-800 rounded-lg border border-slate-700/80">
                {unlockCreds.map((c) => (
                  <li
                    key={c.id}
                    className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="font-medium text-slate-200">
                        {c.method === "pin" ? "PIN-код" : "Биометрия"} ·{" "}
                        {c.platform.toUpperCase()}
                        {c.app_version ? ` v${c.app_version}` : ""}
                      </div>
                      <div className="text-slate-400">
                        Последний вход: {fmtDate(c.last_used_at ?? c.created_at)}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => void revokeUnlock(c.handle)}
                      className="rounded px-2 py-1 text-xs text-red-400 hover:bg-red-950/50"
                    >
                      Отозвать
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="border-t border-slate-700/80 pt-3">
            <button
              type="button"
              onClick={() => void revokeAllMobileSessions()}
              disabled={revokingAll}
              className="rounded-lg border border-red-700/70 bg-red-950/30 px-3.5 py-2 text-xs font-medium text-red-300 hover:bg-red-950/60 disabled:opacity-50"
            >
              {revokingAll
                ? "Отзыв сессий…"
                : "Выйти на всех мобильных устройствах"}
            </button>
          </div>
        </div>
      </SectionCard>

      <SectionCard title="О системе">
        <div className="space-y-1 text-sm">
          <p className="font-medium text-slate-200">
            AI Manufacturing Workspace v0.1.0
          </p>
          <p className="text-slate-400">
            AI-сотрудник: {agentName} · Backend: FastAPI · AI: Ollama / Strata /
            OpenRouter / Anthropic
          </p>
          <p className="mt-2 text-xs text-slate-400">
            Настройки сохраняются в PostgreSQL / Redis.
          </p>
        </div>
      </SectionCard>
    </div>
  );
}
