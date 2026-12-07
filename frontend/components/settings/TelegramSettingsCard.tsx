"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import {
  Field,
  SectionCard,
  btnPrimary,
  btnSecondary,
  inputCls,
} from "@/components/settings/settings-ui";

const API = getApiBaseUrl();

interface TelegramStatus {
  configured: boolean;
  bot_running: boolean;
  token_masked: string;
  chat_id_masked: string;
  has_default_chat: boolean;
  allowed_users_masked: string;
  allowed_users_count: number;
  notifications_enabled: boolean;
  last_error: string | null;
}

export function TelegramSettingsCard() {
  const [tgStatus, setTgStatus] = useState<TelegramStatus | null>(null);
  const [tgEditing, setTgEditing] = useState(false);
  const [tgDraft, setTgDraft] = useState({
    bot_token: "",
    notifications_chat_id: "",
    allowed_users: "",
    notifications_enabled: false,
  });
  const [tgSaving, setTgSaving] = useState(false);
  const [tgSaved, setTgSaved] = useState(false);
  const [tgTesting, setTgTesting] = useState(false);
  const [tgRestarting, setTgRestarting] = useState(false);
  const [tgTestResult, setTgTestResult] = useState<string | null>(null);

  const loadTgStatus = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/telegram/status`, {
        credentials: "include",
      });
      setTgStatus(r.ok ? await r.json() : null);
    } catch {
      setTgStatus(null);
    }
  }, []);

  useEffect(() => {
    void loadTgStatus();
  }, [loadTgStatus]);

  async function handleTelegramRestart() {
    setTgRestarting(true);
    setTgTestResult(null);
    try {
      const r = await mutFetch(`${API}/api/telegram/restart`, {
        method: "POST",
      });
      const d = await r.json();
      setTgTestResult(
        d.bot_running
          ? "✅ Бот запущен"
          : `❌ ${d.last_error || "Не удалось запустить"}`,
      );
      await loadTgStatus();
    } catch (e) {
      setTgTestResult(`❌ Ошибка: ${e}`);
    } finally {
      setTgRestarting(false);
    }
  }

  async function handleTelegramTest() {
    setTgTesting(true);
    setTgTestResult(null);
    try {
      const r = await mutFetch(`${API}/api/telegram/test`, { method: "POST" });
      const d = await r.json();
      setTgTestResult(
        d.ok ? "✅ Тестовое сообщение отправлено" : `❌ ${d.detail}`,
      );
    } catch (e) {
      setTgTestResult(`❌ Ошибка: ${e}`);
    } finally {
      setTgTesting(false);
      await loadTgStatus();
    }
  }

  async function handleTelegramSave() {
    setTgSaving(true);
    setTgTestResult(null);
    try {
      const payload: Record<string, string | boolean> = {
        notifications_enabled: tgDraft.notifications_enabled,
      };
      if (tgDraft.bot_token !== "") payload.bot_token = tgDraft.bot_token;
      if (tgDraft.notifications_chat_id !== "")
        payload.notifications_chat_id = tgDraft.notifications_chat_id;
      if (tgDraft.allowed_users !== "")
        payload.allowed_users = tgDraft.allowed_users;
      const r = await mutFetch(`${API}/api/telegram/config`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!r.ok) throw new Error(await r.text());
      await loadTgStatus();
      setTgDraft({
        bot_token: "",
        notifications_chat_id: "",
        allowed_users: "",
        notifications_enabled: false,
      });
      setTgEditing(false);
      setTgSaved(true);
      setTimeout(() => setTgSaved(false), 3000);
    } catch (e) {
      setTgTestResult(`❌ Ошибка сохранения: ${e}`);
    } finally {
      setTgSaving(false);
    }
  }

  return (
    <SectionCard
      title="Telegram-бот"
      subtitle="Бот для уведомлений и управления агентом из Telegram. Токен и ID хранятся зашифрованными в Redis."
      action={
        <button
          type="button"
          className={btnSecondary}
          onClick={() => {
            setTgEditing((v) => !v);
            setTgTestResult(null);
            if (!tgEditing) {
              setTgDraft({
                bot_token: "",
                notifications_chat_id: "",
                allowed_users: tgStatus?.allowed_users_masked ?? "",
                notifications_enabled:
                  tgStatus?.notifications_enabled ?? false,
              });
            }
          }}
        >
          {tgEditing ? "Отмена" : "Изменить"}
        </button>
      }
    >
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
              tgStatus?.configured
                ? "border-green-700 bg-green-900/50 text-green-300"
                : "border-slate-600 bg-slate-700 text-slate-400"
            }`}
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                tgStatus?.configured ? "bg-green-400" : "bg-slate-500"
              }`}
            />
            {tgStatus?.configured ? "Настроен" : "Не настроен"}
          </span>

          {tgStatus?.configured && (
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
                tgStatus.bot_running
                  ? "border-emerald-700 bg-emerald-900/50 text-emerald-300"
                  : "border-yellow-700 bg-yellow-900/50 text-yellow-300"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  tgStatus.bot_running
                    ? "animate-pulse bg-emerald-400"
                    : "bg-yellow-400"
                }`}
              />
              {tgStatus.bot_running ? "Polling запущен" : "Не запущен"}
            </span>
          )}

          {tgStatus?.configured && (
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
                tgStatus.notifications_enabled
                  ? "border-blue-700 bg-blue-900/50 text-blue-300"
                  : "border-slate-600 bg-slate-700 text-slate-400"
              }`}
            >
              {tgStatus.notifications_enabled
                ? "Уведомления вкл."
                : "Уведомления выкл."}
            </span>
          )}
          {tgSaved && (
            <span className="text-xs text-green-400">✓ Сохранено</span>
          )}
        </div>

        {tgStatus?.last_error && !tgStatus.bot_running && (
          <div className="rounded-md border border-red-700 bg-red-900/30 px-3 py-2 text-sm text-red-300">
            {tgStatus.last_error}
          </div>
        )}

        {tgStatus?.configured && !tgEditing && (
          <div className="space-y-1.5 rounded-md border border-slate-700 bg-slate-900/50 p-3 text-sm">
            <div className="flex gap-3">
              <span className="w-36 shrink-0 text-slate-400">Токен бота</span>
              <span className="font-mono text-slate-300">
                {tgStatus.token_masked || "—"}
              </span>
            </div>
            <div className="flex gap-3">
              <span className="w-36 shrink-0 text-slate-400">Chat ID</span>
              <span className="font-mono text-slate-300">
                {tgStatus.chat_id_masked || "—"}
              </span>
            </div>
            {tgStatus.allowed_users_count > 0 && (
              <div className="flex gap-3">
                <span className="w-36 shrink-0 text-slate-400">
                  Разрешённые ID
                </span>
                <span className="truncate font-mono text-slate-300">
                  {tgStatus.allowed_users_masked}
                </span>
              </div>
            )}
          </div>
        )}

        {tgEditing && (
          <div className="space-y-3 rounded-md border border-slate-600 bg-slate-900/30 p-4">
            <Field
              label="Токен бота"
              hint="Получить у @BotFather. Оставьте пустым, чтобы не менять."
            >
              <input
                className={inputCls}
                type="password"
                autoComplete="off"
                placeholder="1234567890:ABCdef..."
                value={tgDraft.bot_token}
                onChange={(e) =>
                  setTgDraft({ ...tgDraft, bot_token: e.target.value })
                }
              />
            </Field>
            <Field
              label="Chat ID для уведомлений"
              hint="Личный user ID (@userinfobot) или ID группы/канала."
            >
              <input
                className={inputCls}
                placeholder="-1001234567890"
                value={tgDraft.notifications_chat_id}
                onChange={(e) =>
                  setTgDraft({
                    ...tgDraft,
                    notifications_chat_id: e.target.value,
                  })
                }
              />
            </Field>
            <Field
              label="Разрешённые пользователи"
              hint="Telegram user ID через запятую. Пусто — принимать от всех."
            >
              <input
                className={inputCls}
                placeholder="123456789, 987654321"
                value={tgDraft.allowed_users}
                onChange={(e) =>
                  setTgDraft({ ...tgDraft, allowed_users: e.target.value })
                }
              />
            </Field>
            <label className="flex items-center gap-3 cursor-pointer">
              <input
                type="checkbox"
                className="h-4 w-4 rounded border-slate-600 bg-slate-900"
                checked={tgDraft.notifications_enabled}
                onChange={(e) =>
                  setTgDraft({
                    ...tgDraft,
                    notifications_enabled: e.target.checked,
                  })
                }
              />
              <span className="text-sm text-slate-300">
                Включить push-уведомления в Telegram
              </span>
            </label>
            <div className="flex gap-3 pt-1">
              <button
                type="button"
                className={btnPrimary}
                disabled={tgSaving}
                onClick={() => void handleTelegramSave()}
              >
                {tgSaving ? "Сохранение…" : "Сохранить"}
              </button>
              <button
                type="button"
                className={btnSecondary}
                onClick={() => setTgEditing(false)}
              >
                Отмена
              </button>
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-3">
          {tgStatus?.configured && !tgStatus.bot_running && (
            <button
              type="button"
              onClick={() => void handleTelegramRestart()}
              disabled={tgRestarting}
              className={btnPrimary}
            >
              {tgRestarting ? "Запуск…" : "▶ Запустить бота"}
            </button>
          )}
          {tgStatus?.bot_running && (
            <button
              type="button"
              onClick={async () => {
                await mutFetch(`${API}/api/telegram/stop`, { method: "POST" });
                await loadTgStatus();
              }}
              className={btnSecondary}
            >
              ■ Остановить
            </button>
          )}
          <button
            type="button"
            onClick={() => void handleTelegramTest()}
            disabled={
              tgTesting ||
              !tgStatus?.configured ||
              !tgStatus?.has_default_chat
            }
            className={btnSecondary}
            title={
              !tgStatus?.has_default_chat
                ? "Сначала укажите Chat ID для уведомлений"
                : ""
            }
          >
            {tgTesting ? "Отправка…" : "Отправить тест"}
          </button>
          {tgTestResult && (
            <span className="text-sm text-slate-300">{tgTestResult}</span>
          )}
        </div>
      </div>
    </SectionCard>
  );
}
