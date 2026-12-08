"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { usePathname, useRouter } from "next/navigation";
import { Maximize2, PanelRightOpen } from "lucide-react";
import { BottomNav } from "@/components/mobile/BottomNav";
import { AppearanceTopControls } from "@/components/ui/appearance-controls";
import { HelpTopButton } from "@/components/help/help-modal";
import { NotificationBell } from "@/components/ui/notification-bell";
import { useAgentName } from "@/lib/agent-name";
import { isNative } from "@/lib/native-bridge";
import { scanAndRouteQr } from "@/lib/mobile-qr-router";

const ROUTE_TITLES: Array<[string, string]> = [
  ["/technology/shop-floor", "Цех · Партия"],
  ["/work-orders/browser", "Сессия браузера"],
  ["/work-orders/chat-journal", "Журнал действий"],
  ["/work-orders", "Поручения"],
  ["/settings/interface", "Интерфейс и приложение"],
  ["/settings/mobile-app", "Сборка Android APK"],
  ["/settings/notifications", "Уведомления"],
  ["/settings/models", "Модели ИИ"],
  ["/settings", "Настройки"],
  ["/mobile/share", "Загрузка файла"],
  ["/inbox", "Входящие"],
  ["/documents", "Документы"],
  ["/approvals", "Согласования"],
  ["/anomalies", "Аномалии"],
  ["/invoices", "Счета"],
  ["/handovers", "Передачи"],
  ["/email", "Почта"],
  ["/technology", "Технология"],
  ["/equipment", "Оборудование"],
  ["/tooling", "Оснастка"],
  ["/catalogs", "Каталоги"],
  ["/warehouse", "Склад"],
  ["/procurement", "Закупки"],
  ["/suppliers", "Поставщики"],
  ["/compare", "Сравнение КП"],
  ["/cases", "Дела"],
  ["/payments", "Платежи"],
  ["/calendar", "Календарь"],
  ["/drawings", "Чертежи"],
  ["/cad", "CAD-редактор"],
  ["/studio", "Студия"],
  ["/boms", "Спецификации"],
  ["/search", "Поиск"],
  ["/chat", "Сообщения"],
  ["/quarantine", "Карантин"],
  ["/help", "Справка и возможности"],
  ["/admin", "Администрирование"],
];

function titleForPath(pathname: string | null, agentName: string): string {
  if (!pathname || pathname === "/") return "Рабочий стол";
  if (pathname.startsWith("/assistant")) return agentName;
  for (const [prefix, label] of ROUTE_TITLES) {
    if (pathname === prefix || pathname.startsWith(prefix + "/")) return label;
  }
  return "AI-DOCS";
}

export const SIDEBAR_DEFAULT = 244;
export const SIDEBAR_COLLAPSED = 64;
export const SIDEBAR_MIN = 200;
export const SIDEBAR_MAX = 380;

export const CHAT_DEFAULT = 380;
export const CHAT_WIDE = 580;
export const CHAT_MIN = 300;
export const CHAT_MAX = 1200;
export const MAIN_MIN = 380;
export const STACK_BREAKPOINT = 1280;

export type ChatWidthPreset = "standard" | "wide" | "focus" | "custom";

export interface ShellLayoutContextValue {
  isStacked: boolean;
  sidebarCollapsed: boolean;
  setSidebarCollapsed: (next: boolean) => void;
  toggleSidebarCollapsed: () => void;
  chatCollapsed: boolean;
  setChatCollapsed: (next: boolean) => void;
  toggleChatCollapsed: () => void;
  chatWidth: number;
  maxChatWidth: number;
  chatPreset: ChatWidthPreset;
  applyChatPreset: (preset: Exclude<ChatWidthPreset, "custom">) => void;
  openCommandPalette: () => void;
}

export const ShellLayoutContext =
  createContext<ShellLayoutContextValue | null>(null);

export function useShellLayout(): ShellLayoutContextValue | null {
  return useContext(ShellLayoutContext);
}

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(max, value));
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest("[contenteditable='true']"));
}

function usePersistentWidth(key: string, defaultValue: number) {
  const [width, setWidth] = useState(defaultValue);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(key);
      if (stored !== null) {
        const parsed = Number(stored);
        if (Number.isFinite(parsed) && parsed > 0) {
          setWidth(clamp(parsed, 0, 9999));
        }
      }
    } catch {
      // Storage unavailable — fall back to default width.
    }
  }, [key]);

  // Supports functional updater (prev => next) or plain number
  const update = useCallback(
    (nextOrFn: number | ((prev: number) => number)) => {
      setWidth((prev) => {
        const next = typeof nextOrFn === "function" ? nextOrFn(prev) : nextOrFn;
        try {
          localStorage.setItem(key, String(Math.round(next)));
        } catch {
          // Width applies for the current session even if persistence fails.
        }
        return next;
      });
    },
    [key],
  );

  return [width, update] as const;
}

function usePersistentBool(key: string, defaultValue: boolean) {
  const [value, setValue] = useState(defaultValue);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(key);
      if (stored === "1" || stored === "true") setValue(true);
      else if (stored === "0" || stored === "false") setValue(false);
    } catch {
      // Storage unavailable — keep default.
    }
  }, [key]);

  const update = useCallback(
    (nextOrFn: boolean | ((prev: boolean) => boolean)) => {
      setValue((prev) => {
        const next = typeof nextOrFn === "function" ? nextOrFn(prev) : nextOrFn;
        try {
          localStorage.setItem(key, next ? "1" : "0");
        } catch {
          // Ignore storage write errors in restricted browsing modes.
        }
        return next;
      });
    },
    [key],
  );

  return [value, update] as const;
}

function useViewportWidth() {
  const [width, setWidth] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth || 1440 : 1440,
  );

  useEffect(() => {
    function update() {
      setWidth(window.innerWidth || 1440);
    }
    update();
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, []);

  return width;
}

function DragHandle({
  onDragRef,
  onDoubleClick,
  onKeyStep,
  label,
  value,
  min,
  max,
}: {
  onDragRef: React.RefObject<(delta: number) => void>;
  onDoubleClick?: () => void;
  onKeyStep?: (delta: number) => void;
  label: string;
  value: number;
  min: number;
  max: number;
}) {
  const dragging = useRef(false);
  const lastX = useRef(0);
  const [isActive, setIsActive] = useState(false);

  const onMouseDown = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault();
      dragging.current = true;
      setIsActive(true);
      lastX.current = e.clientX;

      const onMove = (ev: MouseEvent) => {
        if (!dragging.current) return;
        const delta = ev.clientX - lastX.current;
        lastX.current = ev.clientX;
        onDragRef.current?.(delta);
      };
      const onUp = () => {
        dragging.current = false;
        setIsActive(false);
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
        document.body.style.cursor = "";
        document.body.style.userSelect = "";
      };

      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
    },
    [onDragRef],
  );

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!onKeyStep) return;
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        onKeyStep(-24);
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        onKeyStep(24);
      }
    },
    [onKeyStep],
  );

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuenow={Math.round(value)}
      aria-valuemin={Math.round(min)}
      aria-valuemax={Math.round(max)}
      tabIndex={0}
      onMouseDown={onMouseDown}
      onDoubleClick={onDoubleClick}
      onKeyDown={onKeyDown}
      title={`${label} (двойной клик — быстрый размер)`}
      className="hidden xl:flex relative w-2.5 -mx-[3px] shrink-0 z-20 items-center justify-center group select-none focus-visible:outline-none"
      style={{ cursor: "col-resize" }}
    >
      <div
        className={`h-full w-px transition-all duration-150 ${
          isActive
            ? "w-[2px] bg-sky-400 shadow-[0_0_10px_rgba(56,189,248,0.65)]"
            : "bg-slate-800/90 group-hover:w-[2px] group-hover:bg-sky-400/90 group-hover:shadow-[0_0_10px_rgba(56,189,248,0.45)] group-focus-visible:w-[2px] group-focus-visible:bg-sky-400"
        }`}
      />
      <div
        aria-hidden="true"
        className={`pointer-events-none absolute top-1/2 -translate-y-1/2 h-9 w-1 rounded-full transition-all duration-150 ${
          isActive
            ? "bg-sky-300 opacity-100 scale-y-110"
            : "bg-slate-500/70 opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100"
        }`}
      />
    </div>
  );
}

export function ResizableLayout({
  sidebar,
  chat,
  children,
  onOpenCommandPalette,
}: {
  sidebar: React.ReactNode;
  chat: React.ReactNode;
  children: React.ReactNode;
  onOpenCommandPalette?: () => void;
}) {
  const viewportWidth = useViewportWidth();
  const pathname = usePathname();
  const router = useRouter();
  const agentName = useAgentName();
  const [native, setNative] = useState(false);
  const [online, setOnline] = useState(true);
  // Public / auth pages render full-screen without the app chrome.
  const isBare =
    !!pathname &&
    (pathname.startsWith("/auth/") || pathname.startsWith("/get-app"));
  const isAssistantRoute =
    pathname === "/assistant" || Boolean(pathname?.startsWith("/assistant/"));
  const [drawerOpen, setDrawerOpen] = useState(false);

  // Close the mobile drawer whenever the route changes.
  useEffect(() => {
    setDrawerOpen(false);
  }, [pathname]);

  useEffect(() => {
    setNative(isNative());
    setOnline(typeof navigator !== "undefined" ? navigator.onLine : true);
    const onOnline = () => setOnline(true);
    const onOffline = () => setOnline(false);
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    return () => {
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
    };
  }, []);

  const [sidebarWidth, setSidebarWidth] = usePersistentWidth(
    "layout:sidebarWidth",
    SIDEBAR_DEFAULT,
  );
  const [chatWidth, setChatWidth] = usePersistentWidth(
    "layout:chatWidth",
    CHAT_DEFAULT,
  );
  const [sidebarCollapsed, setSidebarCollapsed] = usePersistentBool(
    "layout:sidebarCollapsed",
    false,
  );
  const [chatCollapsed, setChatCollapsed] = usePersistentBool(
    "layout:chatCollapsed",
    false,
  );

  const sidebarDragRef = useRef<(delta: number) => void>(() => {});
  const chatDragRef = useRef<(delta: number) => void>(() => {});

  const isStacked = viewportWidth < STACK_BREAKPOINT;
  const maxSidebarWidth = Math.min(
    SIDEBAR_MAX,
    Math.max(SIDEBAR_MIN, Math.floor(viewportWidth * 0.24)),
  );
  const safeSidebarWidth = isStacked
    ? viewportWidth
    : clamp(sidebarWidth, SIDEBAR_MIN, maxSidebarWidth);
  const effectiveSidebarWidth = isStacked
    ? viewportWidth
    : sidebarCollapsed
      ? SIDEBAR_COLLAPSED
      : safeSidebarWidth;

  const availableForChat = viewportWidth - effectiveSidebarWidth - MAIN_MIN - 8;
  const maxChatWidth = Math.min(
    CHAT_MAX,
    Math.max(CHAT_MIN, availableForChat),
  );
  const safeChatWidth = isStacked
    ? viewportWidth
    : clamp(chatWidth, CHAT_MIN, maxChatWidth);

  const standardTarget = clamp(CHAT_DEFAULT, CHAT_MIN, maxChatWidth);
  const wideTarget = clamp(CHAT_WIDE, CHAT_MIN, maxChatWidth);
  const focusTarget = clamp(
    Math.round((viewportWidth - effectiveSidebarWidth) * 0.56),
    CHAT_MIN,
    maxChatWidth,
  );

  const chatPreset: ChatWidthPreset = useMemo(() => {
    if (Math.abs(safeChatWidth - focusTarget) <= 18 && focusTarget > wideTarget + 24) {
      return "focus";
    }
    if (Math.abs(safeChatWidth - wideTarget) <= 18) {
      return "wide";
    }
    if (Math.abs(safeChatWidth - standardTarget) <= 18) {
      return "standard";
    }
    return "custom";
  }, [safeChatWidth, focusTarget, wideTarget, standardTarget]);

  const applyChatPreset = useCallback(
    (preset: Exclude<ChatWidthPreset, "custom">) => {
      const target =
        preset === "standard"
          ? standardTarget
          : preset === "wide"
            ? wideTarget
            : focusTarget;
      setChatCollapsed(false);
      setChatWidth(target);
    },
    [standardTarget, wideTarget, focusTarget, setChatCollapsed, setChatWidth],
  );

  const toggleSidebarCollapsed = useCallback(() => {
    setSidebarCollapsed((prev) => !prev);
  }, [setSidebarCollapsed]);

  const toggleChatCollapsed = useCallback(() => {
    setChatCollapsed((prev) => !prev);
  }, [setChatCollapsed]);

  const openCommandPalette = useCallback(() => {
    if (onOpenCommandPalette) {
      onOpenCommandPalette();
    } else {
      router.push("/search");
    }
  }, [onOpenCommandPalette, router]);

  sidebarDragRef.current = (delta: number) => {
    if (sidebarCollapsed) return;
    setSidebarWidth((prev) =>
      clamp(prev + delta, SIDEBAR_MIN, maxSidebarWidth),
    );
  };

  chatDragRef.current = (delta: number) => {
    if (chatCollapsed) return;
    setChatWidth((prev) => clamp(prev - delta, CHAT_MIN, maxChatWidth));
  };

  useEffect(() => {
    if (!isStacked && !chatCollapsed && chatWidth > maxChatWidth) {
      setChatWidth(maxChatWidth);
    }
  }, [chatCollapsed, chatWidth, isStacked, maxChatWidth, setChatWidth]);

  useEffect(() => {
    if (!isStacked && !sidebarCollapsed && sidebarWidth > maxSidebarWidth) {
      setSidebarWidth(maxSidebarWidth);
    }
  }, [isStacked, maxSidebarWidth, setSidebarWidth, sidebarCollapsed, sidebarWidth]);

  // Desktop shell shortcuts: Ctrl+B toggles sidebar rail, Ctrl+J toggles agent dock.
  useEffect(() => {
    if (isStacked || isBare) return;
    function onKeyDown(e: KeyboardEvent) {
      if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
      const key = e.key.toLowerCase();
      if (key === "b" && !isEditableTarget(e.target)) {
        e.preventDefault();
        toggleSidebarCollapsed();
      } else if (key === "j") {
        e.preventDefault();
        toggleChatCollapsed();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isBare, isStacked, toggleChatCollapsed, toggleSidebarCollapsed]);

  // Mobile bridge for «Спросить Свету» buttons on detail pages: when stacked,
  // the desktop right-hand chat pane isn't mounted, so stash the prompt and
  // open /assistant where AssistantPanel consumes it immediately.
  useEffect(() => {
    if (!isStacked || isBare) return;
    if (pathname?.startsWith("/assistant")) return;
    const handler = (e: Event) => {
      const detail = (e as CustomEvent<{ text?: string }>).detail;
      if (!detail?.text) return;
      try {
        sessionStorage.setItem("aidocs:pending-ask", JSON.stringify(detail));
      } catch {
        /* ignore storage errors */
      }
      router.push("/assistant");
    };
    window.addEventListener("aidocs:ask", handler);
    return () => window.removeEventListener("aidocs:ask", handler);
  }, [isStacked, isBare, pathname, router]);

  const contextValue = useMemo<ShellLayoutContextValue>(
    () => ({
      isStacked,
      sidebarCollapsed: isStacked ? false : sidebarCollapsed,
      setSidebarCollapsed,
      toggleSidebarCollapsed,
      chatCollapsed: isStacked ? false : chatCollapsed,
      setChatCollapsed,
      toggleChatCollapsed,
      chatWidth: safeChatWidth,
      maxChatWidth,
      chatPreset,
      applyChatPreset,
      openCommandPalette,
    }),
    [
      isStacked,
      sidebarCollapsed,
      setSidebarCollapsed,
      toggleSidebarCollapsed,
      chatCollapsed,
      setChatCollapsed,
      toggleChatCollapsed,
      safeChatWidth,
      maxChatWidth,
      chatPreset,
      applyChatPreset,
      openCommandPalette,
    ],
  );

  if (isBare) {
    return <div className="min-h-screen">{children}</div>;
  }

  if (isStacked) {
    const pageTitle = titleForPath(pathname, agentName);
    // Mobile / tablet / narrow window: single column with a top bar, the sidebar
    // as a slide-in drawer, and the bottom tab bar. The agent ("AI-DOCS") lives on
    // its own route (/assistant) — the desktop right-hand chat pane is omitted.
    return (
      <ShellLayoutContext.Provider value={contextValue}>
        <div className="flex h-[100dvh] flex-col overflow-hidden">
          {/* Top app bar */}
          <header
            className="shrink-0 border-b border-slate-800/90 bg-[var(--shell-bg)] backdrop-blur-md"
            style={{ paddingTop: "env(safe-area-inset-top)" }}
          >
            <div className="flex h-12 items-center gap-1 px-2">
              <button
                type="button"
                aria-label="Меню"
                onClick={() => setDrawerOpen(true)}
                className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white"
              >
                <svg
                  className="h-5 w-5"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={1.9}
                    d="M4 6h16M4 12h16M4 18h16"
                  />
                </svg>
              </button>

              <div className="flex min-w-0 flex-1 items-center gap-2">
                <span className="font-display truncate text-[15px] font-semibold text-slate-100">
                  {pageTitle}
                </span>
                {!online && (
                  <span className="shrink-0 rounded-full bg-amber-900/60 px-2 py-0.5 text-[10px] font-medium text-amber-300">
                    Офлайн
                  </span>
                )}
              </div>

              <div className="flex shrink-0 items-center gap-0.5">
                <AppearanceTopControls compact />
                <HelpTopButton compact />
                {native && (
                  <button
                    type="button"
                    aria-label="Сканировать QR-код"
                    title="Сканировать QR-код"
                    onClick={() => void scanAndRouteQr(router)}
                    className="flex h-10 w-10 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white"
                  >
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
                        d="M4 7V5a1 1 0 011-1h2M4 17v2a1 1 0 001 1h2M17 4h2a1 1 0 011 1v2M17 20h2a1 1 0 001-1v-2M8 8h3v3H8zM13 8h3v3h-3zM8 13h3v3H8zM14 14h2v2h-2z"
                      />
                    </svg>
                  </button>
                )}
                <button
                  type="button"
                  aria-label="Поиск"
                  title="Поиск"
                  onClick={() => router.push("/search")}
                  className="flex h-10 w-10 items-center justify-center rounded-lg text-slate-300 hover:bg-slate-800 hover:text-white"
                >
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
                      d="M21 21l-4.35-4.35M11 18a7 7 0 100-14 7 7 0 000 14z"
                    />
                  </svg>
                </button>
                <NotificationBell placement="down" />
              </div>
            </div>
          </header>

          {/* Content */}
          <main className="min-h-0 flex-1 overflow-auto pb-[calc(4.5rem+env(safe-area-inset-bottom))]">
            {children}
          </main>

          {/* Slide-in sidebar drawer */}
          {drawerOpen && (
            <div className="fixed inset-0 z-50 flex">
              <div
                className="absolute inset-0 bg-black/60 backdrop-blur-[2px]"
                onClick={() => setDrawerOpen(false)}
              />
              <div className="relative z-10 h-full w-72 max-w-[82vw] shadow-2xl">
                {sidebar}
              </div>
            </div>
          )}

          <BottomNav />
        </div>
      </ShellLayoutContext.Provider>
    );
  }

  return (
    <ShellLayoutContext.Provider value={contextValue}>
      <div className="flex h-screen w-full max-w-full overflow-hidden bg-slate-900">
        <div
          className="hidden xl:block transition-[width] duration-150 ease-out"
          style={{ width: effectiveSidebarWidth, flexShrink: 0 }}
          data-testid="shell-sidebar-pane"
        >
          {sidebar}
        </div>
        {!sidebarCollapsed && (
          <DragHandle
            onDragRef={sidebarDragRef}
            onDoubleClick={() => setSidebarWidth(SIDEBAR_DEFAULT)}
            onKeyStep={(delta) => sidebarDragRef.current(delta)}
            label="Изменить ширину бокового меню"
            value={safeSidebarWidth}
            min={SIDEBAR_MIN}
            max={maxSidebarWidth}
          />
        )}
        <main className="flex-1 overflow-auto min-w-0">{children}</main>
        {!isAssistantRoute && !chatCollapsed && (
          <DragHandle
            onDragRef={chatDragRef}
            onDoubleClick={() =>
              applyChatPreset(chatPreset === "wide" ? "standard" : "wide")
            }
            onKeyStep={(delta) => chatDragRef.current(delta)}
            label="Изменить ширину панели агента"
            value={safeChatWidth}
            min={CHAT_MIN}
            max={maxChatWidth}
          />
        )}
        {/* Keep AssistantPanel mounted even when collapsed so durable chat runs and draft input stay intact */}
        {!isAssistantRoute && (
          <div
            className={chatCollapsed ? "hidden" : "hidden xl:block"}
            style={
              chatCollapsed
                ? undefined
                : { width: safeChatWidth, flexShrink: 0 }
            }
            aria-hidden={chatCollapsed ? "true" : undefined}
            data-testid="shell-chat-pane"
          >
            {chat}
          </div>
        )}
        {!isAssistantRoute && chatCollapsed && (
          <div
            data-testid="shell-chat-dock"
            className="hidden xl:flex w-11 shrink-0 flex-col items-center gap-3 border-l border-slate-800/90 bg-[var(--shell-bg)] py-3"
          >
            <button
              type="button"
              onClick={toggleChatCollapsed}
              aria-label="Развернуть панель агента"
              title="Развернуть панель агента (Ctrl+J)"
              className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-800 bg-slate-900/90 text-sky-300 hover:border-sky-500/40 hover:bg-slate-800 hover:text-sky-200 transition-colors"
            >
              <PanelRightOpen className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => applyChatPreset("wide")}
              aria-label="Открыть агента в широком режиме"
              title="Открыть в широком режиме (580 px)"
              className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-800 bg-slate-900/90 text-slate-300 hover:border-slate-700 hover:bg-slate-800 hover:text-white transition-colors"
            >
              <Maximize2 className="h-3.5 w-3.5" />
            </button>
            <div className="mt-2 flex flex-col items-center gap-2">
              <span
                aria-hidden="true"
                className="h-2 w-2 rounded-full bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.7)]"
              />
              <span className="font-display select-none text-[11px] font-semibold uppercase tracking-[0.16em] text-slate-300 [writing-mode:vertical-rl] rotate-180">
                {agentName}
              </span>
            </div>
          </div>
        )}
      </div>
    </ShellLayoutContext.Provider>
  );
}
