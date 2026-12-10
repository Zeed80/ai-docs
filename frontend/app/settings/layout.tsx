"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useMemo, useState } from "react";
import clsx from "clsx";
import { useHasRole } from "@/lib/rbac";

interface SettingsNavItem {
  href: string;
  label: string;
  exact?: boolean;
  matchPrefixes?: readonly string[];
}

interface SettingsNavGroup {
  id: "agent" | "documents" | "personal" | "server";
  title: string;
  adminOnly?: boolean;
  items: readonly SettingsNavItem[];
}

function GroupIcon({ id }: { id: SettingsNavGroup["id"] }) {
  const cls = "h-3.5 w-3.5 shrink-0";
  if (id === "agent") {
    return (
      <svg
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className={clsx(cls, "text-blue-400")}
        aria-hidden="true"
      >
        <path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9L12 3z" />
        <path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z" />
      </svg>
    );
  }
  if (id === "documents") {
    return (
      <svg
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className={clsx(cls, "text-emerald-400")}
        aria-hidden="true"
      >
        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
        <polyline points="14 2 14 8 20 8" />
        <path d="m9 15 2 2 4-4" />
      </svg>
    );
  }
  if (id === "personal") {
    return (
      <svg
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className={clsx(cls, "text-violet-400")}
        aria-hidden="true"
      >
        <path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2" />
        <circle cx="12" cy="7" r="4" />
      </svg>
    );
  }
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      className={clsx(cls, "text-amber-400")}
      aria-hidden="true"
    >
      <rect x="2" y="3" width="20" height="8" rx="2" />
      <rect x="2" y="13" width="20" height="8" rx="2" />
      <line x1="6" y1="7" x2="6.01" y2="7" />
      <line x1="6" y1="17" x2="6.01" y2="17" />
    </svg>
  );
}

const STANDALONE_DATA_PATHS = ["/settings/ntd", "/settings/norm-cards"] as const;

const NAV_GROUPS: readonly SettingsNavGroup[] = [
  {
    id: "agent",
    title: "Сотрудник ИИ",
    items: [
      { href: "/settings", label: "Поведение агента", exact: true },
      {
        href: "/settings/procedures",
        label: "Процедуры и рецепты",
        matchPrefixes: ["/settings/procedures", "/settings/recipes"],
      },
      {
        href: "/settings/tools",
        label: "Инструменты и MCP",
        matchPrefixes: ["/settings/tools", "/settings/skills"],
      },
      {
        href: "/settings/wasm-plugins",
        label: "Плагины (.wasm)",
      },
      { href: "/settings/memory", label: "Память и граф" },
    ],
  },
  {
    id: "documents",
    title: "Обработка документов",
    items: [
      { href: "/settings/auto-approval", label: "Авто-утверждение" },
      { href: "/settings/normalization", label: "Нормализация и проверка" },
    ],
  },
  {
    id: "personal",
    title: "Личное и интерфейс",
    items: [
      { href: "/settings/interface", label: "Интерфейс и приложение" },
      { href: "/settings/notifications", label: "Уведомления" },
      {
        href: "/settings/browser",
        label: "Доступы агенту",
        matchPrefixes: ["/settings/browser", "/settings/delegations"],
      },
    ],
  },
  {
    id: "server",
    title: "Сервер и интеграции",
    adminOnly: true,
    items: [
      { href: "/settings/models", label: "Модели и GPU" },
      { href: "/settings/channels", label: "Почта и Telegram" },
      { href: "/settings/web-search", label: "Веб-поиск" },
      { href: "/settings/comfyui", label: "ComfyUI" },
      { href: "/settings/cooling", label: "Охлаждение" },
      { href: "/settings/mobile-app", label: "Сборка Android APK" },
    ],
  },
];

function isItemActive(pathname: string | null, item: SettingsNavItem): boolean {
  if (!pathname) return false;
  if (item.exact) return pathname === item.href;
  const prefixes = item.matchPrefixes ?? [item.href];
  return prefixes.some(
    (prefix) => pathname === prefix || pathname.startsWith(prefix + "/"),
  );
}

function MobileNavSelect({
  groups,
  pathname,
  isAdmin,
}: {
  groups: readonly SettingsNavGroup[];
  pathname: string | null;
  isAdmin: boolean;
}) {
  const router = useRouter();
  const activeHref = useMemo(() => {
    for (const group of groups) {
      for (const item of group.items) {
        if (isItemActive(pathname, item)) return item.href;
      }
    }
    return "/settings";
  }, [groups, pathname]);

  return (
    <div className="md:hidden mb-4 flex items-center gap-2">
      <select
        aria-label="Раздел настроек"
        value={activeHref}
        onChange={(e) => {
          const target = e.target.value;
          if (target) router.push(target);
        }}
        className="min-w-0 flex-1 rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-primary"
      >
        {groups.map((group) => (
          <optgroup key={group.id} label={group.title}>
            {group.items.map((item) => (
              <option key={item.href} value={item.href}>
                {item.label}
              </option>
            ))}
          </optgroup>
        ))}
        {isAdmin && (
          <optgroup label="Система">
            <option value="/admin">Администрирование →</option>
          </optgroup>
        )}
      </select>
    </div>
  );
}

function DesktopVerticalNav({
  groups,
  pathname,
  isAdmin,
}: {
  groups: readonly SettingsNavGroup[];
  pathname: string | null;
  isAdmin: boolean;
}) {
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();

  const filteredGroups = useMemo(() => {
    if (!needle) return groups;
    return groups
      .map((group) => ({
        ...group,
        items: group.items.filter(
          (item) =>
            item.label.toLowerCase().includes(needle) ||
            group.title.toLowerCase().includes(needle),
        ),
      }))
      .filter((group) => group.items.length > 0);
  }, [groups, needle]);

  return (
    <nav
      aria-label="Разделы настроек"
      className="hidden md:flex md:flex-col gap-4 sticky top-4 pr-4 border-r border-border"
    >
      <input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder="Фильтр настроек…"
        aria-label="Фильтр настроек"
        className="w-full rounded-md border border-border bg-background px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-primary"
      />

      {filteredGroups.length === 0 ? (
        <p className="px-2 text-xs text-muted-foreground">Ничего не найдено</p>
      ) : (
        filteredGroups.map((group) => (
          <div key={group.id} className="space-y-1.5">
            <div className="flex items-center gap-2 rounded-md bg-muted/40 px-2.5 py-1.5 text-xs font-semibold tracking-tight text-foreground">
              <GroupIcon id={group.id} />
              <span className="truncate">{group.title}</span>
              {group.adminOnly && (
                <span className="ml-auto shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-400">
                  admin
                </span>
              )}
            </div>
            <div className="ml-3.5 space-y-0.5 border-l border-border/70 pl-2">
              {group.items.map((item) => {
                const active = isItemActive(pathname, item);
                return (
                  <Link
                    key={item.href}
                    href={item.href}
                    aria-current={active ? "page" : undefined}
                    className={clsx(
                      "relative block rounded-md px-2.5 py-1.5 text-sm transition-colors truncate",
                      active
                        ? "bg-primary/15 font-semibold text-primary before:absolute before:-left-[9px] before:top-1.5 before:bottom-1.5 before:w-0.5 before:rounded-full before:bg-primary"
                        : "text-muted-foreground hover:text-foreground hover:bg-muted/50",
                    )}
                  >
                    {item.label}
                  </Link>
                );
              })}
            </div>
          </div>
        ))
      )}

      {isAdmin && (
        <Link
          href="/admin"
          className="mt-1 pt-3 border-t border-border px-2.5 py-1.5 text-sm font-medium text-muted-foreground hover:text-foreground transition-colors whitespace-nowrap"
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
  const pathname = usePathname();
  const isAdmin = useHasRole("admin");

  const isStandaloneDataPage = Boolean(
    pathname &&
      STANDALONE_DATA_PATHS.some(
        (prefix) => pathname === prefix || pathname.startsWith(prefix + "/"),
      ),
  );

  if (isStandaloneDataPage) {
    return (
      <div className="p-4 sm:p-6 max-w-6xl mx-auto min-w-0">{children}</div>
    );
  }

  const visibleGroups = NAV_GROUPS.filter(
    (group) => !group.adminOnly || isAdmin,
  );

  return (
    <div className="p-4 sm:p-6 max-w-6xl mx-auto min-w-0">
      <div className="mb-4">
        <h1 className="text-xl font-bold">Настройки</h1>
        <p className="text-sm text-muted-foreground">
          Управление AI-сотрудником, обработкой документов и интерфейсом
        </p>
      </div>
      <MobileNavSelect
        groups={visibleGroups}
        pathname={pathname}
        isAdmin={isAdmin}
      />
      <div className="md:grid md:grid-cols-[248px_minmax(0,1fr)] md:gap-6 md:items-start">
        <DesktopVerticalNav
          groups={visibleGroups}
          pathname={pathname}
          isAdmin={isAdmin}
        />
        <div className="min-w-0">{children}</div>
      </div>
    </div>
  );
}
