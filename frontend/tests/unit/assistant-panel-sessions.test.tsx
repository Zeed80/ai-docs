import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AssistantPanel } from "@/components/chat/assistant-panel";
import { mutFetch } from "@/lib/auth";
import {
  createChatSession,
  deleteChatSession,
  getChatMessages,
  importArchivedConversation,
  listChatSessions,
} from "@/lib/api";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/",
}));
vi.mock("@/lib/degraded-mode", () => ({
  useDegradedMode: () => ({ isDegraded: false }),
}));
vi.mock("@/lib/agent-name", () => ({
  useAgentName: () => "Света",
}));
vi.mock("@/components/gpu-status-bar", () => ({
  GpuStatusBar: () => null,
}));
vi.mock("@/lib/native-bridge", () => ({
  isNative: () => false,
  speechAvailable: async () => false,
  scanDocument: vi.fn(),
  dictate: vi.fn(),
}));
vi.mock("@/lib/auth", () => ({
  mutFetch: vi.fn(),
  redirectToLogin: vi.fn(),
}));
vi.mock("@/lib/api", () => ({
  listChatSessions: vi.fn(),
  getChatMessages: vi.fn(),
  createChatSession: vi.fn(),
  deleteChatSession: vi.fn(),
  importArchivedConversation: vi.fn(),
}));

const fetcher = vi.mocked(mutFetch);
const listSessions = vi.mocked(listChatSessions);
const getMessages = vi.mocked(getChatMessages);
const createSession = vi.mocked(createChatSession);
const deleteSession = vi.mocked(deleteChatSession);
const importArchive = vi.mocked(importArchivedConversation);

const jsonResponse = (body: unknown) => new Response(JSON.stringify(body));

const OLD_SESSION = {
  id: "old-session-1",
  title:
    "Live CAPP Eval: Цикл 4: Сварная рама с очень длинным названием которое раньше вылезало за край окна",
  user_key: "tester",
  created_at: "2026-12-06T19:00:00Z",
  updated_at: "2026-12-06T19:30:00Z",
  last_message_at: "2026-12-06T19:30:00Z",
};

const NEW_SESSION = {
  id: "new-session-2",
  title: "Новый чат",
  user_key: "tester",
  created_at: "2026-12-08T06:50:00Z",
  updated_at: "2026-12-08T06:50:00Z",
  last_message_at: "2026-12-08T06:50:00Z",
};

describe("AssistantPanel session switching and bounded session picker", () => {
  beforeEach(() => {
    window.localStorage.clear();
    HTMLElement.prototype.scrollIntoView = vi.fn();
    fetcher.mockReset();
    listSessions.mockReset();
    getMessages.mockReset();
    createSession.mockReset();
    deleteSession.mockReset();
    importArchive.mockReset();

    fetcher.mockImplementation(async (path) => {
      if (path === "/api/ai/agent-config") return jsonResponse({});
      if (typeof path === "string" && path.includes("session_id=old-session-1")) {
        return jsonResponse({
          run: {
            id: "run-old",
            session_id: "old-session-1",
            work_order_id: "wo-old",
            status: "completed",
            result_message_id: "m-old-2",
          },
          legacy: false,
        });
      }
      if (typeof path === "string" && path.includes("/run-old/events")) {
        return jsonResponse({
          items: [
            {
              sequence: 1,
              type: "chat.todo",
              payload: {
                event: {
                  type: "todo.updated",
                  items: [{ id: "t1", title: "Проверить сварной шов", status: "done" }],
                },
              },
            },
            {
              sequence: 2,
              type: "chat.tool",
              payload: { event: { type: "tool_call", tool: "technology__create_process", args: {} } },
            },
          ],
          next_cursor: 2,
        });
      }
      if (typeof path === "string" && path.includes("/run-old")) {
        return jsonResponse({
          id: "run-old",
          session_id: "old-session-1",
          work_order_id: "wo-old",
          status: "completed",
          result_message_id: "m-old-2",
        });
      }
      if (typeof path === "string" && path.includes("?session_id=")) {
        return jsonResponse({ run: null, legacy: false });
      }
      return jsonResponse({});
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("clears old messages, active todo plan, and tool badges immediately when clicking + Чат", async () => {
    listSessions
      .mockResolvedValueOnce([OLD_SESSION])
      .mockResolvedValue([NEW_SESSION, OLD_SESSION]);
    getMessages.mockImplementation(async (sid) =>
      sid === OLD_SESSION.id
        ? [
            {
              id: "m-old-1",
              session_id: OLD_SESSION.id,
              role: "user",
              content: "Старое сообщение из прошлого чата",
              metadata: null,
              created_at: "2026-12-06T19:01:00Z",
              attachments: [],
            },
            {
              id: "m-old-2",
              session_id: OLD_SESSION.id,
              role: "assistant",
              content: "Старый ответ агента",
              metadata: null,
              created_at: "2026-12-06T19:02:00Z",
              attachments: [],
            },
          ]
        : [],
    );
    createSession.mockResolvedValue(NEW_SESSION);

    render(<AssistantPanel />);

    // Old chat content & plan are visible first
    expect(await screen.findByText("Старое сообщение из прошлого чата")).toBeInTheDocument();
    expect(await screen.findByText("Проверить сварной шов")).toBeInTheDocument();

    // Click "+ Чат"
    fireEvent.click(screen.getByRole("button", { name: "+ Чат" }));

    // Immediately transitions to fresh chat without page reload
    await waitFor(() => {
      expect(screen.queryByText("Старое сообщение из прошлого чата")).not.toBeInTheDocument();
    });
    expect(screen.queryByText("Проверить сварной шов")).not.toBeInTheDocument();
    expect(await screen.findByText("Привет! Я Света.")).toBeInTheDocument();
    expect(window.localStorage.getItem("aidocs.currentSessionId")).toBe(NEW_SESSION.id);
  });

  it("opens a bounded custom listbox instead of native select and switches sessions cleanly", async () => {
    listSessions.mockResolvedValue([NEW_SESSION, OLD_SESSION]);
    getMessages.mockImplementation(async (sid) =>
      sid === OLD_SESSION.id
        ? [
            {
              id: "m-old-1",
              session_id: OLD_SESSION.id,
              role: "user",
              content: "Загруженная история старого чата",
              metadata: null,
              created_at: "2026-12-06T19:01:00Z",
              attachments: [],
            },
          ]
        : [],
    );

    render(<AssistantPanel />);

    const trigger = await screen.findByRole("button", {
      name: "Выбор сохраненного чата",
    });
    expect(trigger).toHaveAttribute("aria-haspopup", "listbox");
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");

    const listbox = screen.getByRole("listbox", { name: "Сохраненные чаты" });
    expect(listbox).toBeInTheDocument();

    const oldOption = screen.getByRole("option", {
      name: new RegExp("Live CAPP Eval: Цикл 4"),
    });
    fireEvent.click(oldOption);

    await waitFor(() => {
      expect(
        screen.queryByRole("listbox", { name: "Сохраненные чаты" }),
      ).not.toBeInTheDocument();
    });
    expect(
      await screen.findByText("Загруженная история старого чата"),
    ).toBeInTheDocument();
    expect(window.localStorage.getItem("aidocs.currentSessionId")).toBe(
      OLD_SESSION.id,
    );
  });
});
