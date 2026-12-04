"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import clsx from "clsx";
import { useHasRole } from "@/lib/rbac";

const TABS = [
  { href: "/settings", label: "Интерфейс", exact: true },
  { href: "/settings/normalization", label: "Нормализация" },
  { href: "/settings/norm-cards", label: "Карты норм" },
  { href: "/settings/ntd", label: "НТД" },
  { href: "/settings/notifications", label: "Уведомления" },
  { href: "/settings/auto-approval", label: "Авто-утверждение" },
  { href: "/settings/recipes", label: "Рецепты" },
  { href: "/settings/procedures", label: "Процедуры" },
  { href: "/settings/models", label: "Модели" },
  { href: "/settings/web-search", label: "Веб-поиск" },
  { href: "/settings/browser", label: "Браузер" },
  { href: "/settings/comfyui", label: "ComfyUI" },
  { href: "/settings/cooling", label: "Охлаждение" },
  { href: "/settings/mobile-app", label: "Приложение" },
] as const;

function isTabActive(
  pathname: string | null,
  tab: (typeof TABS)[number],
): boolean {
  if (!pathname) return false;
  return "exact" in tab && tab.exact
    ? pathname === tab.href
    : pathname === tab.href || pathname.startsWith(tab.href + "/");
}

function MobileTabStrip() {
  const pathname = usePathname();
  const isAdmin = useHasRole("admin");

  return (
    <nav
      aria-label="Разделы настроек"
      className="flex md:hidden gap-1 overflow-x-auto pb-2 mb-4 border-b border-border"
    >
      {TABS.map((tab) => {
        const active = isTabActive(pathname, tab);
        return (
          <Link
            key={tab.href}
            href={tab.href}
            className={clsx(
              "px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0",
              active
                ? "bg-primary/15 text-primary"
                : "text-muted-foreground hover:text-foreground hover:bg-muted/50",
            )}
          >
            {tab.label}
          </Link>
        );
      })}
      {isAdmin && (
        <Link
          href="/admin"
          className="px-3 py-1.5 text-xs font-medium rounded-md text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors whitespace-nowrap shrink-0"
        >
          Администрирование →
        </Link>
      )}
    </nav>
  );
}

function DesktopVerticalNav() {
  const pathname = usePathname();
  const isAdmin = useHasRole("admin");

  return (
    <nav
      aria-label="Разделы настроек"
      className="hidden md:flex md:flex-col gap-0.5 sticky top-4 pr-3 border-r border-border"
    >
      {TABS.map((tab) => {
        const active = isTabActive(pathname, tab);
        return (
          <Link
            key={tab.href}
            href={tab.href}
            className={clsx(
              "px-3 py-1.5 text-sm font-medium rounded-md transition-colors whitespace-nowrap",
              active
                ? "bg-primary/15 text-primary"
                : "text-muted-foreground hover:text-foreground hover:bg-muted/50",
            )}
          >
            {tab.label}
          </Link>
        );
      })}
      {isAdmin && (
        <Link
          href="/admin"
          className="mt-2 pt-2 border-t border-border px-3 py-1.5 text-sm font-medium text-muted-foreground hover:text-foreground transition-colors whitespace-nowrap"
        >
          Администрирование →
        </Link>
      )}
    </nav>
  );
}

export default function SettingsLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <div className="p-4 sm:p-6 max-w-6xl mx-auto min-w-0">
      <div className="mb-4">
        <h1 className="text-xl font-bold">Настройки</h1>
        <p className="text-sm text-muted-foreground">
          Конфигурация системы и управление пользователями
        </p>
      </div>
      <MobileTabStrip />
      <div className="md:grid md:grid-cols-[200px_minmax(0,1fr)] md:gap-6 md:items-start">
        <DesktopVerticalNav />
        <div className="min-w-0">{children}</div>
      </div>
    </div>
  );
}
