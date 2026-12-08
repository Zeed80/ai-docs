"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { NotificationBell } from "@/components/ui/notification-bell";
import { AppearanceTopControls } from "@/components/ui/appearance-controls";
import { HelpTopButton } from "@/components/help/help-modal";
import { useShellLayout } from "@/components/ui/resizable-layout";

import { useTranslations } from "next-intl";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import {
  AlertTriangle,
  ArrowRightLeft,
  BookMarked,
  BookOpen,
  Bot,
  Briefcase,
  Building2,
  CalendarDays,
  CheckCircle2,
  ChevronDown,
  Compass,
  Cpu,
  CreditCard,
  Factory,
  FileText,
  FolderKanban,
  Inbox,
  Layers,
  LayoutDashboard,
  ListTree,
  LogOut,
  Mail,
  MessagesSquare,
  Package,
  PanelLeftClose,
  PanelLeftOpen,
  QrCode,
  ReceiptText,
  Ruler,
  Scale,
  Search,
  Settings,
  ShieldAlert,
  ShoppingCart,
  SlidersHorizontal,
  Sparkles,
  Tags,
  UserCog,
  Workflow,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import { logout } from "@/lib/auth";
import { useCurrentUser } from "@/lib/auth-context";
import { useAgentName } from "@/lib/agent-name";
import { useHasRole } from "@/lib/rbac";
import {
  NAV_GROUPS,
  WORKSPACE_PRESETS,
  type WorkspacePresetId,
  canUseSection,
  matchesWorkspacePreset,
} from "@/lib/nav-catalog";

const API = getApiBaseUrl();
const PRESET_STORAGE_KEY = "workspace_nav_preset";
const COLLAPSED_GROUPS_STORAGE_KEY = "layout:collapsedNavGroups";

function isWorkspacePresetId(value: string | null): value is WorkspacePresetId {
  return WORKSPACE_PRESETS.some((p) => p.id === value);
}

function useFeedCount() {
  const { data = 0 } = useQuery({
    queryKey: ["dashboard", "feed-count"],
    queryFn: async () => {
      const r = await fetch(`${API}/api/dashboard/feed`, {
        credentials: "include",
      });
      if (!r.ok) return 0;
      const d = (await r.json()) as { total?: unknown };
      return typeof d?.total === "number" ? d.total : 0;
    },
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });
  return data;
}

function useQuarantineCount() {
  const { data = 0 } = useQuery({
    queryKey: ["quarantine", "count"],
    queryFn: async () => {
      const r = await fetch(`${API}/api/quarantine/count`, {
        credentials: "include",
      });
      if (!r.ok) return 0;
      const d = (await r.json()) as { count?: unknown };
      return typeof d?.count === "number" ? d.count : 0;
    },
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
  });
  return data;
}

// ── Icons & Domain Accents ────────────────────────────────────────────────────

export const NAV_ICON_MAP: Record<string, LucideIcon> = {
  home: LayoutDashboard,
  inbox: Inbox,
  "file-text": FileText,
  receipt: ReceiptText,
  "arrow-right-circle": ArrowRightLeft,
  mail: Mail,
  compass: Compass,
  "drafting-compass": Compass,
  layers: Layers,
  ruler: Ruler,
  "image-studio": Sparkles,
  workflow: Workflow,
  cpu: Cpu,
  factory: Factory,
  wrench: Wrench,
  "tool-catalog": BookOpen,
  box: Package,
  "shopping-cart": ShoppingCart,
  users: Building2,
  scale: Scale,
  folder: FolderKanban,
  "credit-card": CreditCard,
  calendar: CalendarDays,
  "check-circle": CheckCircle2,
  "list-tree": ListTree,
  list: ListTree,
  "alert-triangle": AlertTriangle,
  tag: Tags,
  search: Search,
  "book-marked": BookMarked,
  sliders: SlidersHorizontal,
  bot: Bot,
  shield: ShieldAlert,
  settings: Settings,
  admin: UserCog,
  chat: MessagesSquare,
};

const GROUP_ACCENT_DOT: Record<string, string> = {
  sky: "bg-sky-400",
  cyan: "bg-cyan-400",
  amber: "bg-amber-400",
  orange: "bg-orange-400",
  emerald: "bg-emerald-400",
  violet: "bg-violet-400",
  indigo: "bg-indigo-400",
  blue: "bg-blue-400",
};

function NavIcon({
  name,
  active,
}: {
  name: string;
  active: boolean;
}) {
  const IconComp = NAV_ICON_MAP[name] ?? FileText;
  return (
    <IconComp
      aria-hidden="true"
      strokeWidth={active ? 2 : 1.75}
      className={clsx(
        "w-4 h-4 shrink-0 transition-colors",
        active
          ? "text-sky-300"
          : "text-slate-400 group-hover:text-slate-200",
      )}
    />
  );
}

// ── NavItem ───────────────────────────────────────────────────────────────────

function NavItem({
  href,
  icon,
  label,
  badge,
  exact = false,
  collapsed = false,
}: {
  href: string;
  icon: string;
  label: string;
  badge?: number | null;
  exact?: boolean;
  collapsed?: boolean;
}) {
  const pathname = usePathname();
  const isActive = exact ? pathname === href : pathname.startsWith(href);

  if (collapsed) {
    return (
      <Link
        href={href}
        title={label}
        aria-label={label}
        aria-current={isActive ? "page" : undefined}
        className={clsx(
          "group relative mx-auto flex h-9 w-9 items-center justify-center rounded-xl transition-all duration-150",
          isActive
            ? "bg-gradient-to-br from-sky-500/25 via-blue-500/15 to-indigo-500/15 text-white ring-1 ring-inset ring-sky-400/35 shadow-[0_0_12px_rgba(56,189,248,0.16)]"
            : "text-slate-300 hover:bg-slate-800/80 hover:text-white",
        )}
      >
        {isActive && (
          <span
            aria-hidden="true"
            className="absolute -left-1.5 top-2 bottom-2 w-[3px] rounded-r-full bg-sky-400 shadow-[0_0_8px_rgba(56,189,248,0.8)]"
          />
        )}
        <NavIcon name={icon} active={isActive} />
        {badge != null && badge > 0 && (
          <span className="absolute -top-0.5 -right-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-red-600 px-1 text-[9px] font-bold leading-none text-white tabular-nums ring-2 ring-[var(--shell-bg)]">
            {badge > 99 ? "99+" : badge}
          </span>
        )}
      </Link>
    );
  }

  return (
    <Link
      href={href}
      aria-current={isActive ? "page" : undefined}
      className={clsx(
        "group relative flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-[13px] leading-snug transition-all duration-150",
        isActive
          ? "bg-gradient-to-r from-sky-500/18 via-blue-500/10 to-transparent text-white font-medium ring-1 ring-inset ring-sky-400/25 shadow-sm before:absolute before:left-0 before:top-1.5 before:bottom-1.5 before:w-[3px] before:rounded-r-full before:bg-sky-400 before:shadow-[0_0_8px_rgba(56,189,248,0.7)]"
          : "text-slate-300 hover:bg-slate-800/70 hover:text-white",
      )}
    >
      <NavIcon name={icon} active={isActive} />
      <span className="flex-1 truncate">{label}</span>
      {badge != null && badge > 0 && (
        <span className="shrink-0 rounded-full bg-red-600 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white tabular-nums">
          {badge}
        </span>
      )}
    </Link>
  );
}

// ── Sidebar ───────────────────────────────────────────────────────────────────

export function Sidebar() {
  const t = useTranslations("nav");
  const pathname = usePathname();
  const shell = useShellLayout();
  const feedCount = useFeedCount();
  const quarantineCount = useQuarantineCount();
  const user = useCurrentUser();
  const agentName = useAgentName();
  const isAdmin = useHasRole("admin");

  const [preset, setPreset] = useState<WorkspacePresetId>("all");
  const [collapsedGroups, setCollapsedGroups] = useState<
    Record<string, boolean>
  >({});

  const isCollapsed = Boolean(shell && !shell.isStacked && shell.sidebarCollapsed);

  useEffect(() => {
    try {
      const saved = localStorage.getItem(PRESET_STORAGE_KEY);
      if (isWorkspacePresetId(saved)) {
        setPreset(saved);
      }
      const savedGroups = localStorage.getItem(COLLAPSED_GROUPS_STORAGE_KEY);
      if (savedGroups) {
        const parsed = JSON.parse(savedGroups) as unknown;
        if (parsed && typeof parsed === "object") {
          setCollapsedGroups(parsed as Record<string, boolean>);
        }
      }
    } catch {
      // Storage unavailable (e.g. restricted WebView); keep defaults.
    }
  }, []);

  function handlePresetChange(next: WorkspacePresetId) {
    setPreset(next);
    try {
      localStorage.setItem(PRESET_STORAGE_KEY, next);
    } catch {
      // Ignore storage write errors in restricted browsing modes.
    }
  }

  function toggleGroup(groupKey: string) {
    setCollapsedGroups((prev) => {
      const next = { ...prev, [groupKey]: !prev[groupKey] };
      try {
        localStorage.setItem(COLLAPSED_GROUPS_STORAGE_KEY, JSON.stringify(next));
      } catch {
        // Ignore storage errors.
      }
      return next;
    });
  }

  function handleOpenSearch() {
    if (shell?.openCommandPalette) {
      shell.openCommandPalette();
      return;
    }
    window.dispatchEvent(
      new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }),
    );
  }

  async function handleLogout() {
    const logoutUrl = await logout();
    // Use full navigation so the browser hits Authentik's end-session endpoint,
    // terminating the SSO session. router.push() is same-page and won't do that.
    window.location.href = logoutUrl;
  }

  const userInitial = user
    ? (user.name[0] ?? user.preferred_username[0] ?? "?").toUpperCase()
    : "…";

  return (
    <aside
      className="w-full h-full bg-[var(--shell-bg)] border-r border-slate-800/90 flex flex-col overflow-hidden"
      style={{ backgroundImage: "var(--shell-glow)" }}
    >
      {/* Brand header */}
      <div
        className={clsx(
          "shrink-0 border-b border-slate-800/80 flex items-center gap-1.5",
          isCollapsed ? "flex-col justify-center px-2 py-3 gap-2" : "px-3 py-3",
        )}
      >
        <Link
          href="/"
          title="AI-DOCS — Рабочий стол"
          className={clsx(
            "flex items-center gap-2 min-w-0",
            isCollapsed ? "justify-center" : "flex-1",
          )}
        >
          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-sky-500/25 via-blue-500/15 to-indigo-500/25 ring-1 ring-inset ring-sky-400/35 shadow-[0_0_16px_rgba(56,189,248,0.16)]">
            <svg
              className="h-4 w-4 text-sky-300"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth={2}
              aria-hidden="true"
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z"
              />
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                d="M12 12l8-4.5M12 12v9M12 12L4 7.5"
              />
            </svg>
          </div>
          {!isCollapsed && (
            <div className="min-w-0">
              <h1 className="font-display text-[15px] font-bold tracking-tight text-white leading-none truncate">
                AI-DOCS
              </h1>
              <p className="mt-1 flex items-center gap-1.5 text-[11px] text-slate-300/90 truncate leading-none">
                <span
                  aria-hidden="true"
                  className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400 shadow-[0_0_6px_rgba(52,211,153,0.8)]"
                />
                <span className="truncate">{agentName}</span>
              </p>
            </div>
          )}
        </Link>
        {isCollapsed && (
          <h1 className="sr-only">AI-DOCS</h1>
        )}
        <AppearanceTopControls collapsed={isCollapsed} />
        <HelpTopButton collapsed={isCollapsed} />
        {shell && !shell.isStacked && (
          <button
            type="button"
            onClick={shell.toggleSidebarCollapsed}
            aria-label={
              isCollapsed ? "Развернуть боковое меню" : "Свернуть боковое меню"
            }
            title={
              isCollapsed
                ? "Развернуть меню (Ctrl+B)"
                : "Свернуть в панель иконок (Ctrl+B)"
            }
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-slate-800/90 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800 hover:text-white transition-colors"
          >
            {isCollapsed ? (
              <PanelLeftOpen className="h-3.5 w-3.5" aria-hidden="true" />
            ) : (
              <PanelLeftClose className="h-3.5 w-3.5" aria-hidden="true" />
            )}
          </button>
        )}
      </div>

      {/* Quick command palette launcher + workspace role lens */}
      <div
        className={clsx(
          "shrink-0 border-b border-slate-800/80",
          isCollapsed ? "px-2 py-2 flex flex-col items-center gap-2" : "px-3 py-2.5 space-y-2",
        )}
      >
        {isCollapsed ? (
          <button
            type="button"
            onClick={handleOpenSearch}
            aria-label="Поиск и команды (Ctrl+K)"
            title="Поиск и команды (Ctrl+K)"
            className="flex h-9 w-9 items-center justify-center rounded-xl border border-slate-800 bg-slate-900/90 text-slate-300 hover:border-sky-500/40 hover:bg-slate-800 hover:text-white transition-colors"
          >
            <Search className="h-4 w-4" aria-hidden="true" />
          </button>
        ) : (
          <>
            <button
              type="button"
              onClick={handleOpenSearch}
              className="w-full flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-300 hover:border-slate-700 hover:bg-slate-800/90 hover:text-white transition-colors"
            >
              <Search className="h-3.5 w-3.5 shrink-0 text-slate-400" aria-hidden="true" />
              <span className="flex-1 truncate text-left">Поиск и команды…</span>
              <kbd className="shrink-0 rounded border border-slate-700/80 bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] leading-none text-slate-300">
                Ctrl K
              </kbd>
            </button>

            <div className="relative">
              <Briefcase
                aria-hidden="true"
                className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-sky-400/90"
              />
              <select
                aria-label="Режим рабочего места"
                value={preset}
                onChange={(e) =>
                  handlePresetChange(e.target.value as WorkspacePresetId)
                }
                className="w-full appearance-none rounded-lg border border-slate-800 bg-slate-900/80 pl-8 pr-7 py-1.5 text-xs font-medium text-slate-200 outline-none hover:border-slate-700 focus:border-sky-500 transition-colors"
              >
                {WORKSPACE_PRESETS.map((p) => (
                  <option key={p.id} value={p.id} className="bg-slate-900 text-slate-100">
                    {p.label}
                  </option>
                ))}
              </select>
              <ChevronDown
                aria-hidden="true"
                className="pointer-events-none absolute right-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400"
              />
            </div>
          </>
        )}
      </div>

      {/* Navigation — groups/items filtered by the user's granted sections.
          Admins see everything; base sections (feed) are always visible. */}
      <nav
        aria-label="Основное меню"
        className={clsx(
          "shell-scroll flex-1 overflow-y-auto",
          isCollapsed ? "px-1.5 py-2.5 space-y-2" : "px-2.5 py-3 space-y-3.5",
        )}
      >
        {NAV_GROUPS.map((group) => {
          const visible = group.items.filter((item) => {
            if (item.adminOnly && !isAdmin) return false;
            return (
              canUseSection(user?.sections, user?.roles, item.key) &&
              matchesWorkspacePreset(preset, item.key)
            );
          });
          if (visible.length === 0) return null;

          const hasActiveItem = visible.some((item) =>
            item.exact ? pathname === item.href : pathname.startsWith(item.href),
          );
          const groupCollapsed =
            !isCollapsed &&
            Boolean(group.title) &&
            Boolean(collapsedGroups[group.key]) &&
            !hasActiveItem;

          const groupBadgeSum = visible.reduce((acc, item) => {
            if (item.key === "feed") return acc + (feedCount || 0);
            if (item.key === "quarantine") return acc + (quarantineCount || 0);
            return acc;
          }, 0);

          const dotClass =
            GROUP_ACCENT_DOT[group.accent ?? "sky"] ?? "bg-sky-400";

          return (
            <div key={group.key} className={isCollapsed ? "space-y-1" : "space-y-0.5"}>
              {isCollapsed && group.title && (
                <div
                  aria-hidden="true"
                  className="mx-3 my-1.5 h-px bg-slate-800/80"
                />
              )}
              {!isCollapsed && group.title && (
                <button
                  type="button"
                  onClick={() => toggleGroup(group.key)}
                  aria-expanded={!groupCollapsed}
                  className="w-full flex items-center gap-2 px-2.5 py-1 mb-0.5 rounded-md text-left hover:bg-slate-800/50 transition-colors"
                >
                  <span
                    aria-hidden="true"
                    className={clsx("h-1.5 w-1.5 shrink-0 rounded-full", dotClass)}
                  />
                  <span className="font-display flex-1 text-[10.5px] font-semibold uppercase tracking-[0.09em] text-slate-300">
                    {group.title}
                  </span>
                  {groupCollapsed && groupBadgeSum > 0 && (
                    <span className="rounded-full bg-red-600 px-1.5 py-0.5 text-[9px] font-bold leading-none text-white tabular-nums">
                      {groupBadgeSum}
                    </span>
                  )}
                  <ChevronDown
                    aria-hidden="true"
                    className={clsx(
                      "h-3 w-3 shrink-0 text-slate-400 transition-transform duration-150",
                      groupCollapsed && "-rotate-90",
                    )}
                  />
                </button>
              )}
              {!groupCollapsed &&
                visible.map((item) => (
                  <NavItem
                    key={item.key}
                    href={item.href}
                    icon={item.icon}
                    label={t(item.key)}
                    exact={item.exact}
                    collapsed={isCollapsed}
                    badge={
                      item.key === "feed"
                        ? feedCount || null
                        : item.key === "quarantine"
                          ? quarantineCount || null
                          : null
                    }
                  />
                ))}
            </div>
          );
        })}
      </nav>

      {/* User dock card */}
      <div
        className={clsx(
          "shrink-0 border-t border-slate-800/80",
          isCollapsed
            ? "p-2 flex flex-col items-center gap-2"
            : "p-2",
        )}
      >
        {isCollapsed ? (
          <>
            <div
              title={user?.name ?? "Пользователь"}
              className="flex h-8 w-8 items-center justify-center rounded-full bg-gradient-to-br from-sky-500 to-indigo-600 text-xs font-bold text-white ring-2 ring-slate-800"
            >
              {userInitial}
            </div>
            <NotificationBell />
            <button
              type="button"
              onClick={handleLogout}
              title="Выйти"
              aria-label="Выйти"
              className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white transition-colors"
            >
              <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </>
        ) : (
          <div className="flex items-center gap-2 rounded-xl border border-slate-800/90 bg-slate-900/85 p-2 min-w-0">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-gradient-to-br from-sky-500 to-indigo-600 text-xs font-bold text-white ring-2 ring-slate-800">
              {userInitial}
            </div>
            <div className="flex-1 min-w-0">
              <p className="text-xs font-semibold text-slate-100 truncate leading-tight">
                {user?.name ?? "…"}
              </p>
              <p className="text-[10px] text-slate-400 truncate leading-tight mt-0.5">
                {isAdmin ? "Администратор" : "Сотрудник"}
              </p>
            </div>
            <NotificationBell />
            <Link
              href="/auth/qr-login"
              title="Вход на телефоне по QR-коду"
              aria-label="Вход на телефоне по QR-коду"
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white transition-colors"
            >
              <QrCode className="h-3.5 w-3.5" aria-hidden="true" />
            </Link>
            <button
              type="button"
              onClick={handleLogout}
              title="Выйти"
              aria-label="Выйти"
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white transition-colors"
            >
              <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        )}
      </div>
    </aside>
  );
}
