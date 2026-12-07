"use client";

import { Suspense, useCallback } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import clsx from "clsx";
import { EmailSettingsTab } from "@/components/settings/EmailSettingsTab";
import { TelegramSettingsCard } from "@/components/settings/TelegramSettingsCard";
import {
  AdminOnlyNotice,
  SettingsPageHeader,
  useIsExplicitNonAdmin,
} from "@/components/settings/settings-ui";

type ChannelTab = "email" | "telegram";

function ChannelsInner() {
  const isNonAdmin = useIsExplicitNonAdmin();
  const router = useRouter();
  const params = useSearchParams();
  const raw = params.get("tab");
  const tab: ChannelTab = raw === "telegram" ? "telegram" : "email";

  const setTab = useCallback(
    (next: ChannelTab) => {
      router.replace(`/settings/channels?tab=${next}`, { scroll: false });
    },
    [router],
  );

  if (isNonAdmin) {
    return (
      <AdminOnlyNotice description="Настройка корпоративной почты (IMAP/SMTP) и серверного Telegram-бота доступна администраторам." />
    );
  }

  return (
    <div className="max-w-4xl space-y-6">
      <SettingsPageHeader
        title="Почта и Telegram"
        subtitle="Подключение корпоративных почтовых ящиков и серверного Telegram-бота."
      />

      <div
        role="tablist"
        aria-label="Каналы связи"
        className="flex flex-wrap gap-1 border-b border-border pb-2"
      >
        <button
          type="button"
          role="tab"
          aria-selected={tab === "email"}
          onClick={() => setTab("email")}
          className={clsx(
            "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
            tab === "email"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
          )}
        >
          Почта (IMAP / SMTP)
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "telegram"}
          onClick={() => setTab("telegram")}
          className={clsx(
            "rounded-md px-3 py-1.5 text-sm font-medium transition-colors",
            tab === "telegram"
              ? "bg-primary/15 text-primary"
              : "text-muted-foreground hover:bg-muted/50 hover:text-foreground",
          )}
        >
          Telegram-бот
        </button>
      </div>

      {tab === "email" ? <EmailSettingsTab isAdmin={true} /> : <TelegramSettingsCard />}
    </div>
  );
}

export default function ChannelsSettingsPage() {
  return (
    <Suspense
      fallback={
        <div className="py-8 text-sm text-muted-foreground">Загрузка…</div>
      }
    >
      <ChannelsInner />
    </Suspense>
  );
}
