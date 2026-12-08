import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  ResizableLayout,
  useShellLayout,
  SIDEBAR_COLLAPSED,
  CHAT_DEFAULT,
  CHAT_WIDE,
} from "@/components/ui/resizable-layout";
import { Sidebar, NAV_ICON_MAP } from "@/components/ui/sidebar";
import { NAV_GROUPS } from "@/lib/nav-catalog";

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string) => key,
}));

vi.mock("@/lib/auth-context", () => ({
  useCurrentUser: () => ({
    sub: "u1",
    name: "Тест Пользователь",
    preferred_username: "tester",
    roles: ["admin"],
    sections: [],
  }),
}));

vi.mock("@/lib/rbac", () => ({
  useHasRole: (role: string) => role === "admin",
}));

vi.mock("@/lib/agent-name", () => ({
  useAgentName: () => "Света",
}));

vi.mock("@/lib/auth", () => ({
  logout: vi.fn().mockResolvedValue("/auth/login"),
}));

vi.mock("@/components/ui/notification-bell", () => ({
  NotificationBell: () => <button type="button" aria-label="Уведомления" />,
}));

vi.mock("@/components/mobile/BottomNav", () => ({
  BottomNav: () => <nav aria-label="Мобильная навигация" />,
}));

function MockAgentHeader() {
  const shell = useShellLayout();
  if (!shell) return null;
  return (
    <div data-testid="mock-agent-mounted">
      <button
        type="button"
        aria-label="Стандартная ширина панели агента"
        onClick={() => shell.applyChatPreset("standard")}
      >
        1×
      </button>
      <button
        type="button"
        aria-label="Широкая панель агента"
        onClick={() => shell.applyChatPreset("wide")}
      >
        wide
      </button>
      <button
        type="button"
        aria-label="Режим фокуса панели агента"
        onClick={() => shell.applyChatPreset("focus")}
      >
        focus
      </button>
      <button
        type="button"
        aria-label="Свернуть панель агента"
        onClick={shell.toggleChatCollapsed}
      >
        collapse
      </button>
    </div>
  );
}

function renderShell(onOpenCommandPalette = vi.fn()) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ResizableLayout
        sidebar={<Sidebar />}
        chat={<MockAgentHeader />}
        onOpenCommandPalette={onOpenCommandPalette}
      >
        <div>Main workspace</div>
      </ResizableLayout>
    </QueryClientProvider>,
  );
}

describe("Precision shell layout and cockpit sidebar", () => {
  beforeEach(() => {
    localStorage.clear();
    Object.defineProperty(window, "innerWidth", {
      writable: true,
      configurable: true,
      value: 1920,
    });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ total: 0, count: 0 }),
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("allows expanding the agent panel well beyond the legacy 360px limit via presets", () => {
    renderShell();
    const chatPane = screen.getByTestId("shell-chat-pane");
    expect(chatPane).toHaveStyle({ width: `${CHAT_DEFAULT}px` });

    fireEvent.click(screen.getByLabelText("Широкая панель агента"));
    expect(chatPane).toHaveStyle({ width: `${CHAT_WIDE}px` });
    expect(localStorage.getItem("layout:chatWidth")).toBe(String(CHAT_WIDE));

    fireEvent.click(screen.getByLabelText("Режим фокуса панели агента"));
    const focusWidth = parseInt(chatPane.style.width, 10);
    expect(focusWidth).toBeGreaterThan(800);
    expect(Number(localStorage.getItem("layout:chatWidth"))).toBeGreaterThan(800);
  });

  it("collapses agent panel into right dock rail without unmounting chat content", () => {
    renderShell();
    expect(screen.getByTestId("mock-agent-mounted")).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Свернуть панель агента"));
    expect(screen.getByTestId("shell-chat-dock")).toBeInTheDocument();
    expect(screen.getByTestId("mock-agent-mounted")).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Развернуть панель агента"));
    expect(screen.queryByTestId("shell-chat-dock")).not.toBeInTheDocument();
    expect(screen.getByTestId("shell-chat-pane")).toBeVisible();
  });

  it("collapses sidebar to 64px icon rail and triggers command palette", () => {
    const onOpenPalette = vi.fn();
    renderShell(onOpenPalette);

    const sidebarPane = screen.getByTestId("shell-sidebar-pane");
    fireEvent.click(screen.getByText("Поиск и команды…"));
    expect(onOpenPalette).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByLabelText("Свернуть боковое меню"));
    expect(sidebarPane).toHaveStyle({ width: `${SIDEBAR_COLLAPSED}px` });

    fireEvent.click(screen.getByLabelText("Развернуть боковое меню"));
    expect(parseInt(sidebarPane.style.width, 10)).toBeGreaterThanOrEqual(200);
  });

  it("maps every navigation catalog item to a valid lucide icon", () => {
    for (const group of NAV_GROUPS) {
      for (const item of group.items) {
        expect(
          NAV_ICON_MAP[item.icon],
          `Missing icon mapping for ${item.key} (${item.icon})`,
        ).toBeDefined();
      }
    }
  });
});
