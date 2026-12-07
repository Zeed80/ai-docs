"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { BottomNav } from "@/components/mobile/BottomNav";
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

const SIDEBAR_DEFAULT = 192; // w-48
const CHAT_DEFAULT = 320; // w-80
const SIDEBAR_MIN = 140;
const SIDEBAR_MAX = 480;
const CHAT_MIN = 220;
const CHAT_MAX = 360;
const MAIN_MIN = 720;
const STACK_BREAKPOINT = 1280;

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(max, value));
}

function usePersistentWidth(key: string, defaultValue: number) {
  const [width, setWidth] = useState(defaultValue);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(key);
      if (stored !== null) setWidth(clamp(Number(stored), 0, 9999));
    } catch {
      // Хранилище недоступно — панель открывается с шириной по умолчанию.
    }
  }, [key]);

  // Supports functional updater (prev => next) or plain number
  const update = useCallback(
    (nextOrFn: number | ((prev: number) => number)) => {
      setWidth((prev) => {
        const next = typeof nextOrFn === "function" ? nextOrFn(prev) : nextOrFn;
        try {
          localStorage.setItem(key, String(next));
        } catch {
          // Ширина применится, просто не переживёт перезагрузку страницы.
        }
        return next;
      });
    },
    [key],
  );

  return [width, update] as const;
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
}: {
  onDragRef: React.RefObject<(delta: number) => void>;
}) {
  const dragging = useRef(false);
  const lastX = useRef(0);

  const onMouseDown = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault();
      dragging.current = true;
      lastX.current = e.clientX;

      const onMove = (ev: MouseEvent) => {
        if (!dragging.current) return;
        const delta = ev.clientX - lastX.current;
        lastX.current = ev.clientX;
        onDragRef.current?.(delta);
      };
      const onUp = () => {
        dragging.current = false;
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

  return (
    <div
      onMouseDown={onMouseDown}
      className="hidden xl:block w-1 shrink-0 bg-slate-700 hover:bg-blue-500 active:bg-blue-400 transition-colors"
      style={{ cursor: "col-resize" }}
    />
  );
}

export function ResizableLayout({
  sidebar,
  chat,
  children,
}: {
  sidebar: React.ReactNode;
  chat: React.ReactNode;
  children: React.ReactNode;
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

  const sidebarDragRef = useRef<(delta: number) => void>(() => {});
  const chatDragRef = useRef<(delta: number) => void>(() => {});
  const isStacked = viewportWidth < STACK_BREAKPOINT;
  const maxSidebarWidth = Math.min(
    SIDEBAR_MAX,
    Math.max(SIDEBAR_MIN, viewportWidth * 0.18),
  );
  const safeSidebarWidth = isStacked
    ? viewportWidth
    : clamp(sidebarWidth, SIDEBAR_MIN, maxSidebarWidth);
  const availableForChat = viewportWidth - safeSidebarWidth - MAIN_MIN - 8;
  const maxChatWidth = Math.min(
    CHAT_MAX,
    Math.max(
      CHAT_MIN,
      availableForChat > CHAT_MIN ? availableForChat : viewportWidth * 0.32,
    ),
  );
  const safeChatWidth = isStacked
    ? viewportWidth
    : clamp(chatWidth, CHAT_MIN, maxChatWidth);

  sidebarDragRef.current = (delta: number) => {
    setSidebarWidth((prev) =>
      clamp(prev + delta, SIDEBAR_MIN, maxSidebarWidth),
    );
  };
  chatDragRef.current = (delta: number) => {
    setChatWidth((prev) => clamp(prev - delta, CHAT_MIN, maxChatWidth));
  };

  useEffect(() => {
    if (!isStacked && chatWidth !== safeChatWidth) {
      setChatWidth(safeChatWidth);
    }
  }, [chatWidth, isStacked, safeChatWidth, setChatWidth]);

  useEffect(() => {
    if (!isStacked && sidebarWidth !== safeSidebarWidth) {
      setSidebarWidth(safeSidebarWidth);
    }
  }, [isStacked, safeSidebarWidth, setSidebarWidth, sidebarWidth]);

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

  if (isBare) {
    return <div className="min-h-screen">{children}</div>;
  }

  if (isStacked) {
    const pageTitle = titleForPath(pathname, agentName);
    // Mobile / tablet / narrow window: single column with a top bar, the sidebar
    // as a slide-in drawer, and the bottom tab bar. The agent ("AI-DOCS") lives on
    // its own route (/assistant) — the desktop right-hand chat pane is omitted.
    return (
      <div className="flex h-[100dvh] flex-col overflow-hidden">
        {/* Top app bar */}
        <header
          className="shrink-0 border-b border-slate-700/80 bg-slate-900/95 backdrop-blur"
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
              <span className="truncate text-sm font-semibold text-slate-100">
                {pageTitle}
              </span>
              {!online && (
                <span className="shrink-0 rounded-full bg-amber-900/60 px-2 py-0.5 text-[10px] font-medium text-amber-300">
                  Офлайн
                </span>
              )}
            </div>

            <div className="flex shrink-0 items-center gap-0.5">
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
              className="absolute inset-0 bg-black/50"
              onClick={() => setDrawerOpen(false)}
            />
            <div className="relative z-10 h-full w-72 max-w-[82vw] shadow-xl">
              {sidebar}
            </div>
          </div>
        )}

        <BottomNav />
      </div>
    );
  }

  return (
    <div className="flex h-screen w-full max-w-full overflow-hidden">
      <div
        className="hidden xl:block"
        style={{ width: safeSidebarWidth, flexShrink: 0 }}
      >
        {sidebar}
      </div>
      <DragHandle onDragRef={sidebarDragRef} />
      <main className="flex-1 overflow-auto min-w-0">{children}</main>
      <DragHandle onDragRef={chatDragRef} />
      <div
        className="hidden xl:block"
        style={{ width: safeChatWidth, flexShrink: 0 }}
      >
        {chat}
      </div>
    </div>
  );
}
