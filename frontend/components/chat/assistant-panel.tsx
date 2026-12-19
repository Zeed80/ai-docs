"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import {
  Check,
  ChevronDown,
  Columns2,
  Maximize2,
  MessageSquare,
  PanelRightClose,
  Search,
  Sparkles,
} from "lucide-react";
import { useShellLayout } from "@/components/ui/resizable-layout";
import {
  buildDurableUserCommand,
  DurableChatTransport,
  type DurableContinuation,
} from "@/lib/durable-chat";
import { useDegradedMode } from "@/lib/degraded-mode";
import { useAgentName } from "@/lib/agent-name";
import { mutFetch } from "@/lib/auth";
import { genId } from "@/lib/ws-url";
import {
  isNative,
  scanDocument,
  dictate,
  speechAvailable,
} from "@/lib/native-bridge";
import { GpuStatusBar } from "@/components/gpu-status-bar";
import { HelpTooltip } from "@/components/help/help-tooltip";
import { useMentions } from "@/components/chat/use-mentions";
import { LinkifiedText } from "@/components/chat/linkified-text";
import {
  asWebSources,
  BrowserHandoffCard,
  extractHandoffUrl,
  hasWebDetails,
  WebSourcesFooter,
  WebToolDetails,
  type WebSource,
} from "@/components/chat/web-sources";
import {
  formatCapabilityBadge,
  formatToolBatchSummary,
  formatToolMessageLabel,
  isToolResultError,
  normalizeAndCompactPlanSteps,
  resolveToolAndAction,
} from "@/lib/human-tool-labels";
import {
  createChatSession,
  deleteChatSession,
  getChatMessages,
  importArchivedConversation,
  listChatSessions,
  type ChatSession,
} from "@/lib/api";
import { tz } from "@/lib/user-time";
import { httpDetail, notifyError } from "@/components/ui/primitives/Toast";

type MessageRole =
  | "user"
  | "assistant"
  | "tool"
  | "approval"
  | "plan"
  | "error"
  | "status";

interface ActionChip {
  label: string;
  action: "navigate" | "cap";
  target?: string;
  cap?: string;
  act?: string;
}

/** Человекочитаемое описание действия, которое агент просит подтвердить.
 *  До него в карточке показывался json.dumps(args): утверждая отправку
 *  письма, человек видел draft_id и дайджест — то есть идентификаторы. */
interface ApprovalCard {
  title: string;
  subtitle?: string | null;
  fields: { label: string; value: string; emphasis?: boolean }[];
  body_html?: string | null;
  body_text?: string | null;
  warnings: string[];
  reason?: string | null;
  editable?: string | null;
  entity_id?: string | null;
  irreversible: boolean;
  raw_args: Record<string, unknown>;
}

/** Вопрос агента с вариантами ответа (clarify): выбор уходит следующим
 *  сообщением, точным значением варианта. */
interface ClarifyQuestion {
  question: string;
  options: { label: string; value: string }[];
  recommended?: boolean;
}

function asClarify(raw: unknown): ClarifyQuestion | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const data = raw as Record<string, unknown>;
  const options = Array.isArray(data.options)
    ? (data.options as Record<string, unknown>[])
        .filter((o) => o && typeof o.label === "string" && o.label)
        .map((o) => ({
          label: String(o.label),
          value: typeof o.value === "string" && o.value ? o.value : String(o.label),
        }))
    : [];
  if (typeof data.question !== "string" || options.length < 2) return undefined;
  return { question: data.question, options, recommended: Boolean(data.recommended) };
}

interface TodoItem {
  id: string;
  title: string;
  status: "pending" | "in_progress" | "done" | "skipped";
  note?: string;
}

interface GeneratedArtifact {
  document_id: string;
  file_name: string;
  file_size?: number;
  mime_type?: string;
  download_url: string;
}

interface ChatMessage {
  id: string;
  role: MessageRole;
  content?: string;
  tool?: string;
  args?: Record<string, unknown>;
  result?: unknown;
  status?: "calling" | "done" | "pending" | "approved" | "rejected" | "unsupported";
  preview?: string;
  card?: ApprovalCard;
  irreversible?: boolean;
  planSteps?: { text: string; irreversible: boolean }[];
  todoItems?: TodoItem[];
  generatedFiles?: GeneratedArtifact[];
  clarify?: ClarifyQuestion;
  // W6: the pages this answer's [n] marks point to.
  webSources?: WebSource[];
  approvalId?: string;
  dbId?: string;
  toolsUsedInTurn?: string[];
  actionChips?: ActionChip[];
  attachments?: {
    name: string;
    docId: string;
    mimeType?: string;
    sizeBytes?: number;
    archiveAttachmentId?: string;
  }[];
  source?: "telegram";
}

type DisplayMessageItem =
  | { kind: "message"; msg: ChatMessage }
  | { kind: "tool_group"; id: string; items: ChatMessage[]; technicalCode: string };

function isBatchableToolMessage(msg: ChatMessage): boolean {
  if (msg.role !== "tool") return false;
  if (msg.status !== "calling" && hasWebDetails(msg.tool, msg.result)) return false;
  if (msg.status !== "calling" && extractHandoffUrl(msg.result) !== null) return false;
  return true;
}

function groupDisplayMessages(messages: ChatMessage[]): DisplayMessageItem[] {
  const result: DisplayMessageItem[] = [];
  let idx = 0;
  while (idx < messages.length) {
    const cur = messages[idx];
    if (!isBatchableToolMessage(cur)) {
      result.push({ kind: "message", msg: cur });
      idx += 1;
      continue;
    }

    const curResolved = resolveToolAndAction(cur.tool, cur.args);
    const groupKey = `${curResolved.capability}.${curResolved.action}`;
    let end = idx + 1;
    while (end < messages.length && isBatchableToolMessage(messages[end])) {
      const nxtResolved = resolveToolAndAction(messages[end].tool, messages[end].args);
      if (`${nxtResolved.capability}.${nxtResolved.action}` !== groupKey) break;
      end += 1;
    }

    const run = messages.slice(idx, end);
    if (run.length >= 3) {
      result.push({
        kind: "tool_group",
        id: run[0].id,
        items: run,
        technicalCode: curResolved.technicalCode,
      });
    } else if (run.length === 2) {
      const firstLabel = formatToolMessageLabel(run[0].tool, run[0].args, run[0].status, run[0].result);
      const secondLabel = formatToolMessageLabel(run[1].tool, run[1].args, run[1].status, run[1].result);
      if (firstLabel === secondLabel) {
        result.push({
          kind: "tool_group",
          id: run[0].id,
          items: run,
          technicalCode: curResolved.technicalCode,
        });
      } else {
        result.push({ kind: "message", msg: run[0] });
        result.push({ kind: "message", msg: run[1] });
      }
    } else {
      result.push({ kind: "message", msg: cur });
    }
    idx = end;
  }
  return result;
}

type AttachedFileStatus = "uploading" | "uploaded" | "error";

const ARCHIVE_IMPORT_REQUESTS_STORAGE = "aidocs.archiveImportRequests";

function readArchiveImportRequests(): Record<string, string> | null {
  if (typeof window === "undefined") return null;
  try {
    const parsed = JSON.parse(
      window.localStorage.getItem(ARCHIVE_IMPORT_REQUESTS_STORAGE) ?? "{}",
    );
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const valid: Record<string, string> = {};
    for (const [key, value] of Object.entries(parsed)) {
      if (
        key.length <= 12000 &&
        typeof value === "string" &&
        /^[0-9a-f-]{36}$/i.test(value)
      ) {
        valid[key] = value;
      }
    }
    return valid;
  } catch {
    return null;
  }
}

function writeArchiveImportRequests(requests: Record<string, string>): boolean {
  if (typeof window === "undefined") return false;
  try {
    window.localStorage.setItem(ARCHIVE_IMPORT_REQUESTS_STORAGE, JSON.stringify(requests));
    return true;
  } catch {
    return false;
  }
}

interface AttachedFile {
  id: string;
  file: File;
  name: string;
  size: number;
  status: AttachedFileStatus;
  docId?: string;
  error?: string;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(0)} КБ`;
  return `${(bytes / 1048576).toFixed(1)} МБ`;
}

function formatSessionTime(iso: string | null): string {
  if (!iso) return "без сообщений";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("ru-RU", { timeZone: tz(),
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatSessionLabel(session: ChatSession): string {
  const title = session.title?.trim() || "Новый чат";
  return `${title} · ${formatSessionTime(session.last_message_at ?? session.updated_at)}`;
}

function FileChip({
  af,
  onRemove,
}: {
  af: AttachedFile;
  onRemove: () => void;
}) {
  return (
    <div
      className={`flex items-center gap-1.5 px-2 py-1 rounded text-[10px] max-w-[140px] shrink-0 ${
        af.status === "error"
          ? "bg-red-900/40 border border-red-700/50 text-red-300"
          : af.status === "uploaded"
            ? "bg-slate-600 border border-slate-500 text-slate-200"
            : "bg-slate-700 border border-slate-600 text-slate-400 animate-pulse"
      }`}
    >
      {af.status === "uploading" && (
        <svg
          className="w-3 h-3 shrink-0 animate-spin text-blue-400"
          fill="none"
          viewBox="0 0 24 24"
        >
          <circle
            className="opacity-25"
            cx="12"
            cy="12"
            r="10"
            stroke="currentColor"
            strokeWidth="4"
          />
          <path
            className="opacity-75"
            fill="currentColor"
            d="M4 12a8 8 0 018-8v8z"
          />
        </svg>
      )}
      {af.status === "uploaded" && (
        <svg
          className="w-3 h-3 shrink-0 text-green-400"
          fill="none"
          stroke="currentColor"
          viewBox="0 0 24 24"
        >
          <path
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={2}
            d="M5 13l4 4L19 7"
          />
        </svg>
      )}
      {af.status === "error" && (
        <svg
          className="w-3 h-3 shrink-0 text-red-400"
          fill="none"
          stroke="currentColor"
          viewBox="0 0 24 24"
        >
          <path
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={2}
            d="M6 18L18 6M6 6l12 12"
          />
        </svg>
      )}
      <span className="truncate flex-1" title={af.name}>
        {af.name}
      </span>
      <span className="text-slate-400 shrink-0">{formatBytes(af.size)}</span>
      <button
        onClick={onRemove}
        className="shrink-0 text-slate-400 hover:text-slate-300 transition-colors"
        title="Убрать файл"
      >
        ×
      </button>
    </div>
  );
}

/** Карточка подтверждения: что именно предлагается сделать, словами.
 *
 *  Раньше здесь был json.dumps(args) десятым кеглем в блоке высотой в две
 *  строки. Для отправки письма это означало «утвердите draft_id и дайджест»:
 *  прочитать письмо в момент решения было негде, и две кнопки под нечитаемой
 *  строкой нажимались не глядя.
 */
function ApprovalCardView({
  card,
}: {
  card: ApprovalCard;
}) {
  const [expanded, setExpanded] = useState(false);
  const [showRaw, setShowRaw] = useState(false);
  const body = card.body_text ?? "";
  const long = body.length > 400;

  return (
    <div className="mb-2 space-y-1.5">
      <p className="text-xs font-semibold text-slate-100">{card.title}</p>
      {card.subtitle && <p className="text-[11px] text-slate-400">{card.subtitle}</p>}

      {/* Зачем агент это делает — он может назвать причину при вызове (G3). */}
      {card.reason && (
        <p className="rounded bg-slate-800/60 px-2 py-1 text-[11px] text-slate-300">
          Зачем: {card.reason}
        </p>
      )}

      {card.fields.length > 0 && (
        <dl className="grid grid-cols-[auto,1fr] gap-x-2 gap-y-0.5 text-[11px]">
          {card.fields.map((f) => (
            <div key={f.label} className="contents">
              <dt className="text-slate-400">{f.label}</dt>
              <dd
                className={`min-w-0 break-words ${f.emphasis ? "font-medium text-slate-100" : "text-slate-300"}`}
              >
                {f.value}
              </dd>
            </div>
          ))}
        </dl>
      )}

      {card.warnings.length > 0 && (
        <ul className="space-y-0.5 rounded border border-amber-700/60 bg-amber-950/30 px-2 py-1">
          {card.warnings.map((w) => (
            <li key={w} className="text-[11px] text-amber-200">
              · {w}
            </li>
          ))}
        </ul>
      )}

      {card.body_text !== null && card.body_text !== undefined && (
        <div>
          <pre className="max-h-40 overflow-auto whitespace-pre-wrap rounded bg-slate-900/50 p-2 text-[11px] text-slate-300">
            {expanded || !long ? body : `${body.slice(0, 400)}…`}
          </pre>
          {long && (
            <button
              onClick={() => setExpanded((v) => !v)}
              className="mt-0.5 text-[10px] text-slate-400 hover:text-slate-200"
            >
              {expanded ? "свернуть" : "показать полностью"}
            </button>
          )}
        </div>
      )}

      <button
        onClick={() => setShowRaw((v) => !v)}
        className="text-[10px] text-slate-400 hover:text-slate-300"
      >
        {showRaw ? "скрыть аргументы" : "показать аргументы"}
      </button>
      {showRaw && (
        <pre className="max-h-32 overflow-auto rounded bg-slate-900/60 p-2 text-[10px] text-slate-400">
          {JSON.stringify(card.raw_args, null, 2)}
        </pre>
      )}
    </div>
  );
}

export function AssistantPanel() {
  const { isDegraded } = useDegradedMode();
  const agentName = useAgentName();
  const shell = useShellLayout();
  const router = useRouter();
  const pathname = usePathname();
  // handleServerMessage is bound once by the transport, so it reads the
  // current page through a ref.
  const pathnameRef = useRef(pathname);
  pathnameRef.current = pathname;
  const lastToolArgsRef = useRef<Map<string, Record<string, unknown>>>(
    new Map(),
  );
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [isConnected, setIsConnected] = useState(false);
  const [isLegacyChat, setIsLegacyChat] = useState(false);
  const [selectedArchiveMessageIds, setSelectedArchiveMessageIds] = useState<Set<string>>(
    new Set(),
  );
  const [isArchiveImporting, setIsArchiveImporting] = useState(false);
  const [durableRunId, setDurableRunId] = useState<string | null>(null);
  const [durableConfirmation, setDurableConfirmation] = useState<DurableContinuation | null>(null);
  const [decisionPending, setDecisionPending] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  const [attachedFiles, setAttachedFiles] = useState<AttachedFile[]>([]);
  const [activeTodo, setActiveTodo] = useState<TodoItem[]>([]);
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(null);
  const [isSessionsLoading, setIsSessionsLoading] = useState(false);
  const [isCreatingSession, setIsCreatingSession] = useState(false);
  const [isSessionMenuOpen, setIsSessionMenuOpen] = useState(false);
  const [sessionSearch, setSessionSearch] = useState("");
  const sessionMenuRef = useRef<HTMLDivElement>(null);
  const [isHistoryLoading, setIsHistoryLoading] = useState(true);
  const [isDragging, setIsDragging] = useState(false);
  const [workerModel, setWorkerModel] = useState<string | null>(null);
  const [activeToolCall, setActiveToolCall] = useState<string | null>(null);
  const [activeToolLabel, setActiveToolLabel] = useState<string | null>(null);
  const [lastTurnTools, setLastTurnTools] = useState<string[]>([]);
  const [ratings, setRatings] = useState<Record<string, 1 | -1>>({});
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const transportRef = useRef<DurableChatTransport | null>(null);
  const streamingIdRef = useRef<string | null>(null);
  const tgStreamingIdRef = useRef<string | null>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const mentions = useMentions(input, setInput, inputRef);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [native, setNative] = useState(false);
  const [voiceOk, setVoiceOk] = useState(false);
  const [listening, setListening] = useState(false);
  const dragCounterRef = useRef(0);
  // Сообщение, к которому человек сейчас пишет «как надо было».
  const [feedbackFor, setFeedbackFor] = useState<string | null>(null);
  const [feedbackText, setFeedbackText] = useState("");
  const activeHistoryLoadRef = useRef<string | null>(null);
  const archiveImportRequestsRef = useRef<Map<string, string>>(new Map());
  const currentSessionIdRef = useRef<string | null>(null);
  const currentTurnToolsRef = useRef<string[]>([]);
  const sessionIdRef = useRef<string>(genId());
  const [reasoningMode, setReasoningMode] = useState<"normal" | "strict">(
    "normal",
  );
  const [webSearchMode, setWebSearchMode] = useState<"auto" | "deep">("auto");

  const restoreSessionFromStorage = useCallback(() => {
    if (typeof window === "undefined") return null;
    return window.localStorage.getItem("aidocs.currentSessionId");
  }, []);

  const persistSessionToStorage = useCallback((sessionId: string | null) => {
    if (typeof window === "undefined") return;
    if (!sessionId) {
      window.localStorage.removeItem("aidocs.currentSessionId");
      return;
    }
    window.localStorage.setItem("aidocs.currentSessionId", sessionId);
  }, []);

  const hydrateMessages = useCallback(async (sessionId: string) => {
    activeHistoryLoadRef.current = sessionId;
    setSelectedArchiveMessageIds(new Set());
    setIsHistoryLoading(true);
    try {
      const history = await getChatMessages(sessionId);
      if (activeHistoryLoadRef.current !== sessionId) return;
      const nextMessages: ChatMessage[] = history
        .map((msg) => {
          const role = msg.role as MessageRole;
          if (
            ![
              "user",
              "assistant",
              "tool",
              "approval",
              "error",
              "status",
            ].includes(role)
          ) {
            return null;
          }
          const meta = (msg.metadata ?? {}) as Record<string, unknown>;
          return {
            id: msg.id,
            role,
            content: msg.content ?? undefined,
            tool: typeof meta.tool === "string" ? meta.tool : undefined,
            args:
              meta.args && typeof meta.args === "object"
                ? (meta.args as Record<string, unknown>)
                : undefined,
            result: meta.result !== undefined ? meta.result : undefined,
            clarify: asClarify(msg.metadata?.clarify),
            webSources: asWebSources(msg.metadata?.web_sources),
            attachments:
              msg.attachments
                ?.filter((item) => item.document_id)
                .map((item) => ({
                  name: item.file_name,
                  docId: item.document_id!,
                  mimeType: item.mime_type ?? undefined,
                  sizeBytes: item.size_bytes ?? undefined,
                  archiveAttachmentId: item.id,
                })) ?? [],
          } as ChatMessage;
        })
        .filter(Boolean) as ChatMessage[];
      setMessages(nextMessages);
      await transportRef.current?.watchSession(sessionId, new Set(nextMessages.map((message) => message.id)));
    } catch {
      if (activeHistoryLoadRef.current === sessionId) {
        setMessages([]);
      }
    } finally {
      if (activeHistoryLoadRef.current === sessionId) {
        setIsHistoryLoading(false);
      }
    }
  }, []);

  const refreshSessions = useCallback(async () => {
    setIsSessionsLoading(true);
    try {
      const items = await listChatSessions();
      setSessions(items);
      const restored = restoreSessionFromStorage();
      const fallback = items[0]?.id ?? null;
      const cur = currentSessionIdRef.current;
      const nextSession =
        cur && items.some((x) => x.id === cur)
          ? cur
          : restored && items.some((x) => x.id === restored)
            ? restored
            : fallback;
      if (nextSession) {
        currentSessionIdRef.current = nextSession;
        setCurrentSessionId(nextSession);
        persistSessionToStorage(nextSession);
        await hydrateMessages(nextSession);
      } else {
        const created = await createChatSession("Новый чат");
        currentSessionIdRef.current = created.id;
        setSessions([created]);
        setCurrentSessionId(created.id);
        persistSessionToStorage(created.id);
        setMessages([]);
        setIsHistoryLoading(false);
      }
    } catch {
      setIsHistoryLoading(false);
    } finally {
      setIsSessionsLoading(false);
    }
  }, [hydrateMessages, persistSessionToStorage, restoreSessionFromStorage]);

  const reloadSessionListOnly = useCallback(async () => {
    try {
      const items = await listChatSessions();
      setSessions(items);
    } catch {
      // Список чатов не обновился — прежний остаётся на экране, а текущий
      // разговор от этого не страдает. Прерывать его сообщением об ошибке
      // было бы хуже самой ошибки.
    }
  }, []);

  const connect = useCallback(() => {
    transportRef.current = new DurableChatTransport(handleServerMessage);
    setIsConnected(true);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    connect();
    return () => transportRef.current?.close();
  }, [connect]);

  useEffect(() => {
    currentSessionIdRef.current = currentSessionId;
  }, [currentSessionId]);

  useEffect(() => {
    if (!isSessionMenuOpen) return;
    function onPointerDown(e: MouseEvent) {
      if (
        sessionMenuRef.current &&
        !sessionMenuRef.current.contains(e.target as Node)
      ) {
        setIsSessionMenuOpen(false);
      }
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setIsSessionMenuOpen(false);
      }
    }
    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [isSessionMenuOpen]);

  useEffect(() => {
    void refreshSessions();
    // Initial bootstrap only; avoid re-running when session id changes (would reset selection / hydrate).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    function refreshIfVisible() {
      if (document.visibilityState === "visible") {
        void reloadSessionListOnly();
      }
    }
    window.addEventListener("focus", refreshIfVisible);
    document.addEventListener("visibilitychange", refreshIfVisible);
    return () => {
      window.removeEventListener("focus", refreshIfVisible);
      document.removeEventListener("visibilitychange", refreshIfVisible);
    };
  }, [reloadSessionListOnly]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [input]);

  useEffect(() => {
    if (!isStreaming && !effectivelyOffline) {
      inputRef.current?.focus();
    }
  }, [isStreaming, isDegraded, isConnected]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key === "k") {
        e.preventDefault();
        inputRef.current?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    mutFetch("/api/ai/agent-config")
      .then((r) => r.json())
      .then((cfg: Record<string, unknown>) => {
        const m = (cfg.worker_model ?? cfg.model ?? "") as string;
        if (m) setWorkerModel(m);
      })
      .catch(() => {});
  }, []);

  async function rateMessage(msg: ChatMessage, vote: 1 | -1, comment?: string) {
    if (ratings[msg.id] && comment === undefined) return;
    setRatings((prev) => ({ ...prev, [msg.id]: vote }));
    // «Плохо» без объяснения агент никак не может учесть. Просим одну строку
    // «как надо было» — она становится фактом памяти и, если известен
    // инструмент, предложением правила обучения.
    if (vote === -1 && comment === undefined) {
      setFeedbackFor(msg.id);
      return;
    }
    try {
      await mutFetch("/api/memory/rate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionIdRef.current,
          message_id: msg.id,
          rating: vote,
          comment: comment || null,
          tools_used: msg.toolsUsedInTurn ?? [],
        }),
      });
    } catch {
      // non-critical
    }
  }

  async function pinMessage(msg: ChatMessage) {
    if (!msg.content) return;
    try {
      await mutFetch("/api/memory/pin", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: msg.content.slice(0, 120),
          summary: msg.content.slice(0, 2000),
          scope: "project",
          kind: "pinned_fact",
        }),
      });
    } catch {
      // non-critical
    }
  }

  function handleServerMessage(data: Record<string, unknown>) {
    const type = data.type as string;
    if (type === "durable_run") {
      setDurableRunId(typeof data.run_id === "string" ? data.run_id : null);
      return;
    }
    if (type === "durable_confirmation") {
      setDurableConfirmation((data.checkpoint as DurableContinuation | null) ?? null);
      return;
    }
    if (type === "durable_decision_pending") {
      setDecisionPending(Boolean(data.pending));
      return;
    }
    if (type === "durable_mode") {
      setIsLegacyChat(Boolean(data.legacy));
      return;
    }
    if (type === "durable_state") {
      setIsStreaming(Boolean(data.active));
      return;
    }
    const isTelegram = data.source === "telegram";

    // ── Telegram user message (mirror) ──────────────────────────────────────
    if (type === "tg_user") {
      tgStreamingIdRef.current = null;
      setMessages((prev) => [
        ...prev,
        {
          id: genId(),
          role: "user",
          content: data.content as string,
          source: "telegram",
        },
      ]);
      return;
    }

    // ── Text / streaming ─────────────────────────────────────────────────────
    if (type === "text") {
      const content = (data.content as string) ?? "";
      if (isTelegram) {
        const sid = tgStreamingIdRef.current;
        if (sid) {
          setMessages((prev) =>
            prev.map((m) =>
              m.id === sid ? { ...m, content: (m.content ?? "") + content } : m,
            ),
          );
        } else {
          const id = genId();
          tgStreamingIdRef.current = id;
          setMessages((prev) => [
            ...prev,
            { id, role: "assistant", content, source: "telegram" },
          ]);
        }
        return;
      }
      const sid = streamingIdRef.current;
      if (sid) {
        setMessages((prev) =>
          prev.map((m) =>
            m.id === sid ? { ...m, content: (m.content ?? "") + content } : m,
          ),
        );
      } else {
        const id = genId();
        streamingIdRef.current = id;
        setIsStreaming(true);
        setMessages((prev) => [...prev, { id, role: "assistant", content }]);
      }
      return;
    }

    // ── Done ─────────────────────────────────────────────────────────────────
    if (type === "done") {
      if (isTelegram) {
        tgStreamingIdRef.current = null;
        return;
      }
      const sid = streamingIdRef.current;
      const toolsSnapshot = [...currentTurnToolsRef.current];
      const chips = Array.isArray(data.action_chips)
        ? (data.action_chips as ActionChip[])
        : [];
      if (sid) {
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== sid) return m;
            return {
              ...m,
              ...(toolsSnapshot.length > 0
                ? { toolsUsedInTurn: toolsSnapshot }
                : {}),
              ...(chips.length > 0 ? { actionChips: chips } : {}),
            };
          }),
        );
        if (toolsSnapshot.length > 0) setLastTurnTools(toolsSnapshot);
      }
      currentTurnToolsRef.current = [];
      streamingIdRef.current = null;
      setIsStreaming(false);
      setActiveToolCall(null);
      setActiveToolLabel(null);
      void reloadSessionListOnly();
      return;
    }

    if (type === "workspace.publish_started" && typeof window !== "undefined") {
      // Show the desktop "preparing…" placeholder while the block is produced.
      window.dispatchEvent(new CustomEvent("workspace-pending"));
    }
    if (
      type === "status" ||
      type === "orchestrator.status" ||
      type === "worker.assigned" ||
      type === "workspace.publish_started" ||
      type === "workspace.publish_verified" ||
      type === "audit.passed" ||
      type === "audit.failed" ||
      type === "capability_gap.detected"
    ) {
      if (isTelegram) return;
      setMessages((prev) => [
        ...prev,
        {
          id: genId(),
          role: "status",
          content: data.content as string,
        },
      ]);
      return;
    }

    if (type === "session") {
      const sessionId = (data.session_id as string) || null;
      if (sessionId) {
        currentSessionIdRef.current = sessionId;
        setCurrentSessionId(sessionId);
        persistSessionToStorage(sessionId);
        setSessions((prev) => {
          if (prev.some((x) => x.id === sessionId)) return prev;
          return [
            {
              id: sessionId,
              title: "Новый чат",
              user_key: "anonymous",
              created_at: new Date().toISOString(),
              updated_at: new Date().toISOString(),
              last_message_at: new Date().toISOString(),
            },
            ...prev,
          ];
        });
        void reloadSessionListOnly();
      }
      return;
    }

    if (type === "chat.session_updated") {
      const sessionId = data.session_id as string | undefined;
      const title = data.title as string | undefined;
      if (sessionId && title) {
        setSessions((prev) =>
          prev.map((session) =>
            session.id === sessionId ? { ...session, title } : session,
          ),
        );
      }
      void reloadSessionListOnly();
      return;
    }

    // ── Tool call / result (skip Telegram mirror — too noisy) ─────────────────
    if (type === "tool_call") {
      if (isTelegram) return;
      const toolName = data.tool as string;
      const toolArgs = (data.args as Record<string, unknown> | undefined) ?? undefined;
      if (toolArgs) {
        lastToolArgsRef.current.set(toolName, toolArgs);
      }
      setActiveToolCall(toolName);
      setActiveToolLabel(formatToolMessageLabel(toolName, toolArgs, "calling"));
      if (!currentTurnToolsRef.current.includes(toolName)) {
        currentTurnToolsRef.current = [
          ...currentTurnToolsRef.current,
          toolName,
        ];
      }
      setMessages((prev) => [
        ...prev,
        {
          id: genId(),
          role: "tool",
          tool: toolName,
          args: toolArgs,
          status: "calling",
        },
      ]);
      return;
    }
    if (type === "tool_result") {
      if (isTelegram) return;
      const toolName = data.tool as string;
      const callArgs = lastToolArgsRef.current.get(toolName);
      if (toolName === "cad_editor" || toolName === "image_studio") {
        const rawRes = data.result as Record<string, unknown> | undefined;
        const unwrapped =
          rawRes &&
          typeof rawRes === "object" &&
          "version" in rawRes &&
          rawRes.data &&
          typeof rawRes.data === "object"
            ? (rawRes.data as Record<string, unknown>)
            : rawRes;
        const action = String(callArgs?.action ?? "");
        const mutating = new Set([
          "add_feature",
          "update_feature",
          "delete_feature",
          "pattern_feature",
          "correct_assertions",
          "restore_revision",
          "rebuild",
          "patch_ir",
          "revert_ir",
          "solve_constraints",
          "accept_vectorize",
        ]);
        const ok =
          !rawRes ||
          (rawRes.ok !== false && !("error" in (unwrapped ?? {})));
        if (mutating.has(action) && ok) {
          const generationId = String(
            unwrapped?.generation_id ?? callArgs?.generation_id ?? "",
          );
          const rebuildTaskId =
            typeof unwrapped?.rebuild_task_id === "string"
              ? unwrapped.rebuild_task_id
              : null;
          if (generationId) {
            window.dispatchEvent(
              new CustomEvent("cad-document-updated", {
                detail: {
                  generationId,
                  tool: toolName,
                  action,
                  rebuildTaskId,
                  result: unwrapped,
                },
              }),
            );
          }
        }
      }
      setMessages((prev) => {
        const idx = [...prev]
          .reverse()
          .findIndex(
            (m) =>
              m.role === "tool" &&
              m.tool === toolName &&
              m.status === "calling",
          );
        if (idx === -1) return prev;
        const realIdx = prev.length - 1 - idx;
        return prev.map((m, i) =>
          i === realIdx ? { ...m, status: "done", result: data.result } : m,
        );
      });
      return;
    }

    // W5/W6: the checked answer replaces the draft; its sources go with it.
    if (type === "answer.revised" || type === "web.sources") {
      if (isTelegram) return;
      setMessages((prev) => {
        const idx = [...prev].reverse().findIndex((m) => m.role === "assistant");
        if (idx === -1) return prev;
        const realIdx = prev.length - 1 - idx;
        return prev.map((m, i) => {
          if (i !== realIdx) return m;
          if (type === "web.sources") return { ...m, webSources: asWebSources(data.sources) };
          const content = typeof data.content === "string" ? data.content : "";
          return content.trim() ? { ...m, content } : m;
        });
      });
      return;
    }

    // Live Hermes-style todo checklist updates for multi-step engineering tasks.
    if (type === "todo.updated") {
      const rawItems = Array.isArray(data.items) ? data.items : [];
      const parsed: TodoItem[] = rawItems
        .filter((it): it is Record<string, unknown> => Boolean(it) && typeof it === "object")
        .map((it, idx) => ({
          id: String(it.id ?? `step-${idx + 1}`),
          title: String(it.title ?? ""),
          status: (["pending", "in_progress", "done", "skipped"].includes(String(it.status))
            ? String(it.status)
            : "pending") as TodoItem["status"],
          note: typeof it.note === "string" ? it.note : undefined,
        }))
        .filter((it) => it.title.length > 0);
      setActiveTodo(parsed);
      return;
    }

    // Downloadable files created by workbench.run_python / workbench.create_file / tech.export_gost_forms.
    if (type === "artifacts.created") {
      const rawFiles = Array.isArray(data.files) ? data.files : [];
      const parsedFiles: GeneratedArtifact[] = rawFiles
        .filter((f): f is Record<string, unknown> => Boolean(f) && typeof f === "object" && typeof f.download_url === "string")
        .map((f) => ({
          document_id: String(f.document_id ?? ""),
          file_name: String(f.file_name ?? "file"),
          file_size: typeof f.file_size === "number" ? f.file_size : undefined,
          mime_type: typeof f.mime_type === "string" ? f.mime_type : undefined,
          download_url: String(f.download_url),
        }));
      if (parsedFiles.length > 0) {
        setMessages((prev) => {
          const idx = [...prev].reverse().findIndex((m) => m.role === "assistant");
          if (idx === -1) {
            return [
              ...prev,
              {
                id: genId(),
                role: "assistant",
                content: "Подготовил файлы для скачивания:",
                generatedFiles: parsedFiles,
              },
            ];
          }
          const realIdx = prev.length - 1 - idx;
          return prev.map((m, i) => {
            if (i !== realIdx) return m;
            const existing = m.generatedFiles ?? [];
            const seen = new Set(existing.map((e) => e.download_url));
            const merged = [...existing, ...parsedFiles.filter((f) => !seen.has(f.download_url))];
            return { ...m, generatedFiles: merged };
          });
        });
      }
      return;
    }

    // Варианты ответа на вопрос агента — к его последнему сообщению.
    if (type === "clarify") {
      const clarify = asClarify(data);
      if (!clarify || isTelegram) return;
      setMessages((prev) => {
        const idx = [...prev].reverse().findIndex((m) => m.role === "assistant");
        if (idx === -1) return prev;
        const realIdx = prev.length - 1 - idx;
        return prev.map((m, i) => (i === realIdx ? { ...m, clarify } : m));
      });
      return;
    }

    // ── Approval (skip Telegram — handled by inline buttons) ─────────────────
    // Что агент собирается сделать в этом шаге — до выполнения.
    if (type === "plan") {
      const rawSteps = (data.steps as { text?: string; irreversible?: boolean; tool?: string }[]) ?? [];
      const steps = normalizeAndCompactPlanSteps(rawSteps);
      if (steps.length) {
        setMessages((prev) => [
          ...prev,
          {
            id: genId(),
            role: "plan",
            planSteps: steps,
          },
        ]);
      }
      return;
    }

    if (type === "approval_request") {
      const card = (data.card as ApprovalCard | undefined) ?? undefined;
      const irreversible = Boolean(data.irreversible ?? card?.irreversible);
      if (isTelegram) return;
      const approvalId = genId();

      // Durable execution accepts decisions only through the server-issued
      // checkpoint card below. A legacy approval event is display-only: its
      // approval_id/db_id is not authority to resume a stopped WorkOrder.

      setMessages((prev) => [
        ...prev,
        {
          id: approvalId,
          role: "approval",
          tool: data.tool as string,
          args: data.args as Record<string, unknown>,
          preview: data.preview as string,
          card,
          irreversible,
          approvalId:
            typeof data.approval_id === "string" && data.approval_id
              ? data.approval_id
              : undefined,
          dbId:
            typeof data.db_id === "string" && data.db_id ? data.db_id : undefined,
          status: "unsupported",
        },
      ]);
      return;
    }

    // ── Canvas ────────────────────────────────────────────────────────────────
    // Публикация открывает Рабочий стол: так просил владелец (2026-10-23).
    // Чат живёт в общей раскладке, поэтому переход его не сбрасывает; на
    // мобильном чат — отдельная страница /assistant, там остаётся кнопка.
    if (type === "canvas" || type === "workspace.updated") {
      window.dispatchEvent(new CustomEvent("workspace-blocks-updated"));
      if (
        !data.replayed &&
        pathnameRef.current !== "/" &&
        pathnameRef.current !== "/assistant" &&
        !pathnameRef.current?.startsWith("/cad")
      ) {
        router.push("/");
      }
      setMessages((prev) => [
        ...prev,
        {
          id: genId(),
          role: "status",
          content: "published_to_workspace",
        },
      ]);
      return;
    }

    // ── Error ─────────────────────────────────────────────────────────────────
    if (type === "error") {
      if (isTelegram) {
        tgStreamingIdRef.current = null;
        return;
      }
      streamingIdRef.current = null;
      setIsStreaming(false);
      setMessages((prev) => [
        ...prev,
        {
          id: genId(),
          role: "error",
          content: data.content as string,
        },
      ]);
    }
  }

  function appendAssistant(text: string) {
    setMessages((prev) => [
      ...prev,
      { id: genId(), role: "assistant", content: text },
    ]);
  }

  async function uploadFile(
    af: AttachedFile,
    sourceChannel = "chat",
  ): Promise<string | null> {
    const form = new FormData();
    form.append("file", af.file);
    const params = new URLSearchParams({ source_channel: sourceChannel });
    if (currentSessionId) params.set("chat_session_id", currentSessionId);
    const res = await mutFetch(`/api/documents/ingest?${params.toString()}`, {
      method: "POST",
      body: form,
    });
    if (!res.ok) {
      let detail = `Ошибка ${res.status}`;
      try {
        const errBody = (await res.json()) as { detail?: string | { error?: string } };
        if (typeof errBody.detail === "string") detail = errBody.detail;
        else if (errBody.detail && typeof errBody.detail.error === "string") detail = errBody.detail.error;
      } catch {
        // ignore non-JSON error bodies
      }
      throw new Error(detail);
    }
    const body = (await res.json()) as Record<string, unknown>;
    return (body.document_id ?? body.id ?? null) as string | null;
  }

  function handleFiles(files: FileList | File[], sourceChannel = "chat") {
    const newFiles: AttachedFile[] = Array.from(files).map((f) => ({
      id: genId(),
      file: f,
      name: f.name,
      size: f.size,
      status: "uploading" as AttachedFileStatus,
    }));
    setAttachedFiles((prev) => [...prev, ...newFiles]);

    for (const af of newFiles) {
      uploadFile(af, sourceChannel)
        .then((docId) => {
          setAttachedFiles((prev) =>
            prev.map((x) =>
              x.id === af.id
                ? { ...x, status: "uploaded", docId: docId ?? undefined }
                : x,
            ),
          );
        })
        .catch((err: Error) => {
          setAttachedFiles((prev) =>
            prev.map((x) =>
              x.id === af.id
                ? { ...x, status: "error", error: err.message }
                : x,
            ),
          );
        });
    }
  }

  function removeAttachment(id: string) {
    setAttachedFiles((prev) => prev.filter((x) => x.id !== id));
  }

  // Detect the native shell + voice availability (client-only; panel is ssr:false).
  useEffect(() => {
    setNative(isNative());
    void speechAvailable().then(setVoiceOk);
  }, []);

  // Capture a document with the native camera/scanner and attach it to the chat.
  async function captureToChat() {
    try {
      const files = await scanDocument();
      if (files.length) handleFiles(files, "mobile_chat");
    } catch (e) {
      console.error("captureToChat failed", e);
    }
  }

  // Dictate a query to AI-DOCS (speech-to-text), appending to the input.
  async function startDictation() {
    if (listening) return;
    setListening(true);
    try {
      const text = await dictate();
      if (text) setInput((prev) => (prev ? `${prev} ${text}` : text));
    } finally {
      setListening(false);
    }
  }

  function sendMessage() {
    if (isLegacyChat || isStreaming || isHistoryLoading) return;
    const hasText = input.trim().length > 0;
    const uploadedFiles = attachedFiles.filter((f) => f.status === "uploaded");
    const hasFiles = uploadedFiles.length > 0;

    if (
      (!hasText && !hasFiles) ||
      !transportRef.current ||
      !transportRef.current.isOpen
    )
      return;

    const isUploading = attachedFiles.some((f) => f.status === "uploading");
    if (isUploading) return;

    let content = input.trim();
    if (webSearchMode === "deep" && content) {
      content = `[Глубокий веб-поиск: обязательно проверь в интернете через search.plan и search.research(mode=deep) со ссылками]\n${content}`;
    }

    if (uploadedFiles.length > 0) {
      const refs = uploadedFiles
        .map((f) =>
          f.docId
            ? `- ${f.name} (document_id=${f.docId})`
            : `- ${f.name} (загрузка завершена, id недоступен)`,
        )
        .join("\n");
      const suffix = `\n\nПрикреплённые файлы:\n${refs}`;
      content = content ? content + suffix : suffix.trimStart();
    }

    const displayContent = input.trim() || undefined;
    const msgAttachments = uploadedFiles
      .filter((f) => f.docId)
      .map((f) => ({
        name: f.name,
        docId: f.docId!,
        mimeType: f.file.type || undefined,
        sizeBytes: f.size,
      }));

    setActiveTodo([]);
    setMessages((prev) => [
      ...prev,
      {
        id: genId(),
        role: "user",
        content: displayContent,
        attachments: msgAttachments.length > 0 ? msgAttachments : undefined,
      },
    ]);

    transportRef.current.send(
      JSON.stringify(
        buildDurableUserCommand(
          content,
          currentSessionId,
          msgAttachments.map((item) => ({
            document_id: item.docId,
            file_name: item.name,
            mime_type: item.mimeType,
            size_bytes: item.sizeBytes,
          })),
          reasoningMode,
          mentions.takeReferences(content),
        ),
      ),
    );
    setInput("");
    setAttachedFiles([]);
    setLastTurnTools([]);
    currentTurnToolsRef.current = [];
    setIsStreaming(true);
  }

  // Programmatic ask — used by other pages (e.g. the invoices «Спросить AI-DOCS»
  // button) via a window `aidocs:ask` CustomEvent. Queues until the socket opens.
  const pendingAskRef = useRef<string | null>(null);
  const sendAgentText = useCallback(
    (text: string) => {
      if (isLegacyChat || isStreaming || isHistoryLoading) return;
      const content = text.trim();
      if (!content) return;
      if (!transportRef.current || !transportRef.current.isOpen) {
        pendingAskRef.current = content;
        return;
      }
      setMessages((prev) => [...prev, { id: genId(), role: "user", content }]);
      transportRef.current.send(
        JSON.stringify(
          buildDurableUserCommand(content, currentSessionId, [], reasoningMode),
        ),
      );
      setLastTurnTools([]);
      currentTurnToolsRef.current = [];
      setIsStreaming(true);
      inputRef.current?.focus();
    },
    [currentSessionId, reasoningMode, isLegacyChat, isStreaming, isHistoryLoading],
  );

  useEffect(() => {
    const handler = (e: Event) => {
      const detail = (e as CustomEvent<{ text?: string }>).detail;
      if (detail?.text) sendAgentText(detail.text);
    };
    window.addEventListener("aidocs:ask", handler);
    return () => window.removeEventListener("aidocs:ask", handler);
  }, [sendAgentText]);

  // Consume a pending prompt stashed by ResizableLayout on mobile when the user
  // tapped «Спросить Свету» on another page before /assistant was mounted.
  useEffect(() => {
    try {
      const raw = sessionStorage.getItem("aidocs:pending-ask");
      if (!raw) return;
      sessionStorage.removeItem("aidocs:pending-ask");
      const parsed = JSON.parse(raw) as { text?: string };
      if (parsed?.text) {
        pendingAskRef.current = parsed.text.trim();
      }
    } catch {
      /* ignore malformed storage */
    }
  }, []);

  useEffect(() => {
    if (isConnected && pendingAskRef.current) {
      const text = pendingAskRef.current;
      pendingAskRef.current = null;
      sendAgentText(text);
    }
  }, [isConnected, sendAgentText]);

  // A legacy approval card is display-only: decisions go through the
  // server-issued checkpoint card, and capability proposals are no longer
  // decided at all (E48, the server answers 410). Any click just closes the
  // old card as unsupported instead of pretending it was approved.
  function handleApproval(msgId: string) {
    setMessages((prev) =>
      prev.map((m) => (m.id === msgId ? { ...m, status: "unsupported" } : m)),
    );
  }

  function stopGeneration() {
    if (!transportRef.current || !transportRef.current.isOpen) {
      streamingIdRef.current = null;
      setIsStreaming(false);
      return;
    }
    transportRef.current.send(JSON.stringify({ type: "stop" }));
  }

  const resetSessionViewState = useCallback((nextSessionId: string | null) => {
    activeHistoryLoadRef.current = nextSessionId;
    currentSessionIdRef.current = nextSessionId;
    streamingIdRef.current = null;
    tgStreamingIdRef.current = null;
    currentTurnToolsRef.current = [];
    setCurrentSessionId(nextSessionId);
    setMessages([]);
    setActiveTodo([]);
    setLastTurnTools([]);
    setActiveToolCall(null);
    setActiveToolLabel(null);
    setIsStreaming(false);
    setDurableRunId(null);
    setDurableConfirmation(null);
    setDecisionPending(false);
    setIsLegacyChat(false);
    setSelectedArchiveMessageIds(new Set());
    setAttachedFiles([]);
    setFeedbackFor(null);
    setFeedbackText("");
  }, []);

  async function handleCreateNewChat() {
    if (isCreatingSession) return;
    setIsCreatingSession(true);
    setIsSessionMenuOpen(false);
    setSessionSearch("");
    try {
      const created = await createChatSession("Новый чат");
      resetSessionViewState(created.id);
      setIsHistoryLoading(false);
      setInput("");
      persistSessionToStorage(created.id);
      setSessions((prev) => [
        created,
        ...prev.filter((x) => x.id !== created.id),
      ]);
      // watchSession increments transport generation synchronously before any network await,
      // preventing stale events from the previous session from leaking into the new chat.
      const watchPromise = transportRef.current?.watchSession(created.id);
      await watchPromise;
      try {
        const items = await listChatSessions();
        setSessions((prev) => {
          const activeId = currentSessionIdRef.current;
          if (items.some((x) => x.id === created.id) || activeId !== created.id) {
            return items;
          }
          const preserved = prev.find((x) => x.id === created.id) ?? created;
          return [preserved, ...items];
        });
      } catch {
        // Keep optimistic session list if refresh fails.
      }
      inputRef.current?.focus();
    } catch (err) {
      notifyError(
        "Не удалось создать новый чат",
        err instanceof Error ? err.message : undefined,
      );
    } finally {
      setIsCreatingSession(false);
    }
  }

  async function handleImportArchive() {
    if (!currentSessionId || selectedArchiveMessageIds.size === 0 || isArchiveImporting) return;
    const selectedMessages = messages.filter(
      (message) =>
        selectedArchiveMessageIds.has(message.id) &&
        (message.role === "user" || message.role === "assistant"),
    );
    if (selectedMessages.length === 0) return;
    const attachmentIds = selectedMessages.flatMap((message) =>
      (message.attachments ?? [])
        .map((attachment) => attachment.archiveAttachmentId)
        .filter((id): id is string => !!id),
    );
    const operationKey = JSON.stringify({
      source: currentSessionId,
      messages: selectedMessages.map((message) => message.id).sort(),
      attachments: [...attachmentIds].sort(),
    });
    let requestId = archiveImportRequestsRef.current.get(operationKey);
    if (!requestId) {
      const persisted = readArchiveImportRequests();
      if (!persisted) {
        notifyError(
          "Архивный контекст не перенесён",
          "Браузер не может сохранить ключ безопасного повтора.",
        );
        return;
      }
      requestId = persisted[operationKey] || crypto.randomUUID();
      archiveImportRequestsRef.current.set(operationKey, requestId);
      persisted[operationKey] = requestId;
      if (!writeArchiveImportRequests(persisted)) {
        archiveImportRequestsRef.current.delete(operationKey);
        notifyError(
          "Архивный контекст не перенесён",
          "Браузер не может сохранить ключ безопасного повтора.",
        );
        return;
      }
    }
    setIsArchiveImporting(true);
    try {
      const imported = await importArchivedConversation(currentSessionId, {
        request_id: requestId,
        message_ids: selectedMessages.map((message) => message.id),
        attachment_ids: attachmentIds,
      });
      archiveImportRequestsRef.current.delete(operationKey);
      const persisted = readArchiveImportRequests();
      if (persisted) {
        delete persisted[operationKey];
        writeArchiveImportRequests(persisted);
      }
      const items = await listChatSessions();
      setSessions(items);
      currentSessionIdRef.current = imported.target_session_id;
      setCurrentSessionId(imported.target_session_id);
      persistSessionToStorage(imported.target_session_id);
      setMessages([]);
      setSelectedArchiveMessageIds(new Set());
      setIsLegacyChat(false);
      await transportRef.current?.watchSession(imported.target_session_id);
    } catch {
      notifyError(
        "Архивный контекст не перенесён",
        "Проверьте доступ к выбранным сообщениям и вложениям.",
      );
    } finally {
      setIsArchiveImporting(false);
    }
  }

  function toggleArchiveMessage(messageId: string) {
    setSelectedArchiveMessageIds((current) => {
      const next = new Set(current);
      if (next.has(messageId)) next.delete(messageId);
      else next.add(messageId);
      return next;
    });
  }

  async function handleSelectChat(sessionId: string) {
    setIsSessionMenuOpen(false);
    setSessionSearch("");
    if (!sessionId || sessionId === currentSessionId) return;
    resetSessionViewState(sessionId);
    persistSessionToStorage(sessionId);
    await hydrateMessages(sessionId);
  }

  async function handleShareCurrentChat() {
    if (!currentSessionId) return;
    try {
      const res = await mutFetch(
        `/api/chat/sessions/${currentSessionId}/share`,
        {
          method: "POST",
        },
      );
      if (!res.ok) return;
      const data = (await res.json()) as { token: string };
      const link = `${window.location.origin}/chat/share/${data.token}`;
      await navigator.clipboard.writeText(link);
      alert(`Ссылка скопирована:\n${link}`);
    } catch {
      // non-critical
    }
  }

  async function handleDeleteCurrentChat() {
    if (!currentSessionId) return;
    setIsSessionMenuOpen(false);
    setSessionSearch("");
    try {
      await deleteChatSession(currentSessionId);
    } catch {
      return;
    }
    const remainingAfterDelete = await listChatSessions();
    setSessions(remainingAfterDelete);
    if (remainingAfterDelete.length > 0) {
      const next = remainingAfterDelete[0]!.id;
      resetSessionViewState(next);
      persistSessionToStorage(next);
      await hydrateMessages(next);
    } else {
      try {
        const created = await createChatSession("Новый чат");
        resetSessionViewState(created.id);
        setIsHistoryLoading(false);
        setSessions([created]);
        persistSessionToStorage(created.id);
        await transportRef.current?.watchSession(created.id);
      } catch {
        resetSessionViewState(null);
        setIsHistoryLoading(false);
        persistSessionToStorage(null);
      }
    }
  }

  const isUploading = attachedFiles.some((f) => f.status === "uploading");
  const effectivelyOffline = (isDegraded && !isConnected) || isLegacyChat;
  const canSend =
    !effectivelyOffline &&
    !isStreaming &&
    !isUploading &&
    (input.trim().length > 0 ||
      attachedFiles.some((f) => f.status === "uploaded"));

  return (
    <aside
      className={`relative w-full min-w-0 h-full bg-[var(--shell-bg)] border-l flex flex-col overflow-hidden transition-colors ${isDragging ? "border-sky-500 bg-slate-900" : "border-slate-800/90"}`}
      style={{ backgroundImage: "var(--shell-glow-right)" }}
      onDragEnter={(e) => {
        e.preventDefault();
        dragCounterRef.current++;
        setIsDragging(true);
      }}
      onDragLeave={() => {
        dragCounterRef.current--;
        if (dragCounterRef.current === 0) setIsDragging(false);
      }}
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault();
        dragCounterRef.current = 0;
        setIsDragging(false);
        if (e.dataTransfer.files.length > 0) {
          handleFiles(e.dataTransfer.files);
        }
      }}
    >
      {/* Header */}
      <div className="border-b border-slate-800/90">
        {isLegacyChat && (
          <p className="px-4 py-2 text-xs text-amber-200" role="status">
            Архивный чат: выберите сообщения для безопасного переноса в новый долговечный разговор.
          </p>
        )}
        {isLegacyChat && (
          <div className="flex items-center gap-2 px-4 pb-2 text-xs text-slate-300">
            <span>Выбрано: {selectedArchiveMessageIds.size}</span>
            <button
              type="button"
              onClick={() => void handleImportArchive()}
              disabled={selectedArchiveMessageIds.size === 0 || isArchiveImporting}
              className="rounded border border-amber-600 bg-amber-900/40 px-2 py-1 text-amber-100 disabled:opacity-50"
            >
              {isArchiveImporting ? "Переношу…" : "Продолжить с выбранным контекстом"}
            </button>
          </div>
        )}
        {durableRunId && <a className="block px-4 pb-2 text-xs text-blue-300 underline" href={`/work-orders/chat-journal?run_id=${encodeURIComponent(durableRunId)}`}>Журнал и сверка действий</a>}
        {durableConfirmation && "intent" in durableConfirmation && durableConfirmation.intent === "verified_commit" ? (
          <section aria-label="Продолжение после проверенного commit" className="m-3 rounded border border-sky-600 p-3 text-sm text-slate-100">
            <p><strong>Получатель уже зафиксировал результат.</strong> Сервер независимо сверил его с этой попыткой.</p>
            <p className="mb-2 text-xs text-slate-300">Это не разрешение эффекта задним числом и не повтор действия. Продолжится только безопасный хвост работы; следующие действия потребуют отдельных проверок и подтверждений.</p>
            <div className="flex flex-wrap gap-2">
              <button type="button" disabled={decisionPending || isStreaming} onClick={() => transportRef.current?.send(JSON.stringify({type: "resume", approved: true}))} className="rounded bg-sky-700 px-3 py-1 disabled:opacity-50">Продолжить после проверенного результата</button>
              <button type="button" disabled={decisionPending || isStreaming} onClick={() => transportRef.current?.send(JSON.stringify({type: "resume", approved: false}))} className="rounded border border-slate-500 px-3 py-1 disabled:opacity-50">Не продолжать</button>
            </div>
          </section>
        ) : durableConfirmation && !("intent" in durableConfirmation) && (
          <section aria-label="Подтверждение сохранённого действия" className="m-3 rounded border border-amber-600 p-3 text-sm text-slate-100">
            <p>Разрешить одно действие: <strong>{durableConfirmation.confirmation.tool}</strong>?</p>
            {durableConfirmation.preview && (
              <div aria-label="Что будет сделано" className="my-2 min-w-0 text-xs">
                <p className="mb-1 font-semibold text-slate-100">
                  {durableConfirmation.preview.title}
                  {durableConfirmation.preview.irreversible && <span className="ml-2 text-amber-300">необратимо</span>}
                </p>
                <dl className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] gap-x-2 gap-y-1">
                  {durableConfirmation.preview.fields.map((f) => (
                    <div key={f.label} className="contents">
                      <dt className="text-slate-400">{f.label}</dt>
                      <dd className={`break-words ${f.emphasis ? "font-semibold text-slate-100" : ""}`}>{f.value}</dd>
                    </div>
                  ))}
                </dl>
                {durableConfirmation.preview.body_text && (
                  <p className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded bg-slate-900/60 p-2">
                    {durableConfirmation.preview.body_text}{durableConfirmation.preview.body_truncated ? "…" : ""}
                  </p>
                )}
                {durableConfirmation.preview.warnings.map((w) => (
                  <p key={w} role="alert" className="mt-1 text-red-300">{w}</p>
                ))}
              </div>
            )}
            <details open={!durableConfirmation.preview} className="text-xs text-slate-400">
              <summary>Точные аргументы</summary>
              <pre className="my-2 max-h-48 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(durableConfirmation.confirmation.args, null, 2)}</pre>
            </details>
            <p className="mb-2 text-xs text-slate-300">Будут использованы именно эти аргументы. Разрешение действует 30 минут. Отказ окончателен для этого снимка.</p>
            <div className="flex flex-wrap gap-2">
              <button type="button" disabled={decisionPending || isStreaming} onClick={() => transportRef.current?.send(JSON.stringify({type: "resume", approved: true}))} className="rounded bg-amber-700 px-3 py-1 disabled:opacity-50">Разрешить действие</button>
              <button type="button" disabled={decisionPending || isStreaming} onClick={() => transportRef.current?.send(JSON.stringify({type: "resume", approved: false}))} className="rounded border border-slate-500 px-3 py-1 disabled:opacity-50">Отказать</button>
            </div>
          </section>
        )}
        <GpuStatusBar variant="dark" />
        <div className="px-3.5 py-2.5 flex min-w-0 items-center gap-2">
          <div className="relative flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-sky-500/25 via-blue-500/15 to-indigo-500/25 ring-1 ring-inset ring-sky-400/35 text-sky-300">
            <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
            <span
              aria-hidden="true"
              className={`absolute -bottom-0.5 -right-0.5 h-2 w-2 rounded-full ring-2 ring-[var(--shell-bg)] ${isConnected ? "bg-emerald-400" : "bg-slate-500"}`}
            />
          </div>
          <div className="flex min-w-0 items-center gap-1.5">
            <span className="font-display font-bold text-[15px] text-white shrink-0 leading-none">
              {agentName}
            </span>
            {isStreaming ? (
              <span className="shrink-0 rounded-full bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium text-sky-300 animate-pulse">
                думает...
              </span>
            ) : (
              <span className="shrink-0 text-[10px] text-slate-400">
                {isConnected ? "онлайн" : "офлайн"}
              </span>
            )}
            {!isLegacyChat && (
              <HelpTooltip
                compact
                label="Долговечный чат: задача работает независимо от вкладки"
                title={`Как работает ${agentName} (Durable Runtime)`}
                description="Задача выполняется на сервере с чекпоинтами и продолжает работу даже при закрытии или обновлении вкладки."
                bullets={[
                  "Отправка писем, утверждение счетов и правки таблиц всегда требуют вашего клика в карточке подтверждения.",
                  "Упоминайте документы через @ или прикрепляйте файлы — агент проанализирует их в контексте диалога.",
                  "После сетевого сбоя опасное действие не повторяется вслепую — проверяйте квитанцию в журнале действий.",
                ]}
                shortcut="Ctrl+J"
                articleId="agent-sveta"
              />
            )}
            {isUploading && (
              <span className="shrink-0 text-[10px] text-amber-400 animate-pulse">
                загружаю...
              </span>
            )}
          </div>
          <div className="ml-auto shrink-0 flex items-center gap-1.5">
            {workerModel && (
              <span
                title={workerModel}
                className="max-w-[120px] truncate text-[10px] text-slate-300 bg-slate-900 border border-slate-700/80 rounded-md px-1.5 py-0.5 font-mono"
              >
                {workerModel}
              </span>
            )}
            {shell && !shell.isStacked && (
              <div className="flex items-center gap-1">
                <div
                  role="group"
                  aria-label="Ширина панели агента"
                  className="inline-flex items-center rounded-lg border border-slate-800 bg-slate-900/90 p-0.5 gap-0.5"
                >
                  <button
                    type="button"
                    onClick={() => shell.applyChatPreset("standard")}
                    aria-label="Стандартная ширина панели агента"
                    aria-pressed={shell.chatPreset === "standard"}
                    title="Стандартная ширина (380 px)"
                    className={`rounded-md px-1.5 py-0.5 text-[10px] font-mono font-semibold transition-colors ${
                      shell.chatPreset === "standard"
                        ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                        : "text-slate-300 hover:bg-slate-800 hover:text-white"
                    }`}
                  >
                    1×
                  </button>
                  <button
                    type="button"
                    onClick={() => shell.applyChatPreset("wide")}
                    aria-label="Широкая панель агента"
                    aria-pressed={shell.chatPreset === "wide"}
                    title="Широкая панель (580 px)"
                    className={`flex h-5 w-5 items-center justify-center rounded-md transition-colors ${
                      shell.chatPreset === "wide"
                        ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                        : "text-slate-300 hover:bg-slate-800 hover:text-white"
                    }`}
                  >
                    <Columns2 className="h-3 w-3" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    onClick={() => shell.applyChatPreset("focus")}
                    aria-label="Режим фокуса панели агента"
                    aria-pressed={shell.chatPreset === "focus"}
                    title="Широкий режим совместной работы (56%)"
                    className={`flex h-5 w-5 items-center justify-center rounded-md transition-colors ${
                      shell.chatPreset === "focus"
                        ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                        : "text-slate-300 hover:bg-slate-800 hover:text-white"
                    }`}
                  >
                    <Maximize2 className="h-3 w-3" aria-hidden="true" />
                  </button>
                </div>
                <button
                  type="button"
                  onClick={shell.toggleChatCollapsed}
                  aria-label="Свернуть панель агента"
                  title="Свернуть панель агента (Ctrl+J)"
                  className="flex h-6 w-6 items-center justify-center rounded-lg border border-slate-800 bg-slate-900/90 text-slate-300 hover:border-slate-700 hover:bg-slate-800 hover:text-white transition-colors"
                >
                  <PanelRightClose className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            )}
          </div>
        </div>
        {/* Activity bar */}
        {(isStreaming && activeToolCall) ||
        (!isStreaming && lastTurnTools.length > 0) ? (
          <div className="px-4 pb-2 flex items-center gap-1.5 flex-wrap">
            {isStreaming && activeToolCall && (
              <span
                className="flex items-center gap-1 text-[10px] bg-blue-900/50 text-blue-300 border border-blue-700/50 rounded px-1.5 py-0.5 max-w-[280px] truncate"
                title={activeToolCall.replace(/__/g, ".")}
              >
                <svg
                  className="w-2.5 h-2.5 shrink-0 animate-spin"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                  />
                </svg>
                {activeToolLabel || formatCapabilityBadge(activeToolCall)}
              </span>
            )}
            {!isStreaming &&
              Array.from(
                lastTurnTools.reduce<Map<string, string[]>>((acc, tool) => {
                  const badge = formatCapabilityBadge(tool);
                  const list = acc.get(badge) ?? [];
                  list.push(tool.replace(/__/g, "."));
                  acc.set(badge, list);
                  return acc;
                }, new Map()),
              ).map(([badge, rawNames]) => (
                <span
                  key={badge}
                  className="text-[10px] bg-slate-700 text-slate-300 border border-slate-600 rounded px-1.5 py-0.5 truncate max-w-[180px]"
                  title={rawNames.join(", ")}
                >
                  {badge}
                </span>
              ))}
          </div>
        ) : null}
      </div>
      <div className="min-w-0 px-3 py-2 border-b border-slate-800/90 bg-slate-950/35 flex flex-col gap-2">
        <div ref={sessionMenuRef} className="relative w-full min-w-0">
          {(() => {
            const activeSession = sessions.find((s) => s.id === currentSessionId) ?? null;
            const activeTitle = activeSession?.title?.trim() || "Новый чат";
            const activeTime = activeSession
              ? formatSessionTime(activeSession.last_message_at ?? activeSession.updated_at)
              : "";
            const query = sessionSearch.trim().toLowerCase();
            const filteredSessions = query
              ? sessions.filter((s) =>
                  formatSessionLabel(s).toLowerCase().includes(query),
                )
              : sessions;

            return (
              <>
                <button
                  type="button"
                  onClick={() => setIsSessionMenuOpen((open) => !open)}
                  disabled={isSessionsLoading || isCreatingSession}
                  aria-label="Выбор сохраненного чата"
                  aria-haspopup="listbox"
                  aria-expanded={isSessionMenuOpen}
                  title={activeSession ? formatSessionLabel(activeSession) : "Выбор сохраненного чата"}
                  className="flex w-full max-w-full min-w-0 items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-100 hover:border-slate-700 focus:border-sky-500 transition-colors disabled:opacity-50"
                >
                  <MessageSquare
                    className="h-3.5 w-3.5 shrink-0 text-sky-400"
                    aria-hidden="true"
                  />
                  <span className="min-w-0 flex-1 truncate text-left font-medium">
                    {activeTitle}
                  </span>
                  {activeTime && (
                    <span className="shrink-0 font-mono text-[10px] text-slate-400">
                      {activeTime}
                    </span>
                  )}
                  <ChevronDown
                    aria-hidden="true"
                    className={`h-3.5 w-3.5 shrink-0 text-slate-400 transition-transform duration-150 ${
                      isSessionMenuOpen ? "rotate-180" : ""
                    }`}
                  />
                </button>

                {isSessionMenuOpen && (
                  <div className="absolute left-0 right-0 top-full z-40 mt-1.5 flex max-h-80 w-full max-w-full flex-col overflow-hidden rounded-xl border border-slate-700/90 bg-[var(--shell-popover)] shadow-2xl ring-1 ring-black/50">
                    {sessions.length > 4 && (
                      <div className="flex items-center gap-1.5 border-b border-slate-800/90 bg-slate-900/80 px-2.5 py-1.5">
                        <Search
                          className="h-3.5 w-3.5 shrink-0 text-slate-400"
                          aria-hidden="true"
                        />
                        <input
                          type="text"
                          value={sessionSearch}
                          onChange={(e) => setSessionSearch(e.target.value)}
                          aria-label="Поиск по сохраненным чатам"
                          placeholder="Найти чат…"
                          className="w-full min-w-0 bg-transparent text-xs text-slate-100 placeholder-slate-400 outline-none"
                        />
                      </div>
                    )}
                    <div
                      role="listbox"
                      aria-label="Сохраненные чаты"
                      className="shell-scroll overflow-y-auto p-1 space-y-0.5"
                    >
                      {filteredSessions.length === 0 ? (
                        <p className="px-2.5 py-3 text-center text-xs text-slate-400">
                          Чаты не найдены
                        </p>
                      ) : (
                        filteredSessions.map((session) => {
                          const isSelected = session.id === currentSessionId;
                          const title = session.title?.trim() || "Новый чат";
                          const ts = formatSessionTime(
                            session.last_message_at ?? session.updated_at,
                          );
                          return (
                            <button
                              key={session.id}
                              type="button"
                              role="option"
                              aria-selected={isSelected}
                              onClick={() => void handleSelectChat(session.id)}
                              title={formatSessionLabel(session)}
                              className={`flex w-full min-w-0 items-start gap-2 rounded-lg px-2.5 py-2 text-left transition-colors ${
                                isSelected
                                  ? "bg-sky-500/15 text-white ring-1 ring-inset ring-sky-400/30"
                                  : "text-slate-200 hover:bg-slate-800/80 hover:text-white"
                              }`}
                            >
                              <span className="mt-0.5 flex h-3.5 w-3.5 shrink-0 items-center justify-center">
                                {isSelected && (
                                  <Check
                                    className="h-3.5 w-3.5 text-sky-400"
                                    aria-hidden="true"
                                  />
                                )}
                              </span>
                              <div className="min-w-0 flex-1">
                                <p className="line-clamp-2 break-words text-xs font-medium leading-snug">
                                  {title}
                                </p>
                                <p className="mt-0.5 font-mono text-[10px] text-slate-400">
                                  {ts}
                                </p>
                              </div>
                            </button>
                          );
                        })
                      )}
                    </div>
                  </div>
                )}
              </>
            );
          })()}
        </div>
        <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] gap-1.5">
          <button
            type="button"
            onClick={() => void handleCreateNewChat()}
            className="w-full min-w-0 overflow-hidden truncate whitespace-nowrap px-2.5 py-1.5 text-xs font-medium rounded-lg bg-slate-900/90 border border-slate-800 text-slate-200 hover:bg-slate-800 hover:border-slate-700 disabled:opacity-50 transition-colors"
            disabled={isCreatingSession}
            title="Создать новый чат"
          >
            {isCreatingSession ? "Создаю…" : "+ Чат"}
          </button>
          <button
            type="button"
            onClick={() => void handleShareCurrentChat()}
            className="w-full min-w-0 overflow-hidden truncate whitespace-nowrap px-2.5 py-1.5 text-xs font-medium rounded-lg bg-slate-900/90 border border-slate-800 text-slate-300 hover:bg-slate-800 hover:border-slate-700 disabled:opacity-50 transition-colors"
            disabled={!currentSessionId || isStreaming}
            title="Поделиться чатом"
          >
            Поделиться
          </button>
          <button
            type="button"
            onClick={() => void handleDeleteCurrentChat()}
            className="px-2.5 py-1.5 text-xs rounded-lg bg-slate-900/90 border border-slate-800 text-slate-300 hover:bg-red-950/60 hover:border-red-700/60 hover:text-red-200 disabled:opacity-50 transition-colors"
            disabled={!currentSessionId || isStreaming}
            title="Удалить текущий чат"
            aria-label="Удалить текущий чат"
          >
            ✕
          </button>
        </div>
      </div>

      {/* Drag overlay */}
      {isDragging && (
        <div className="absolute inset-0 z-10 flex items-center justify-center bg-sky-950/50 border-2 border-dashed border-sky-400 rounded pointer-events-none backdrop-blur-[1px]">
          <div className="font-display text-sky-200 text-sm font-semibold">
            Отпустите файлы для прикрепления
          </div>
        </div>
      )}

      {/* Messages */}
      <div
        key={currentSessionId ?? "no-session"}
        className="shell-scroll flex-1 overflow-y-auto p-3 space-y-2.5"
      >
        {isHistoryLoading && (
          <div className="text-center text-slate-400 text-xs mt-10">
            Загружаю историю чата...
          </div>
        )}
        {!isHistoryLoading && messages.length === 0 && (
          <div className="mx-auto mt-8 max-w-sm rounded-2xl border border-slate-800/90 bg-slate-900/60 p-4 text-center text-xs text-slate-300 space-y-2.5">
            <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-xl bg-gradient-to-br from-sky-500/25 via-blue-500/15 to-indigo-500/25 ring-1 ring-inset ring-sky-400/35 text-sky-300">
              <Sparkles className="h-5 w-5" aria-hidden="true" />
            </div>
            <p className="font-display text-sm font-bold text-white">
              Привет! Я {agentName}.
            </p>
            <p className="text-slate-300 leading-relaxed">
              Спросите меня о счетах, чертежах, техпроцессах, закупках или поручите задачу.
              Можно перетащить файл прямо сюда или нажать скрепку.
            </p>
            <div className="flex flex-wrap items-center justify-center gap-1.5 pt-1 text-[11px] text-slate-300">
              <span className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-slate-900 px-2 py-0.5">
                <kbd className="font-mono text-[10px] text-sky-300">Ctrl+K</kbd>
                <span>поиск</span>
              </span>
              <span className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-slate-900 px-2 py-0.5">
                <kbd className="font-mono text-[10px] text-sky-300">Ctrl+J</kbd>
                <span>панель</span>
              </span>
            </div>
          </div>
        )}

        {groupDisplayMessages(messages).map((entry) => {
          if (entry.kind === "tool_group") {
            const anyCalling = entry.items.some((it) => it.status === "calling");
            const anyError = entry.items.some(
              (it) => it.status !== "calling" && isToolResultError(it.result).isError,
            );
            const dotClass = anyCalling
              ? "bg-amber-400 animate-pulse"
              : anyError
                ? "bg-rose-400"
                : "bg-green-400";
            const summaryText = formatToolBatchSummary(entry.items);
            return (
              <div key={`group-${entry.id}`} className="px-1 min-w-0">
                <details className="min-w-0">
                  <summary className="flex cursor-pointer list-none items-center gap-2">
                    <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${dotClass}`} />
                    <span
                      className="text-[11px] text-slate-300/90 truncate"
                      title={entry.technicalCode}
                    >
                      {summaryText} {anyCalling ? "…" : anyError ? "" : "✓"}
                    </span>
                    <span className="shrink-0 text-[10px] text-slate-400 hover:text-slate-200">
                      список ({entry.items.length}) ▾
                    </span>
                  </summary>
                  <ol className="mt-1 ml-3.5 space-y-0.5 border-l border-slate-700/70 pl-2.5">
                    {entry.items.map((it, idx) => {
                      const errState =
                        it.status === "calling" ? null : isToolResultError(it.result);
                      const suffix =
                        it.status === "calling"
                          ? "…"
                          : errState?.isError
                            ? "✕"
                            : errState?.isWaiting || errState?.isUnknown
                              ? "!"
                              : "✓";
                      return (
                        <li
                          key={it.id}
                          className="text-[10px] text-slate-400 truncate"
                          title={resolveToolAndAction(it.tool, it.args).technicalCode}
                        >
                          {idx + 1}. {formatToolMessageLabel(it.tool, it.args, it.status, it.result)}{" "}
                          {suffix}
                        </li>
                      );
                    })}
                  </ol>
                </details>
              </div>
            );
          }
          const msg = entry.msg;
          if (msg.role === "user") {
            const isTg = msg.source === "telegram";
            return (
              <div key={msg.id} className="flex items-start justify-end gap-2">
                {isLegacyChat && (
                  <input
                    type="checkbox"
                    aria-label={`Выбрать архивное сообщение ${msg.id}`}
                    checked={selectedArchiveMessageIds.has(msg.id)}
                    onChange={() => toggleArchiveMessage(msg.id)}
                    className="mt-2"
                  />
                )}
                <div className="max-w-[85%] space-y-1">
                  {isTg && (
                    <div className="flex items-center justify-end gap-1 mb-0.5">
                      <svg
                        viewBox="0 0 24 24"
                        className="w-3 h-3 text-sky-400 fill-current shrink-0"
                      >
                        <path d="M12 0C5.373 0 0 5.373 0 12s5.373 12 12 12 12-5.373 12-12S18.627 0 12 0zm5.894 8.221-1.97 9.28c-.145.658-.537.818-1.084.508l-3-2.21-1.447 1.394c-.16.16-.295.295-.605.295l.213-3.053 5.56-5.023c.242-.213-.054-.333-.373-.12L7.19 13.65l-2.96-.924c-.643-.204-.657-.643.136-.953l11.57-4.461c.537-.194 1.006.131.958.909z" />
                      </svg>
                      <span className="text-[9px] text-sky-500">Telegram</span>
                    </div>
                  )}
                  {msg.content && (
                    <div
                      className={`px-3 py-2 rounded-lg text-sm text-white ${isTg ? "bg-sky-700" : "bg-blue-600"}`}
                    >
                      {msg.content}
                    </div>
                  )}
                  {msg.attachments && msg.attachments.length > 0 && (
                    <div className="flex flex-wrap gap-1 justify-end">
                      {msg.attachments.map((a) => (
                        <div
                          key={a.docId}
                          className="flex items-center gap-1 px-2 py-1 rounded text-[10px] bg-blue-800/60 text-blue-200 border border-blue-700/50"
                          title={`document_id=${a.docId}`}
                        >
                          <svg
                            className="w-3 h-3 shrink-0"
                            fill="none"
                            stroke="currentColor"
                            viewBox="0 0 24 24"
                          >
                            <path
                              strokeLinecap="round"
                              strokeLinejoin="round"
                              strokeWidth={2}
                              d="M15.172 7l-6.586 6.586a2 2 0 102.828 2.828l6.414-6.586a4 4 0 00-5.656-5.656l-6.415 6.585a6 6 0 108.486 8.486L20.5 13"
                            />
                          </svg>
                          <span className="truncate max-w-[100px]">
                            {a.name}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            );
          }
          if (msg.role === "assistant") {
            const isTg = msg.source === "telegram";
            const existingRating = ratings[msg.id];
            const isLastAssistant =
              !isStreaming &&
              [...messages].reverse().find((m) => m.role === "assistant")
                ?.id === msg.id;
            return (
              <div key={msg.id} className="flex items-start gap-2">
                {isLegacyChat && (
                  <input
                    type="checkbox"
                    aria-label={`Выбрать архивное сообщение ${msg.id}`}
                    checked={selectedArchiveMessageIds.has(msg.id)}
                    onChange={() => toggleArchiveMessage(msg.id)}
                    className="mt-2"
                  />
                )}
                <div className="flex flex-col items-start gap-0.5">
                <div
                  className={`max-w-[90%] rounded-lg text-sm text-slate-100 whitespace-pre-wrap overflow-hidden ${isTg ? "bg-slate-600" : "bg-slate-700"}`}
                >
                  {isTg && (
                    <div className="flex items-center gap-1 px-3 pt-2 pb-1 border-b border-slate-500/40">
                      <svg
                        viewBox="0 0 24 24"
                        className="w-3 h-3 text-sky-400 fill-current shrink-0"
                      >
                        <path d="M12 0C5.373 0 0 5.373 0 12s5.373 12 12 12 12-5.373 12-12S18.627 0 12 0zm5.894 8.221-1.97 9.28c-.145.658-.537.818-1.084.508l-3-2.21-1.447 1.394c-.16.16-.295.295-.605.295l.213-3.053 5.56-5.023c.242-.213-.054-.333-.373-.12L7.19 13.65l-2.96-.924c-.643-.204-.657-.643.136-.953l11.57-4.461c.537-.194 1.006.131.958.909z" />
                      </svg>
                      <span className="text-[9px] text-sky-400">
                        Ответ через Telegram
                      </span>
                    </div>
                  )}
                  <div className="px-3 py-2">
                    <LinkifiedText text={msg.content ?? ""} sources={msg.webSources} />
                  </div>
                </div>
                {msg.generatedFiles && msg.generatedFiles.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 pl-1 pt-1.5">
                    {msg.generatedFiles.map((file, fi) => {
                      const ext = (file.file_name.split(".").pop() || "FILE").toUpperCase().slice(0, 6);
                      const sizeLabel =
                        typeof file.file_size === "number" && file.file_size > 0
                          ? file.file_size >= 1024 * 1024
                            ? `${(file.file_size / (1024 * 1024)).toFixed(1)} МБ`
                            : `${Math.max(1, Math.round(file.file_size / 1024))} КБ`
                          : null;
                      return (
                        <a
                          key={`${file.document_id || fi}-${file.file_name}`}
                          href={file.download_url}
                          download={file.file_name}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex min-w-0 max-w-full items-center gap-2 rounded-lg border border-emerald-700/60 bg-emerald-950/40 px-2.5 py-1.5 text-xs text-emerald-200 hover:bg-emerald-900/50 transition-colors"
                          title={`Скачать ${file.file_name}`}
                        >
                          <span className="shrink-0 rounded bg-emerald-800/80 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-100">
                            {ext}
                          </span>
                          <span className="truncate font-medium">{file.file_name}</span>
                          {sizeLabel && (
                            <span className="shrink-0 text-[10px] text-emerald-300/80">
                              {sizeLabel}
                            </span>
                          )}
                          <span className="shrink-0 text-emerald-300">↓</span>
                        </a>
                      );
                    })}
                  </div>
                )}
                {msg.webSources && msg.webSources.length > 0 && (
                  <WebSourcesFooter sources={msg.webSources} />
                )}
                {msg.clarify && isLastAssistant && messages[messages.length - 1]?.id === msg.id && (
                  <div
                    className="flex flex-wrap gap-1.5 pl-1 pt-1"
                    role="group"
                    aria-label="Варианты ответа"
                  >
                    {msg.clarify.options.map((option, oi) => (
                      <button
                        key={oi}
                        type="button"
                        disabled={isStreaming || isLegacyChat}
                        onClick={() => sendAgentText(option.value)}
                        className={`min-w-0 max-w-full truncate rounded-full border px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-50 ${
                          oi === 0 && msg.clarify?.recommended
                            ? "border-blue-500 bg-blue-600/20 text-blue-200 hover:bg-blue-600/30"
                            : "border-slate-600 bg-slate-700 text-slate-200 hover:border-blue-500 hover:text-blue-300"
                        }`}
                        title={option.label}
                      >
                        {option.label}
                        {oi === 0 && msg.clarify?.recommended ? " · рекомендую" : ""}
                      </button>
                    ))}
                  </div>
                )}
                {msg.actionChips && msg.actionChips.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 pl-1 pt-1">
                    {msg.actionChips.map((chip, ci) => (
                      <button
                        key={ci}
                        onClick={() => {
                          if (chip.action === "navigate" && chip.target) {
                            router.push(chip.target);
                          }
                        }}
                        className="px-2.5 py-1 rounded-full text-[11px] font-medium bg-slate-700 border border-slate-600 text-slate-300 hover:border-blue-500 hover:text-blue-300 transition-colors"
                      >
                        {chip.label}
                      </button>
                    ))}
                  </div>
                )}
                {feedbackFor === msg.id && (
                  <div className="mt-1 flex w-full max-w-[90%] gap-1.5 pl-1">
                    <input
                      autoFocus
                      value={feedbackText}
                      onChange={(e) => setFeedbackText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && feedbackText.trim()) {
                          void rateMessage(msg, -1, feedbackText.trim());
                          setFeedbackFor(null);
                          setFeedbackText("");
                        }
                        if (e.key === "Escape") setFeedbackFor(null);
                      }}
                      placeholder="Как надо было?"
                      className="flex-1 rounded border border-slate-600 bg-slate-800 px-2 py-1 text-xs text-slate-100 placeholder-slate-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
                    />
                    <button
                      onClick={() => {
                        void rateMessage(msg, -1, feedbackText.trim() || undefined);
                        setFeedbackFor(null);
                        setFeedbackText("");
                      }}
                      className="rounded bg-slate-700 px-2 py-1 text-xs text-slate-200 hover:bg-slate-600"
                    >
                      Запомнить
                    </button>
                  </div>
                )}
                {isLastAssistant && (
                  <div className="flex items-center gap-1 pl-1">
                    <button
                      onClick={() => void rateMessage(msg, 1)}
                      disabled={!!existingRating}
                      title="Полезно"
                      className={`text-base leading-none transition-opacity ${existingRating === 1 ? "opacity-100" : existingRating ? "opacity-20 cursor-default" : "opacity-40 hover:opacity-90"}`}
                    >
                      👍
                    </button>
                    <button
                      onClick={() => void rateMessage(msg, -1)}
                      title="Не так — подскажу, как надо"
                      className={`text-base leading-none transition-opacity ${existingRating === -1 ? "opacity-100" : existingRating ? "opacity-20" : "opacity-40 hover:opacity-90"}`}
                    >
                      👎
                    </button>
                    <button
                      onClick={() => void pinMessage(msg)}
                      title="Закрепить в памяти"
                      className="text-base leading-none opacity-30 hover:opacity-90 transition-opacity"
                    >
                      📌
                    </button>
                  </div>
                )}
                </div>
              </div>
            );
          }
          if (msg.role === "tool") {
            const { technicalCode } = resolveToolAndAction(msg.tool, msg.args);
            const resStatus =
              msg.status === "calling" ? null : isToolResultError(msg.result);
            const dotClass =
              msg.status === "calling"
                ? "bg-amber-400 animate-pulse"
                : resStatus?.isError
                  ? "bg-rose-400"
                  : resStatus?.isWaiting || resStatus?.isUnknown
                    ? "bg-amber-400"
                    : "bg-green-400";
            const statusMark =
              msg.status === "calling"
                ? "…"
                : resStatus?.isError
                  ? "✕"
                  : resStatus?.isWaiting || resStatus?.isUnknown
                    ? "!"
                    : "✓";
            const humanLabel = formatToolMessageLabel(
              msg.tool,
              msg.args,
              msg.status,
              msg.result,
            );
            const line = (
              <>
                <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${dotClass}`} />
                <span
                  className="text-[11px] text-slate-300/90 truncate"
                  title={technicalCode}
                >
                  {humanLabel} {statusMark}
                </span>
              </>
            );
            const hasHandoff =
              msg.status !== "calling" && extractHandoffUrl(msg.result) !== null;
            if (msg.status !== "calling" && hasWebDetails(msg.tool, msg.result)) {
              // W6/W12: what was searched and read, one click away (+ handoff CTA).
              return (
                <div key={msg.id} className="px-1 min-w-0">
                  <details className="min-w-0">
                    <summary className="flex cursor-pointer list-none items-center gap-2">
                      {line}
                      <span className="text-[10px] text-sky-400">источники ▾</span>
                    </summary>
                    <WebToolDetails result={msg.result} />
                  </details>
                  {hasHandoff && <BrowserHandoffCard result={msg.result} />}
                </div>
              );
            }
            return (
              <div key={msg.id} className="px-1 min-w-0">
                <div className="flex items-center gap-2">{line}</div>
                {hasHandoff && <BrowserHandoffCard result={msg.result} />}
              </div>
            );
          }
          if (msg.role === "plan") {
            return (
              <div
                key={msg.id}
                className="rounded-lg border border-slate-700 bg-slate-800/60 px-3 py-2"
              >
                <p className="mb-1 text-[10px] uppercase tracking-wide text-slate-400">
                  Собираюсь сделать
                </p>
                <ol className="space-y-0.5">
                  {msg.planSteps?.map((st, i) => (
                    <li key={i} className="text-[11px] text-slate-300">
                      {i + 1}. {st.text}
                      {st.irreversible && (
                        <span className="ml-1 text-amber-400">· спрошу разрешение</span>
                      )}
                    </li>
                  ))}
                </ol>
                <p className="mt-1 text-[10px] text-slate-400">
                  Не то? Нажмите «Стоп» и уточните задачу.
                </p>
              </div>
            );
          }
          if (msg.role === "status") {
            if (msg.content === "published_to_workspace") {
              return (
                <div
                  key={msg.id}
                  className="flex items-center gap-2 rounded border border-emerald-800/60 bg-emerald-950/25 px-3 py-1.5"
                >
                  <span className="text-[11px] text-emerald-300">
                    Опубликовано на рабочем столе
                  </span>
                  <button
                    onClick={() => router.push("/")}
                    className="ml-auto rounded border border-emerald-700 px-2 py-0.5 text-[11px] text-emerald-200 hover:bg-emerald-900/40"
                  >
                    Открыть
                  </button>
                </div>
              );
            }
            return (
              <div key={msg.id} className="flex items-center gap-2 px-1">
                <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-blue-400" />
                <span className="truncate text-[10px] text-slate-400">
                  {msg.content}
                </span>
              </div>
            );
          }
          if (msg.role === "approval") {
            const isPending = msg.status === "pending";
            const isCapability = msg.tool === "capability.proposal";
            const args = (msg.args ?? {}) as Record<string, string>;
            return (
              <div
                key={msg.id}
                className={`border rounded-lg p-3 text-sm ${isCapability ? "border-violet-700/50 bg-violet-950/40" : "border-amber-600/50 bg-amber-950/40"}`}
              >
                <p
                  className={`font-medium mb-1 text-xs ${isCapability ? "text-violet-300" : "text-amber-300"}`}
                >
                  {isCapability ? "🧩 Новая capability" : "⚡ Нужно разрешение"}
                  {!isCapability && (
                    <>
                      {": "}
                      <code className="font-mono">{msg.tool}</code>
                    </>
                  )}
                </p>
                {isCapability && args.title && (
                  <p className="font-medium text-slate-200 text-xs mb-0.5">
                    {args.title}
                  </p>
                )}
                {isCapability && args.risk_level && (
                  <p className="text-[10px] text-slate-400 mb-1">
                    Риск:{" "}
                    <span
                      className={
                        args.risk_level === "critical"
                          ? "text-red-400"
                          : args.risk_level === "high"
                            ? "text-orange-400"
                            : args.risk_level === "medium"
                              ? "text-amber-400"
                              : "text-green-400"
                      }
                    >
                      {args.risk_level}
                    </span>
                  </p>
                )}
                {!isCapability && msg.card && (
                  <ApprovalCardView card={msg.card} />
                )}
                {!isCapability && !msg.card && (
                  <pre className="mb-2 max-h-40 overflow-auto rounded bg-slate-900/50 p-2 text-[10px] text-slate-400">
                    {msg.preview}
                  </pre>
                )}
                {isCapability && args.reason && (
                  <p className="text-[10px] text-slate-400 mb-2 line-clamp-2">
                    {args.reason}
                  </p>
                )}
                {isPending ? (
                  <div className="flex gap-2">
                    <button
                      onClick={() => handleApproval(msg.id)}
                      className={`flex-1 py-1.5 rounded text-xs font-medium transition-colors text-white ${isCapability ? "bg-violet-700 hover:bg-violet-600" : "bg-green-700 hover:bg-green-600"}`}
                    >
                      Добавить
                    </button>
                    <button
                      onClick={() => handleApproval(msg.id)}
                      className="flex-1 py-1.5 bg-slate-700 hover:bg-slate-600 text-slate-300 rounded text-xs font-medium transition-colors"
                    >
                      Отклонить
                    </button>
                  </div>
                ) : (
                  <span
                    className={`text-xs px-2 py-0.5 rounded-full ${msg.status === "approved" ? "bg-green-900/50 text-green-400" : "bg-red-900/50 text-red-400"}`}
                  >
                    {msg.status === "approved"
                      ? "Утверждено"
                      : msg.status === "unsupported"
                        ? "Устаревший запрос: решение не отправлено. Используйте сохранённую карточку подтверждения задачи."
                        : "Отклонено"}
                  </span>
                )}
              </div>
            );
          }
          if (msg.role === "error") {
            return (
              <div
                key={msg.id}
                className="px-3 py-2 rounded-lg text-xs bg-red-950/40 text-red-400 border border-red-800/50"
              >
                {msg.content}
              </div>
            );
          }
          return null;
        })}
        <div ref={messagesEndRef} />
      </div>

      {/* Live multi-step engineering plan progress */}
      {activeTodo.length > 0 && (
        <div className="px-3 pt-2 border-t border-slate-700/70 bg-slate-800/60">
          <div className="flex items-center justify-between text-[11px] text-slate-400 mb-1">
            <span className="font-medium text-slate-300">
              План выполнения ({activeTodo.filter((t) => t.status === "done").length}/{activeTodo.length})
            </span>
            {!isStreaming && (
              <button
                type="button"
                onClick={() => setActiveTodo([])}
                className="text-[10px] text-slate-400 hover:text-slate-200"
              >
                Скрыть
              </button>
            )}
          </div>
          <ul className="space-y-0.5 max-h-28 overflow-y-auto pb-2 text-xs">
            {activeTodo.map((item) => (
              <li key={item.id} className="flex items-start gap-1.5 min-w-0">
                <span className="shrink-0 mt-0.5 text-[11px]">
                  {item.status === "done"
                    ? "✓"
                    : item.status === "in_progress"
                      ? "⟳"
                      : item.status === "skipped"
                        ? "—"
                        : "○"}
                </span>
                <span
                  className={`min-w-0 break-words ${
                    item.status === "done"
                      ? "text-emerald-300/80 line-through"
                      : item.status === "in_progress"
                        ? "text-sky-300 font-medium"
                        : "text-slate-300"
                  }`}
                >
                  {item.title}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Input area */}
      <div className="p-3 border-t border-slate-700 space-y-2">
        {/* File chips */}
        {attachedFiles.length > 0 && (
          <div className="flex flex-wrap gap-1.5 max-h-24 overflow-y-auto">
            {attachedFiles.map((af) => (
              <FileChip
                key={af.id}
                af={af}
                onRemove={() => removeAttachment(af.id)}
              />
            ))}
          </div>
        )}

        <div className="flex flex-col gap-2">
          {/* Hidden file input */}
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => {
              if (e.target.files && e.target.files.length > 0) {
                handleFiles(e.target.files);
                e.target.value = "";
              }
            }}
          />

          {/* Top floor: full-width auto-growing message textarea */}
          <div className="relative flex min-w-0 w-full">
            {mentions.popup}
            <textarea
              ref={inputRef}
              rows={1}
              value={input}
              onChange={(e) =>
                mentions.onInputChange(e.target.value, e.target.selectionStart)
              }
              onKeyDown={(e) => {
                if (mentions.onKeyDown(e)) return;
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  sendMessage();
                }
              }}
              placeholder={
                effectivelyOffline
                  ? `${agentName} офлайн`
                  : isUploading
                    ? "Загружаю файлы…"
                    : reasoningMode === "strict"
                      ? `Задайте вопрос (${agentName}, строгий режим)…`
                      : `Задайте вопрос (${agentName})…`
              }
              aria-label={`Сообщение (${agentName})`}
              disabled={effectivelyOffline || isStreaming}
              className="w-full resize-none min-h-[40px] max-h-40 overflow-y-auto px-3 py-2 text-base md:text-sm bg-slate-700 border border-slate-600 rounded-lg text-slate-100 placeholder-slate-400 focus:outline-none focus:border-blue-500 disabled:opacity-50"
            />
          </div>

          {/* Bottom floor: action toolbar + stop/send */}
          <div className="flex items-center justify-between gap-1.5">
            <div className="flex items-center gap-1">
              {/* Paperclip button */}
              <button
                onClick={() => fileInputRef.current?.click()}
                disabled={effectivelyOffline || isStreaming}
                aria-label="Прикрепить файл"
                title="Прикрепить файл"
                className="px-2 py-2 text-slate-400 hover:text-slate-200 hover:bg-slate-700 rounded-lg transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              >
                <svg
                  className="w-4 h-4"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M15.172 7l-6.586 6.586a2 2 0 102.828 2.828l6.414-6.586a4 4 0 00-5.656-5.656l-6.415 6.585a6 6 0 108.486 8.486L20.5 13"
                  />
                </svg>
              </button>

              {/* Camera / scan (native shell only) */}
              {native && (
                <button
                  type="button"
                  onClick={captureToChat}
                  disabled={effectivelyOffline || isStreaming}
                  aria-label="Снять документ"
                  title="Снять документ"
                  className="px-2 py-2 text-slate-400 hover:text-slate-200 hover:bg-slate-700 rounded-lg transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
                >
                  <svg
                    className="w-4 h-4"
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M4 7h3l2-2h6l2 2h3v12H4z"
                    />
                    <circle cx="12" cy="13" r="3" strokeWidth={2} />
                  </svg>
                </button>
              )}

              {/* Voice input (speech-to-text) */}
              {voiceOk && (
                <button
                  type="button"
                  onClick={startDictation}
                  disabled={effectivelyOffline || isStreaming}
                  aria-label="Голосовой ввод"
                  title="Голосовой ввод"
                  className={`px-2 py-2 rounded-lg transition-colors disabled:opacity-30 disabled:cursor-not-allowed ${
                    listening
                      ? "text-red-400 bg-slate-700 animate-pulse"
                      : "text-slate-400 hover:text-slate-200 hover:bg-slate-700"
                  }`}
                >
                  <svg
                    className="w-4 h-4"
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M12 3a3 3 0 00-3 3v6a3 3 0 006 0V6a3 3 0 00-3-3z"
                    />
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M5 11a7 7 0 0014 0M12 18v3"
                    />
                  </svg>
                </button>
              )}

              <button
                type="button"
                onClick={() =>
                  setWebSearchMode((m) => (m === "auto" ? "deep" : "auto"))
                }
                aria-label={
                  webSearchMode === "deep"
                    ? "Веб-поиск: глубокое исследование"
                    : "Веб-поиск: авто"
                }
                title={
                  webSearchMode === "deep"
                    ? "Веб-поиск: принудительно глубокое исследование в интернете"
                    : "Веб-поиск: авто (Света решает сама)"
                }
                className={`shrink-0 px-2 py-2 rounded-lg border text-xs font-medium transition-colors ${
                  webSearchMode === "deep"
                    ? "bg-sky-700 border-sky-500 text-sky-100 hover:bg-sky-600"
                    : "bg-slate-700 border-slate-600 text-slate-400 hover:text-slate-200 hover:border-slate-500"
                }`}
              >
                🌐
              </button>

              <button
                type="button"
                onClick={() =>
                  setReasoningMode((m) => (m === "normal" ? "strict" : "normal"))
                }
                aria-label={
                  reasoningMode === "strict"
                    ? "Режим: строгий (развёрнутые рассуждения)"
                    : "Режим: обычный"
                }
                title={
                  reasoningMode === "strict"
                    ? "Режим: строгий (развёрнутые рассуждения)"
                    : "Режим: обычный"
                }
                className={`shrink-0 px-2 py-2 rounded-lg border text-xs font-medium transition-colors ${
                  reasoningMode === "strict"
                    ? "bg-violet-700 border-violet-500 text-violet-100 hover:bg-violet-600"
                    : "bg-slate-700 border-slate-600 text-slate-400 hover:text-slate-200 hover:border-slate-500"
                }`}
              >
                {reasoningMode === "strict" ? "🧠" : "💬"}
              </button>
            </div>

            <div className="flex items-center gap-1.5">
              {isStreaming && (
                <button
                  type="button"
                  onClick={stopGeneration}
                  aria-label="Остановить генерацию"
                  title="Остановить генерацию"
                  className="px-3 py-2 bg-slate-600 text-white rounded-lg hover:bg-slate-500 border border-slate-500 transition-colors shrink-0"
                >
                  <svg
                    className="w-4 h-4"
                    fill="currentColor"
                    viewBox="0 0 24 24"
                    aria-hidden
                  >
                    <rect x="6" y="6" width="12" height="12" rx="1" />
                  </svg>
                </button>
              )}
              <button
                onClick={sendMessage}
                disabled={!canSend}
                aria-label="Отправить"
                className="px-3 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-500 disabled:opacity-30 disabled:cursor-not-allowed transition-colors shrink-0"
              >
                <svg
                  className="w-4 h-4"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                  aria-hidden="true"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d="M12 19l9 2-9-18-9 18 9-2zm0 0v-8"
                  />
                </svg>
              </button>
            </div>
          </div>
        </div>
      </div>
    </aside>
  );
}
