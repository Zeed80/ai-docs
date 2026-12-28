"use client";

import Link from "next/link";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { enqueueUpload } from "@/lib/offline-queue";
import { useHasRole } from "@/lib/rbac";
import { useVisibleInterval } from "@/lib/use-visible-interval";
import {
  PipelineProgressCard,
  PipelineSteps,
  ProgressBar,
  pipelineProgress,
  pipelineSteps,
  type PipelineStep,
} from "@/components/pipeline";
import { tz } from "@/lib/user-time";
import {
  ACCEPT_ALL_DOCUMENTS,
  computeFileSha256Hex,
  extractDroppedFilesFromDataTransfer,
  isRasterImageExt,
  isVectorizableDrawingExt,
  rotateImageFile90,
  smartGuessDocType,
} from "@/lib/upload-formats";

const API = getApiBaseUrl();
const MAX_UPLOAD_MB = 2048;
const MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024;

type WorkspaceTab = "upload" | "registry" | "queue" | "graph" | "ntd";

interface DocumentItem {
  id: string;
  file_name: string;
  file_hash: string;
  file_size: number;
  mime_type: string;
  storage_path?: string;
  page_count?: number | null;
  doc_type: string | null;
  doc_type_confidence: number | null;
  status: string;
  source_channel: string | null;
  created_at: string;
  updated_at: string;
}

interface PipelineStatus {
  processing_status: string | null;
  current_step: string | null;
  processing_error: string | null;
  pipeline_steps: PipelineStep[];
  extraction_count: number;
  artifact_count: number;
  graph_status: string | null;
  graph_scope: string | null;
  graph_error: string | null;
  memory_chunks: number;
  evidence_spans: number;
  graph_nodes: number;
  graph_edges: number;
  graph_review_pending: number;
  embedding_records: number;
  ntd_checks: number;
  ntd_open_findings: number;
}

interface WorkspaceItem {
  document: DocumentItem;
  pipeline: PipelineStatus;
}

interface WorkspaceResponse {
  items: WorkspaceItem[];
  total: number;
  offset: number;
  limit: number;
  status_counts: Record<string, number>;
  doc_type_counts: Record<string, number>;
}

interface ManagementSummary {
  document: DocumentItem;
  pipeline: PipelineStatus;
  links: DocumentLink[];
}

interface DocumentLink {
  id: string;
  linked_entity_type: string;
  linked_entity_id: string;
  link_type: string;
}

interface DependenciesSummary {
  nodes: Array<{
    id: string;
    node_type: string;
    title: string;
    summary: string | null;
    confidence: number;
  }>;
  edges: Array<{
    id: string;
    source_node_id: string;
    target_node_id: string;
    edge_type: string;
    confidence: number;
    reason: string | null;
  }>;
  total_nodes: number;
  total_edges: number;
}

interface UploadResult {
  fileName: string;
  status: "uploaded" | "duplicate" | "quarantined" | "failed";
  detail: string;
}

type PendingFileStatus =
  | "pending"
  | "uploading"
  | "done"
  | "duplicate"
  | "quarantined"
  | "error";

interface PendingFile {
  id: string;
  file: File;
  /** Type guessed from file extension or filename — shown immediately */
  guessedType: string;
  guessSource?: "extension" | "filename" | null;
  /** Type the user confirmed (starts as guessedType, editable) */
  confirmedType: string;
  /** True when user explicitly picked a type for this specific file */
  userOverrodeType?: boolean;
  /** Per-file override for raster/PDF drawing vectorization */
  vectorize?: boolean;
  /** Optional 1-based PDF page spec (e.g. '1', '1-3', 'all') */
  pdfPages?: string;
  /** Local SHA-256 hex digest for instant in-batch duplicate detection */
  sha256?: string;
  /** Object URL thumbnail for raster images */
  previewUrl?: string;
  status: PendingFileStatus;
  /** Upload progress 0–100 (only during "uploading") */
  progress?: number;
  /** Actual type returned by backend after upload */
  detectedType?: string;
  detectedTypeSource?: string;
  detail?: string;
  documentId?: string;
  cadGenerationId?: string;
  drawingId?: string;
  childCount?: number;
  /** ID of the original document if this is a duplicate */
  duplicateOf?: string;
}

interface SearchDocument {
  id: string;
  file_name: string;
  doc_type: string | null;
  status: string;
}

const TABS: Array<{ key: WorkspaceTab; label: string }> = [
  { key: "upload", label: "Загрузка" },
  { key: "registry", label: "Реестр" },
  { key: "queue", label: "Обработка" },
  { key: "graph", label: "Связи документа" },
  { key: "ntd", label: "НТД" },
];

const STATUS_FILTERS = [
  { value: "", label: "Все статусы" },
  { value: "ingested", label: "Загружены" },
  { value: "classifying", label: "Классификация" },
  { value: "extracting", label: "Распознавание" },
  { value: "needs_review", label: "На проверку" },
  { value: "approved", label: "Утверждены" },
  { value: "rejected", label: "Отклонены" },
  { value: "suspicious", label: "Карантин" },
  { value: "archived", label: "Архив" },
  { value: "analyzed", label: "Проанализирован" },
];

const DOC_TYPES = [
  { value: "", label: "Автоопределение" },
  { value: "invoice", label: "Счет" },
  { value: "letter", label: "Письмо" },
  { value: "contract", label: "Договор" },
  { value: "drawing", label: "Чертеж" },
  { value: "commercial_offer", label: "КП" },
  { value: "act", label: "Акт" },
  { value: "waybill", label: "Накладная" },
  { value: "supplier_catalog", label: "Каталог поставщика" },
  { value: "other", label: "Другое" },
];

const DOC_TYPE_LABELS: Record<string, string> = Object.fromEntries(
  DOC_TYPES.filter((t) => t.value).map((t) => [t.value, t.label]),
);

const LINK_TYPE_PRESETS = [
  { value: "related", label: "Связанный документ" },
  { value: "attachment", label: "Вложение / приложение" },
  { value: "contract_for", label: "Договор к этому документу" },
  { value: "drawing_for", label: "Чертёж к этому документу" },
  { value: "response_to", label: "Ответ на письмо/КП" },
  { value: "duplicate_of", label: "Дубликат" },
  { value: "custom", label: "Другое (свой тип)…" },
];

/** Extension → doc_type mapping (client-side, no AI) */
const EXT_TYPE_MAP: Record<string, string> = {
  dwg: "drawing",
  dxf: "drawing",
  svg: "drawing",
  step: "drawing",
  stp: "drawing",
  iges: "drawing",
  igs: "drawing",
  xlsx: "invoice",
  xls: "invoice",
  xlsm: "invoice",
  docx: "letter",
  doc: "letter",
  odt: "letter",
  eml: "letter",
  msg: "letter",
};

function guessDocType(filename: string): string {
  const ext = filename.split(".").pop()?.toLowerCase() ?? "";
  return EXT_TYPE_MAP[ext] ?? "";
}

const TYPE_SOURCE_LABEL: Record<string, string> = {
  extension: "расширение",
  mime: "MIME",
  suggested: "подсказка",
  manual: "вручную",
  ai: "ИИ",
};

function fmtBytes(value: number) {
  if (value > 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  if (value > 1024) return `${Math.round(value / 1024)} KB`;
  return `${value} B`;
}

function docTypeLabel(value: string | null | undefined) {
  return (
    DOC_TYPES.find((item) => item.value === value)?.label ?? value ?? "Не задан"
  );
}

function statusLabel(value: string | null | undefined) {
  return (
    STATUS_FILTERS.find((item) => item.value === value)?.label ??
    value ??
    "Не задан"
  );
}

function isPipelineActive(item: WorkspaceItem) {
  return (
    ["queued", "running"].includes(item.pipeline?.processing_status ?? "") ||
    // Keep polling after watchdog reset — the Celery task may still complete
    item.pipeline?.current_step === "watchdog_reset"
  );
}

function useLocalStorage<T>(key: string, initial: T): [T, (v: T) => void] {
  const [value, setValue] = useState<T>(initial);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(key);
      if (stored !== null) setValue(JSON.parse(stored) as T);
    } catch {
      // Молчим намеренно: приватное окно и настройки браузера могут
      // запрещать хранилище, а испорченное значение — не повод ломать
      // страницу. Останется значение по умолчанию.
    }
  }, [key]);

  const set = useCallback(
    (v: T) => {
      setValue(v);
      try {
        localStorage.setItem(key, JSON.stringify(v));
      } catch {
        // То же самое: не сохранилась настройка вида — не беда.
      }
    },
    [key],
  );
  return [value, set];
}

// Guard: redirect to login only once per page load (prevents redirect storm
// when multiple parallel requests all get 401 simultaneously).
let _redirectingToLogin = false;

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await mutFetch(`${API}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...init?.headers,
    },
  });
  if (response.status === 401 && typeof window !== "undefined") {
    if (!_redirectingToLogin) {
      _redirectingToLogin = true;
      // Session expired — redirect to login page once, then come back
      window.location.href = `/auth/login?next=${encodeURIComponent(window.location.pathname)}`;
    }
    throw new Error(
      "Сессия истекла. Выполняется перенаправление на страницу входа…",
    );
  }
  if (!response.ok) {
    let detail = "";
    try {
      const body = await response.json();
      detail =
        typeof body?.detail === "string" ? body.detail : JSON.stringify(body);
    } catch {
      detail = await response.text().catch(() => "");
    }
    throw new Error(detail || `HTTP ${response.status}`);
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}

export default function DocumentsPage() {
  const [tab, setTab] = useState<WorkspaceTab>("upload");
  const [workspace, setWorkspace] = useState<WorkspaceResponse | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [summary, setSummary] = useState<ManagementSummary | null>(null);
  const [dependencies, setDependencies] = useState<DependenciesSummary | null>(
    null,
  );
  const [status, setStatus] = useState("");
  const [docType, setDocType] = useState("");
  const [search, setSearch] = useState("");
  const [sourceChannel, setSourceChannel] = useState("");
  const [uploadSourceChannel, setUploadSourceChannel] = useLocalStorage(
    "upload.sourceChannel",
    "upload",
  );
  const [uploadDocType, setUploadDocType] = useLocalStorage(
    "upload.docType",
    "",
  );
  const [autoProcess, setAutoProcess] = useLocalStorage(
    "upload.autoProcess",
    true,
  );
  const [autoVerify, setAutoVerify] = useLocalStorage(
    "upload.autoVerify",
    false,
  );
  const [manualUploadType, setManualUploadType] = useLocalStorage(
    "upload.manualType",
    false,
  );
  const [uploadProject, setUploadProject] = useLocalStorage(
    "upload.project",
    "",
  );
  const [uploadSiteObject, setUploadSiteObject] = useLocalStorage(
    "upload.siteObject",
    "",
  );
  const [vectorizeDrawings, setVectorizeDrawings] = useLocalStorage(
    "upload.vectorizeDrawings",
    false,
  );
  const [vectorizeMethod, setVectorizeMethod] = useLocalStorage(
    "upload.vectorizeMethod",
    "auto",
  );
  const [sheetFormat, setSheetFormat] = useLocalStorage(
    "upload.sheetFormat",
    "",
  );
  const [pdfDpi, setPdfDpi] = useLocalStorage("upload.pdfDpi", 300);
  const [autoUpscale, setAutoUpscale] = useLocalStorage(
    "upload.autoUpscale",
    false,
  );
  const [unpackArchives, setUnpackArchives] = useLocalStorage(
    "upload.unpackArchives",
    true,
  );
  const [runNtdCheck, setRunNtdCheck] = useLocalStorage(
    "upload.runNtdCheck",
    false,
  );
  const [checkPrices, setCheckPrices] = useLocalStorage(
    "upload.checkPrices",
    false,
  );
  const [createSpecTable, setCreateSpecTable] = useLocalStorage(
    "upload.createSpecTable",
    false,
  );
  const [autoStartUpload, setAutoStartUpload] = useLocalStorage(
    "upload.autoStartUpload",
    false,
  );
  const [importUrlValue, setImportUrlValue] = useState("");
  const [importingUrl, setImportingUrl] = useState(false);
  const dragCounterRef = useRef(0);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [messageType, setMessageType] = useState<"success" | "error">(
    "success",
  );
  const [pendingFiles, setPendingFiles] = useState<PendingFile[]>([]);
  const [dependencyQuery, setDependencyQuery] = useState("");
  const [linkType, setLinkType] = useState("related");
  const [customLinkType, setCustomLinkType] = useState("");
  const [targetQuery, setTargetQuery] = useState("");
  const [targetDocumentId, setTargetDocumentId] = useState("");
  const [selectedTargetDoc, setSelectedTargetDoc] =
    useState<SearchDocument | null>(null);
  const [targetSearchResults, setTargetSearchResults] = useState<
    SearchDocument[]
  >([]);
  const [linkedDocNames, setLinkedDocNames] = useState<
    Record<string, { file_name: string; doc_type: string | null }>
  >({});
  const [showGraphDebug, setShowGraphDebug] = useState(false);
  /** true = user clicked "select all N" across all pages */
  const [selectAllMatching, setSelectAllMatching] = useState(false);
  const [lastRefreshedAt, setLastRefreshedAt] = useState<Date | null>(null);
  /** The document currently being processed on the GPU */
  const [pipelineCurrent, setPipelineCurrent] = useState<{
    document: {
      id: string;
      file_name: string;
      status: string;
      doc_type: string | null;
    } | null;
    pipeline: PipelineStatus | null;
  } | null>(null);
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [debouncedSourceChannel, setDebouncedSourceChannel] = useState("");
  const loadedCountRef = useRef(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const REGISTRY_PAGE_SIZE = 500;
  const MAX_REFRESH_LIMIT = 2000;
  const isAdmin = useHasRole("admin");
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Debounce text filters so typing does not fire a request per keystroke
  useEffect(() => {
    const t = window.setTimeout(() => setDebouncedSearch(search), 250);
    return () => window.clearTimeout(t);
  }, [search]);

  useEffect(() => {
    const t = window.setTimeout(
      () => setDebouncedSourceChannel(sourceChannel),
      250,
    );
    return () => window.clearTimeout(t);
  }, [sourceChannel]);

  // Honor ?id=<uuid> deep link (e.g. from duplicate badge)
  useEffect(() => {
    if (typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search);
    const idParam = params.get("id");
    if (idParam) {
      setSelectedId(idParam);
      setTab("registry");
    }
  }, []);

  const selectedItem = useMemo(
    () =>
      workspace?.items.find((item) => item.document.id === selectedId) ?? null,
    [selectedId, workspace],
  );
  const selected = summary?.document ?? selectedItem?.document ?? null;
  const pipeline = summary?.pipeline ?? selectedItem?.pipeline ?? null;
  const selectedIdsArray = useMemo(
    () => Array.from(selectedIds),
    [selectedIds],
  );

  const loadWorkspace = useCallback(
    async (append = false) => {
      if (append) setLoadingMore(true);
      try {
        const offset = append ? loadedCountRef.current : 0;
        const limit = append
          ? REGISTRY_PAGE_SIZE
          : Math.min(
              Math.max(REGISTRY_PAGE_SIZE, loadedCountRef.current),
              MAX_REFRESH_LIMIT,
            );
        const params = new URLSearchParams({
          limit: String(limit),
          offset: String(offset),
        });
        if (status) params.set("status", status);
        if (docType) params.set("doc_type", docType);
        if (debouncedSourceChannel.trim())
          params.set("source_channel", debouncedSourceChannel.trim());
        if (debouncedSearch.trim())
          params.set("search", debouncedSearch.trim());
        const data = await requestJson<WorkspaceResponse>(
          `/api/documents/workspace?${params}`,
        ).catch(() => null);
        if (!data) {
          if (!append) {
            setWorkspace(null);
            loadedCountRef.current = 0;
          }
          return;
        }
        if (append) {
          setWorkspace((prev) => {
            if (!prev) {
              loadedCountRef.current = data.items.length;
              return data;
            }
            const seen = new Set(prev.items.map((i) => i.document.id));
            const uniqueNew = data.items.filter(
              (i) => !seen.has(i.document.id),
            );
            const merged = [...prev.items, ...uniqueNew];
            loadedCountRef.current = merged.length;
            return { ...data, items: merged };
          });
        } else {
          loadedCountRef.current = data.items.length;
          setWorkspace(data);
        }
        setLastRefreshedAt(new Date());
        setSelectedId((current) => current ?? data.items[0]?.document.id ?? null);
      } finally {
        if (append) setLoadingMore(false);
      }
    },
    [docType, debouncedSearch, debouncedSourceChannel, status],
  );

  // Reset pagination & selection when filters change
  useEffect(() => {
    loadedCountRef.current = 0;
    setSelectAllMatching(false);
    setSelectedIds(new Set());
  }, [docType, debouncedSearch, debouncedSourceChannel, status]);

  const loadSummary = useCallback(async (id: string | null) => {
    if (!id) {
      setSummary(null);
      return;
    }
    const data = await requestJson<ManagementSummary>(
      `/api/documents/${id}/management`,
    ).catch(() => null);
    setSummary(data);
  }, []);

  const loadDependencies = useCallback(
    async (id: string | null) => {
      if (!id) {
        setDependencies(null);
        return;
      }
      const params = new URLSearchParams({ depth: "2", limit: "150" });
      if (dependencyQuery.trim()) params.set("query", dependencyQuery.trim());
      const data = await requestJson<DependenciesSummary>(
        `/api/documents/${id}/dependencies?${params}`,
      ).catch(() => null);
      setDependencies(data);
    },
    [dependencyQuery],
  );

  const loadPipelineCurrent = useCallback(async () => {
    const data = await requestJson<{
      document: {
        id: string;
        file_name: string;
        status: string;
        doc_type: string | null;
      } | null;
      pipeline: PipelineStatus | null;
    }>(`/api/documents/pipeline-current`).catch(() => null);
    setPipelineCurrent(data);
  }, []);

  useEffect(() => {
    loadWorkspace();
    loadPipelineCurrent();
  }, [loadWorkspace, loadPipelineCurrent]);

  const hasActivePipeline = Boolean(workspace?.items.some(isPipelineActive));
  // Fast poll (2.5s) while extraction is running; slow poll (30s) always.
  const pollInterval = hasActivePipeline || uploading ? 2500 : 30_000;
  useVisibleInterval(
    () => {
      loadWorkspace();
      loadPipelineCurrent();
      if (hasActivePipeline || uploading) loadSummary(selectedId);
    },
    pollInterval,
    { immediate: false },
  );

  useEffect(() => {
    loadSummary(selectedId);
    loadDependencies(selectedId);
  }, [loadDependencies, loadSummary, selectedId]);

  useEffect(() => {
    const missing = (summary?.links ?? [])
      .filter((l) => l.linked_entity_type === "document")
      .map((l) => l.linked_entity_id)
      .filter((id) => !linkedDocNames[id]);
    if (missing.length === 0) return;
    let cancelled = false;
    (async () => {
      const entries = await Promise.all(
        missing.map(async (id) => {
          const doc = await requestJson<DocumentItem>(
            `/api/documents/${id}`,
          ).catch(() => null);
          return [id, doc] as const;
        }),
      );
      if (cancelled) return;
      setLinkedDocNames((prev) => {
        const next = { ...prev };
        for (const [id, doc] of entries) {
          if (doc)
            next[id] = { file_name: doc.file_name, doc_type: doc.doc_type };
        }
        return next;
      });
    })();
    return () => {
      cancelled = true;
    };
  }, [summary, linkedDocNames]);

  useEffect(() => {
    if (!targetQuery.trim()) {
      setTargetSearchResults([]);
      return;
    }
    const timer = window.setTimeout(async () => {
      const params = new URLSearchParams({
        limit: "10",
        search: targetQuery.trim(),
      });
      const data = await requestJson<{ items: SearchDocument[] }>(
        `/api/documents?${params}`,
      ).catch(() => null);
      setTargetSearchResults(data?.items ?? []);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [targetQuery]);

  // Warn before page unload while upload is in progress
  useEffect(() => {
    if (!uploading) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue =
        "Идёт загрузка файлов. Вы уверены, что хотите покинуть страницу?";
    };
    window.addEventListener("beforeunload", handler);
    return () => window.removeEventListener("beforeunload", handler);
  }, [uploading]);

  // Global drag-and-drop: dropping files anywhere on the page adds them to queue
  useEffect(() => {
    const onDragEnter = (e: DragEvent) => {
      if (!e.dataTransfer?.types.includes("Files")) return;
      dragCounterRef.current++;
      if (dragCounterRef.current === 1) {
        setTab("upload");
        setDragging(true);
      }
    };
    const onDragLeave = () => {
      dragCounterRef.current = Math.max(dragCounterRef.current - 1, 0);
      if (dragCounterRef.current === 0) setDragging(false);
    };
    const onDragOver = (e: DragEvent) => {
      if (e.dataTransfer?.types.includes("Files")) e.preventDefault();
    };
    const onDrop = (e: DragEvent) => {
      e.preventDefault();
      dragCounterRef.current = 0;
      setDragging(false);
      // Skip if the drop landed inside the local upload dropzone — that
      // component's own onDrop already calls addFilesToQueue, and we must
      // not call it a second time (native events bubble past React's root).
      const uploadZone = document.querySelector('[data-upload-zone="true"]');
      if (uploadZone && uploadZone.contains(e.target as Node)) return;
      if (e.dataTransfer?.files?.length) addFilesToQueue(e.dataTransfer.files);
    };
    const onPaste = (e: ClipboardEvent) => {
      const files = e.clipboardData?.files;
      if (files && files.length > 0) {
        setTab("upload");
        addFilesToQueue(files);
      }
    };
    document.addEventListener("dragenter", onDragEnter);
    document.addEventListener("dragleave", onDragLeave);
    document.addEventListener("dragover", onDragOver);
    document.addEventListener("drop", onDrop);
    document.addEventListener("paste", onPaste);
    return () => {
      document.removeEventListener("dragenter", onDragEnter);
      document.removeEventListener("dragleave", onDragLeave);
      document.removeEventListener("dragover", onDragOver);
      document.removeEventListener("drop", onDrop);
      document.removeEventListener("paste", onPaste);
    };
    // addFilesToQueue and setDragging are stable — defined in render scope
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function refreshSelected() {
    await loadWorkspace();
    await loadSummary(selectedId);
    await loadDependencies(selectedId);
  }

  /** Add files to the upload queue with extension/filename pre-detection & SHA-256 dedup. */
  async function addFilesToQueue(
    files: FileList | File[] | null,
    suggestedProject?: string | null,
  ) {
    if (!files?.length) return;
    if (suggestedProject && !uploadProject.trim()) {
      setUploadProject(suggestedProject);
    }
    if (typeof navigator !== "undefined" && !navigator.onLine) {
      for (const file of Array.from(files)) {
        await enqueueUpload(file);
      }
      setMessage(
        `Нет сети. ${Array.from(files).length} файл(а) сохранены — загрузятся при восстановлении соединения.`,
      );
      setMessageType("success");
      return;
    }
    const entries: PendingFile[] = Array.from(files).map((file) => {
      const { docType: guessed, source: guessSource } = smartGuessDocType(
        file.name,
      );
      // If batch type is manually locked, use it; otherwise use per-file smart guess
      const confirmed =
        manualUploadType && uploadDocType ? uploadDocType : guessed;
      const previewUrl =
        typeof URL !== "undefined" &&
        isRasterImageExt(file.name) &&
        file.size > 0 &&
        file.size <= 32 * 1024 * 1024
          ? URL.createObjectURL(file)
          : undefined;
      const canVec = isVectorizableDrawingExt(file.name);
      const defaultVec =
        canVec && (vectorizeDrawings || confirmed === "drawing");
      // Client-side size validation — fail fast without hitting the server
      if (file.size > MAX_UPLOAD_BYTES) {
        return {
          id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
          file,
          guessedType: guessed,
          guessSource,
          confirmedType: confirmed,
          previewUrl,
          status: "error" as PendingFileStatus,
          detail: `Файл слишком большой: ${(file.size / (1024 * 1024)).toFixed(1)} МБ (лимит ${MAX_UPLOAD_MB} МБ)`,
        };
      }
      if (file.size === 0) {
        return {
          id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
          file,
          guessedType: guessed,
          guessSource,
          confirmedType: confirmed,
          status: "error" as PendingFileStatus,
          detail: "Пустой файл",
        };
      }
      return {
        id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
        file,
        guessedType: guessed,
        guessSource,
        confirmedType: confirmed,
        vectorize: defaultVec,
        previewUrl,
        status: "pending" as PendingFileStatus,
      };
    });
    setPendingFiles((prev) => [...prev, ...entries]);
    // Switch to upload tab so user sees the queue
    setTab("upload");

    // Asynchronous in-batch SHA-256 deduplication (no server round-trip for duplicate drops)
    const validEntries = entries.filter((e) => e.status === "pending");
    if (validEntries.length > 0) {
      const hashes = await Promise.all(
        validEntries.map(async (e) => ({
          id: e.id,
          sha: await computeFileSha256Hex(e.file),
        })),
      );
      const hashMap = new Map(
        hashes.filter((h) => h.sha).map((h) => [h.id, h.sha as string]),
      );
      if (hashMap.size > 0) {
        setPendingFiles((prev) => {
          const seen = new Set<string>();
          return prev.map((item) => {
            const sha = item.sha256 ?? hashMap.get(item.id);
            if (!sha) return item;
            if (seen.has(sha) && item.status === "pending") {
              return {
                ...item,
                sha256: sha,
                status: "duplicate" as PendingFileStatus,
                detail: "дубль в очереди",
              };
            }
            seen.add(sha);
            return item.sha256 ? item : { ...item, sha256: sha };
          });
        });
      }
    }

    if (autoStartUpload && validEntries.length > 0) {
      void uploadPendingFiles(validEntries);
    }
  }

  function removeFromQueue(id: string) {
    setPendingFiles((prev) => {
      const target = prev.find((f) => f.id === id);
      if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl);
      return prev.filter((f) => !(f.id === id && f.status !== "uploading"));
    });
  }

  function setQueueFileType(id: string, type: string) {
    setPendingFiles((prev) =>
      prev.map((f) => {
        if (f.id !== id) return f;
        const nextVec =
          type === "drawing" && isVectorizableDrawingExt(f.file.name)
            ? true
            : f.vectorize;
        return {
          ...f,
          confirmedType: type,
          userOverrodeType: Boolean(type),
          vectorize: nextVec,
        };
      }),
    );
  }

  function setQueueFileVectorize(id: string, value: boolean) {
    setPendingFiles((prev) =>
      prev.map((f) => (f.id === id ? { ...f, vectorize: value } : f)),
    );
  }

  function setQueueFilePdfPages(id: string, pages: string) {
    setPendingFiles((prev) =>
      prev.map((f) => (f.id === id ? { ...f, pdfPages: pages } : f)),
    );
  }

  async function rotateQueueFile(id: string) {
    const target = pendingFiles.find((f) => f.id === id && f.status === "pending");
    if (!target || !isRasterImageExt(target.file.name)) return;
    try {
      const rotated = await rotateImageFile90(target.file);
      const nextUrl = URL.createObjectURL(rotated);
      if (target.previewUrl) URL.revokeObjectURL(target.previewUrl);
      setPendingFiles((prev) =>
        prev.map((f) =>
          f.id === id ? { ...f, file: rotated, previewUrl: nextUrl } : f,
        ),
      );
    } catch {
      // Rotation failed on unsupported image codec; keep original file
    }
  }

  async function handleImportUrl() {
    const trimmed = importUrlValue.trim();
    if (!trimmed) return;
    setImportingUrl(true);
    setMessage(null);
    try {
      const res = await mutFetch(`${API}/api/documents/import-url`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: trimmed,
          ...(uploadDocType ? { requested_doc_type: uploadDocType } : {}),
          auto_process: autoProcess,
        }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(String(err.detail ?? `HTTP ${res.status}`));
      }
      const data = await res.json();
      setImportUrlValue("");
      setMessageType("success");
      setMessage(`Импортировано по ссылке: ${data.file_name ?? trimmed}`);
      await loadWorkspace();
    } catch (err) {
      setMessageType("error");
      setMessage(
        err instanceof Error ? err.message : "Не удалось импортировать ссылку",
      );
    } finally {
      setImportingUrl(false);
    }
  }

  function clearDoneFromQueue() {
    setPendingFiles((prev) =>
      prev.filter(
        (f) =>
          f.status === "pending" ||
          f.status === "uploading" ||
          f.status === "error",
      ),
    );
  }

  function clearAllQueue() {
    setPendingFiles((prev) => prev.filter((f) => f.status === "uploading"));
  }

  /** Upload a single file entry using XHR (for upload progress tracking). */
  async function uploadOneFile(entry: PendingFile): Promise<{
    ok: boolean;
    status: number;
    payload: Record<string, unknown>;
  }> {
    const docType =
      manualUploadType && uploadDocType ? uploadDocType : entry.confirmedType;
    const isPinnedType = Boolean(
      docType && (manualUploadType || entry.userOverrodeType),
    );
    const shouldVectorize =
      isVectorizableDrawingExt(entry.file.name) &&
      Boolean(entry.vectorize ?? vectorizeDrawings);
    const params = new URLSearchParams({
      source_channel: uploadSourceChannel || "upload",
      auto_process: String(autoProcess),
      auto_verify: String(autoVerify && autoProcess),
      manual_doc_type_override: String(isPinnedType),
      unpack_archives: String(unpackArchives),
    });
    if (docType) params.set("requested_doc_type", docType);
    if (uploadProject.trim()) params.set("project", uploadProject.trim());
    if (uploadSiteObject.trim())
      params.set("site_object", uploadSiteObject.trim());
    if (shouldVectorize) {
      params.set("vectorize_drawing", "true");
      params.set("vectorize_method", vectorizeMethod || "auto");
      if (sheetFormat) params.set("sheet_format", sheetFormat);
      if (pdfDpi) params.set("pdf_dpi", String(pdfDpi));
      if (entry.pdfPages?.trim()) params.set("pdf_pages", entry.pdfPages.trim());
      if (autoUpscale) params.set("auto_upscale", "true");
    }
    if (runNtdCheck) params.set("run_ntd_check", "true");
    if (checkPrices) params.set("check_prices", "true");
    if (createSpecTable) params.set("create_spec_table", "true");

    const form = new FormData();
    form.append("file", entry.file);
    const url = `${API}/api/documents/ingest?${params}`;

    return new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", url);

      // Pass auth cookie automatically (same-origin)
      xhr.withCredentials = true;
      // CSRF double-submit: read csrf_token cookie and echo it in the header
      const csrfToken = document.cookie.match(
        /(?:^|;\s*)csrf_token=([^;]+)/,
      )?.[1];
      if (csrfToken) {
        xhr.setRequestHeader("X-CSRF-Token", decodeURIComponent(csrfToken));
      }

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) {
          const pct = Math.round((ev.loaded / ev.total) * 100);
          setPendingFiles((prev) =>
            prev.map((f) => (f.id === entry.id ? { ...f, progress: pct } : f)),
          );
        }
      };

      xhr.onload = () => {
        let payload: Record<string, unknown> = {};
        try {
          payload = JSON.parse(xhr.responseText);
        } catch {
          // Тело ответа не JSON (например, страница ошибки прокси). Статус
          // ниже разберут и без него.
        }
        resolve({
          ok: xhr.status >= 200 && xhr.status < 300,
          status: xhr.status,
          payload,
        });
      };

      xhr.onerror = () => resolve({ ok: false, status: 0, payload: {} });
      xhr.ontimeout = () =>
        resolve({ ok: false, status: 0, payload: { detail: "timeout" } });

      xhr.send(form);
    });
  }

  async function uploadPendingFiles(explicitEntries?: PendingFile[]) {
    const toUpload =
      explicitEntries ?? pendingFiles.filter((f) => f.status === "pending");
    if (!toUpload.length) return;
    setUploading(true);
    setMessage(null);
    const uploadedIds: string[] = [];

    // Local counters — avoid stale closure over `pendingFiles` state
    let totalErrors = 0;
    let totalQuarantined = 0;
    let totalDuplicates = 0;
    let totalDone = 0;
    let hasCadOrArchiveLinks = false;

    // Process one file and update its queue entry
    async function processOne(entry: PendingFile) {
      setPendingFiles((prev) =>
        prev.map((f) =>
          f.id === entry.id ? { ...f, status: "uploading", progress: 0 } : f,
        ),
      );

      const { ok, status, payload } = await uploadOneFile(entry).catch(() => ({
        ok: false,
        status: 0,
        payload: {} as Record<string, unknown>,
      }));

      if (status === 0) {
        totalErrors++;
        setPendingFiles((prev) =>
          prev.map((f) =>
            f.id === entry.id
              ? {
                  ...f,
                  status: "error",
                  progress: undefined,
                  detail: "backend недоступен",
                }
              : f,
          ),
        );
        return;
      }

      if (status === 202 || payload.quarantined) {
        totalQuarantined++;
        setPendingFiles((prev) =>
          prev.map((f) =>
            f.id === entry.id
              ? {
                  ...f,
                  status: "quarantined",
                  progress: undefined,
                  detail: String(payload.reason ?? "карантин"),
                }
              : f,
          ),
        );
      } else if (ok && payload.is_duplicate) {
        totalDuplicates++;
        setPendingFiles((prev) =>
          prev.map((f) =>
            f.id === entry.id
              ? {
                  ...f,
                  status: "duplicate",
                  progress: undefined,
                  detail: `дубликат`,
                  duplicateOf: payload.duplicate_of
                    ? String(payload.duplicate_of)
                    : undefined,
                }
              : f,
          ),
        );
      } else if (ok) {
        totalDone++;
        if (payload.id) uploadedIds.push(String(payload.id));
        const cadGenId = payload.cad_generation_id
          ? String(payload.cad_generation_id)
          : undefined;
        const drwId = payload.drawing_id
          ? String(payload.drawing_id)
          : undefined;
        const childIds = Array.isArray(payload.child_document_ids)
          ? payload.child_document_ids
          : [];
        if (cadGenId) hasCadOrArchiveLinks = true;
        if (childIds.length > 0) hasCadOrArchiveLinks = true;
        setPendingFiles((prev) =>
          prev.map((f) =>
            f.id === entry.id
              ? {
                  ...f,
                  status: "done",
                  progress: undefined,
                  detail: cadGenId
                    ? "векторизация запущена"
                    : childIds.length > 0
                      ? `распаковано файлов: ${childIds.length}`
                      : payload.pipeline_queued
                        ? "пайплайн запущен"
                        : "сохранён",
                  detectedType: payload.detected_type
                    ? String(payload.detected_type)
                    : undefined,
                  detectedTypeSource: payload.detected_type_source
                    ? String(payload.detected_type_source)
                    : undefined,
                  documentId: payload.id ? String(payload.id) : undefined,
                  cadGenerationId: cadGenId,
                  drawingId: drwId,
                  childCount: childIds.length || undefined,
                }
              : f,
          ),
        );
      } else {
        totalErrors++;
        const errDetail = payload.detail;
        const detail =
          typeof errDetail === "object" && errDetail !== null
            ? String(
                (errDetail as Record<string, unknown>).error ??
                  `HTTP ${status}`,
              )
            : String(errDetail ?? `HTTP ${status}`);
        setPendingFiles((prev) =>
          prev.map((f) =>
            f.id === entry.id
              ? { ...f, status: "error", progress: undefined, detail }
              : f,
          ),
        );
      }
    }

    // Run up to 3 parallel uploads; each worker drains the shared queue
    const CONCURRENCY = 3;
    const queue = [...toUpload];
    const workers = Array.from(
      { length: Math.min(CONCURRENCY, queue.length) },
      async () => {
        while (queue.length > 0) {
          const entry = queue.shift();
          if (!entry) break;
          await processOne(entry);
        }
      },
    );
    await Promise.all(workers);

    setUploading(false);
    const parts: string[] = [];
    if (totalDone > 0) parts.push(`загружено: ${totalDone}`);
    if (totalErrors > 0) parts.push(`ошибок: ${totalErrors}`);
    if (totalQuarantined > 0) parts.push(`карантин: ${totalQuarantined}`);
    if (totalDuplicates > 0) parts.push(`дублей: ${totalDuplicates}`);
    setMessageType(totalErrors > 0 ? "error" : "success");
    setMessage(parts.join(" · ") || "Готово");
    await Promise.all([loadWorkspace(), loadPipelineCurrent()]);
    if (uploadedIds.length && totalErrors === 0 && !hasCadOrArchiveLinks) {
      setSelectedIds(new Set(uploadedIds));
      setSelectedId(uploadedIds[uploadedIds.length - 1]);
      setTab(autoProcess ? "queue" : "registry");
    } else if (uploadedIds.length) {
      setSelectedIds(new Set(uploadedIds));
      setSelectedId(uploadedIds[uploadedIds.length - 1]);
    }
  }

  /** Retry uploading a single failed file — reset to pending, then trigger upload. */
  function retryFile(id: string) {
    const target = pendingFiles.find((f) => f.id === id && f.status === "error");
    if (!target) return;
    const resetEntry: PendingFile = {
      ...target,
      status: "pending",
      detail: undefined,
      progress: undefined,
    };
    setPendingFiles((prev) =>
      prev.map((f) => (f.id === id ? resetEntry : f)),
    );
    void uploadPendingFiles([resetEntry]);
  }

  async function runAction<T = unknown>(
    action: string,
    fn: () => Promise<T>,
    options?: {
      onSuccess?: (result: T) => void;
      successMessage?: (result: T) => string;
      skipSummaryRefresh?: boolean;
    },
  ) {
    setBusyAction(action);
    setMessage(null);
    let succeeded = false;
    try {
      const result = await fn();
      succeeded = true;
      setMessageType("success");
      setMessage(
        options?.successMessage?.(result) ?? "Команда выполнена",
      );
      options?.onSuccess?.(result);
    } catch (error) {
      setMessageType("error");
      setMessage(error instanceof Error ? error.message : "Ошибка выполнения");
    } finally {
      setBusyAction(null);
      if (succeeded && options?.skipSummaryRefresh) {
        await loadWorkspace();
      } else {
        await refreshSelected();
      }
    }
  }

  async function updateDocument(patch: Record<string, unknown>) {
    if (!selected) return;
    await runAction("save", () =>
      requestJson(`/api/documents/${selected.id}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      }),
    );
  }

  async function batchAction(
    action: string,
    path: string,
    body: Record<string, unknown> = {},
  ) {
    if (!selectedIdsArray.length) return;
    const isDelete = path === "bulk-delete";
    // Require explicit confirmation for destructive bulk operations
    if (isDelete) {
      const ok = confirm(
        `Удалить ${selectedIdsArray.length} документ(ов) и все связанные записи? Это действие необратимо.`,
      );
      if (!ok) return;
    }
    await runAction<{ deleted?: number; missing?: number }>(
      action,
      () =>
        requestJson(`/api/documents/${path}`, {
          method: isDelete ? "DELETE" : "POST",
          body: JSON.stringify({ document_ids: selectedIdsArray, ...body }),
        }),
      isDelete
        ? {
            skipSummaryRefresh: true,
            successMessage: (res) =>
              `Удалено документов: ${res?.deleted ?? selectedIdsArray.length}`,
            onSuccess: () => {
              setSelectAllMatching(false);
              setSelectedIds(new Set());
              setSelectedId(null);
              setSummary(null);
              setDependencies(null);
            },
          }
        : undefined,
    );
  }

  async function deleteCurrentDocument() {
    if (!selected) return;
    if (!confirm("Удалить документ и все связанные записи из баз данных?"))
      return;
    const deletingId = selected.id;
    const deletingName = selected.file_name;
    await runAction(
      "delete",
      () => requestJson(`/api/documents/${deletingId}`, { method: "DELETE" }),
      {
        skipSummaryRefresh: true,
        successMessage: () => `Документ «${deletingName}» удалён`,
        onSuccess: () => {
          setSelectAllMatching(false);
          setSelectedIds((prev) => {
            const next = new Set(prev);
            next.delete(deletingId);
            return next;
          });
          setSelectedId(null);
          setSummary(null);
          setDependencies(null);
        },
      },
    );
  }

  async function createLink() {
    if (!selected || !targetDocumentId) return;
    const resolvedLinkType =
      linkType === "custom" ? customLinkType.trim() || "related" : linkType;
    await runAction("link", () =>
      requestJson(`/api/documents/${selected.id}/links`, {
        method: "POST",
        body: JSON.stringify({
          linked_entity_type: "document",
          linked_entity_id: targetDocumentId,
          link_type: resolvedLinkType,
        }),
      }),
    );
    setTargetDocumentId("");
    setSelectedTargetDoc(null);
    setTargetQuery("");
  }

  async function deleteLink(linkId: string) {
    if (!selected) return;
    await runAction("unlink", () =>
      requestJson(`/api/documents/${selected.id}/links/${linkId}`, {
        method: "DELETE",
      }),
    );
  }

  function toggleSelection(id: string, checked: boolean) {
    setSelectAllMatching(false);
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleAll(checked: boolean) {
    if (!checked) {
      setSelectAllMatching(false);
      setSelectedIds(new Set());
      return;
    }
    setSelectedIds(new Set((workspace?.items ?? []).map((i) => i.document.id)));
  }

  /** Load all IDs matching current filters and select them. */
  async function selectAllAcrossPages() {
    const params = new URLSearchParams();
    if (status) params.set("status", status);
    if (docType) params.set("doc_type", docType);
    if (sourceChannel.trim())
      params.set("source_channel", sourceChannel.trim());
    if (search.trim()) params.set("search", search.trim());
    const data = await requestJson<{ ids: string[]; total: number }>(
      `/api/documents/all-ids?${params}`,
    ).catch(() => null);
    if (!data) return;
    setSelectedIds(new Set(data.ids));
    setSelectAllMatching(true);
  }

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-950/95 px-6 py-4">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1 className="text-xl font-semibold">Документы</h1>
            <div className="mt-1 flex flex-wrap gap-3 text-xs text-slate-400">
              <span>Всего: {workspace?.total ?? 0}</span>
              <span>
                На проверку: {workspace?.status_counts?.needs_review ?? 0}
              </span>
              <span>Карантин: {workspace?.status_counts?.suspicious ?? 0}</span>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {lastRefreshedAt && (
              <span
                className="text-xs text-slate-400"
                title="Данные обновляются автоматически"
              >
                ● обновлено{" "}
                {lastRefreshedAt.toLocaleTimeString("ru-RU", { timeZone: tz(),
                  hour: "2-digit",
                  minute: "2-digit",
                  second: "2-digit",
                })}
              </span>
            )}
            {selectedIds.size > 0 && (
              <span className="rounded-md border border-slate-700 px-2 py-1 text-xs text-slate-300">
                Выбрано: {selectedIds.size}
                {selectAllMatching && " (все)"}
              </span>
            )}
            <button
              onClick={() => {
                setTab("upload");
                fileInputRef.current?.click();
              }}
              disabled={uploading}
              className="rounded-md bg-blue-600 px-3 py-2 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
            >
              {uploading ? "Загрузка…" : "Добавить файлы"}
            </button>
          </div>
        </div>
        <div className="mt-4 flex gap-1 overflow-x-auto">
          {TABS.map((item) => (
            <button
              key={item.key}
              onClick={() => setTab(item.key)}
              className={`shrink-0 rounded-md px-3 py-2 text-sm ${
                tab === item.key
                  ? "bg-slate-100 text-slate-950"
                  : "text-slate-400 hover:bg-slate-900 hover:text-slate-100"
              }`}
            >
              {item.label}
            </button>
          ))}
        </div>
      </header>

      <div className="grid min-h-[calc(100vh-130px)] grid-cols-1 xl:grid-cols-[minmax(0,1fr)_420px]">
        <main className="min-w-0 border-r border-slate-800 p-6">
          <Toolbar
            status={status}
            docType={docType}
            search={search}
            sourceChannel={sourceChannel}
            onStatus={setStatus}
            onDocType={setDocType}
            onSearch={setSearch}
            onSourceChannel={setSourceChannel}
          />

          {message && (
            <div
              className={`mt-4 rounded-md border px-3 py-2 text-sm ${
                messageType === "error"
                  ? "border-red-800 bg-red-950/60 text-red-300"
                  : "border-green-800 bg-green-950/60 text-green-300"
              }`}
            >
              {message}
            </div>
          )}

          {tab === "upload" && (
            <UploadPanel
              dragging={dragging}
              uploading={uploading}
              uploadDocType={uploadDocType}
              uploadSourceChannel={uploadSourceChannel}
              autoProcess={autoProcess}
              autoVerify={autoVerify}
              manualUploadType={manualUploadType}
              uploadProject={uploadProject}
              uploadSiteObject={uploadSiteObject}
              vectorizeDrawings={vectorizeDrawings}
              vectorizeMethod={vectorizeMethod}
              sheetFormat={sheetFormat}
              pdfDpi={pdfDpi}
              autoUpscale={autoUpscale}
              unpackArchives={unpackArchives}
              runNtdCheck={runNtdCheck}
              checkPrices={checkPrices}
              createSpecTable={createSpecTable}
              autoStartUpload={autoStartUpload}
              importUrlValue={importUrlValue}
              importingUrl={importingUrl}
              pendingFiles={pendingFiles}
              fileInputRef={fileInputRef}
              onDrag={setDragging}
              onDragReset={() => {
                dragCounterRef.current = 0;
                setDragging(false);
              }}
              onUploadDocType={setUploadDocType}
              onUploadSourceChannel={setUploadSourceChannel}
              onAutoProcess={setAutoProcess}
              onAutoVerify={setAutoVerify}
              onManualUploadType={setManualUploadType}
              onUploadProject={setUploadProject}
              onUploadSiteObject={setUploadSiteObject}
              onVectorizeDrawings={setVectorizeDrawings}
              onVectorizeMethod={setVectorizeMethod}
              onSheetFormat={setSheetFormat}
              onPdfDpi={setPdfDpi}
              onAutoUpscale={setAutoUpscale}
              onUnpackArchives={setUnpackArchives}
              onRunNtdCheck={setRunNtdCheck}
              onCheckPrices={setCheckPrices}
              onCreateSpecTable={setCreateSpecTable}
              onAutoStartUpload={setAutoStartUpload}
              onImportUrlValue={setImportUrlValue}
              onImportUrl={() => void handleImportUrl()}
              onAddFiles={(files, suggestedProject) =>
                void addFilesToQueue(files, suggestedProject)
              }
              onRemoveFile={removeFromQueue}
              onSetFileType={setQueueFileType}
              onSetFileVectorize={setQueueFileVectorize}
              onSetFilePdfPages={setQueueFilePdfPages}
              onRotateFile={(id) => void rotateQueueFile(id)}
              onUpload={() => void uploadPendingFiles()}
              onClearDone={clearDoneFromQueue}
              onClearAll={clearAllQueue}
              onRetryFile={retryFile}
            />
          )}

          {tab === "registry" && (
            <RegistryPanel
              items={workspace?.items ?? []}
              total={workspace?.total ?? 0}
              selectedId={selectedId}
              selectedIds={selectedIds}
              selectAllMatching={selectAllMatching}
              busyAction={busyAction}
              loadingMore={loadingMore}
              onSelect={setSelectedId}
              onToggle={toggleSelection}
              onToggleAll={toggleAll}
              onSelectAllMatching={selectAllAcrossPages}
              onClearSelection={() => {
                setSelectAllMatching(false);
                setSelectedIds(new Set());
              }}
              onBatch={(path, body) => batchAction(path, path, body)}
              onLoadMore={
                (workspace?.items.length ?? 0) < (workspace?.total ?? 0)
                  ? () => loadWorkspace(true)
                  : undefined
              }
            />
          )}

          {tab === "queue" && (
            <QueuePanel
              items={workspace?.items ?? []}
              pipelineCurrent={pipelineCurrent}
              statusCounts={workspace?.status_counts ?? {}}
              selectedId={selectedId}
              selectedIds={selectedIds}
              busyAction={busyAction}
              onSelect={setSelectedId}
              onBatchProcess={() => batchAction("process", "batch/process")}
              onBatchClassify={() =>
                batchAction("classify", "batch/classify", { force: true })
              }
              onBatchEmbeddings={() =>
                batchAction("embeddings", "batch/embeddings-reindex")
              }
              onBatchMemory={() =>
                batchAction("memory", "batch/memory-rebuild", {
                  build_scope: "extended",
                })
              }
            />
          )}

          {tab === "graph" && (
            <GraphPanel
              selected={selected}
              summary={summary}
              dependencies={dependencies}
              dependencyQuery={dependencyQuery}
              linkType={linkType}
              customLinkType={customLinkType}
              targetQuery={targetQuery}
              targetDocumentId={targetDocumentId}
              selectedTargetDoc={selectedTargetDoc}
              targetSearchResults={targetSearchResults}
              linkedDocNames={linkedDocNames}
              busyAction={busyAction}
              isAdmin={isAdmin}
              showGraphDebug={showGraphDebug}
              onToggleGraphDebug={() => setShowGraphDebug((v) => !v)}
              onDependencyQuery={setDependencyQuery}
              onSearchDependencies={() => loadDependencies(selectedId)}
              onLinkType={setLinkType}
              onCustomLinkType={setCustomLinkType}
              onTargetQuery={setTargetQuery}
              onSelectTargetDoc={(doc) => {
                setTargetDocumentId(doc?.id ?? "");
                setSelectedTargetDoc(doc);
                if (!doc) setTargetQuery("");
              }}
              onCreateLink={createLink}
              onDeleteLink={deleteLink}
              onRebuild={(scope) =>
                selected &&
                runAction("memory", () =>
                  requestJson(
                    `/api/documents/${selected.id}/memory/rebuild?build_scope=${scope}`,
                    { method: "POST" },
                  ),
                )
              }
            />
          )}

          {tab === "ntd" && (
            <NtdPanel
              selected={selected}
              pipeline={pipeline}
              busyAction={busyAction}
              onRun={() =>
                selected &&
                runAction("ntd", () =>
                  requestJson(`/api/documents/${selected.id}/ntd-check`, {
                    method: "POST",
                    body: JSON.stringify({
                      document_id: selected.id,
                      triggered_by: "manual",
                      actor: "user",
                    }),
                  }),
                )
              }
              onCreateSource={() =>
                selected &&
                runAction("ntd-source", () =>
                  requestJson("/api/ntd/documents/from-source", {
                    method: "POST",
                    body: JSON.stringify({
                      source_document_id: selected.id,
                      index_immediately: true,
                    }),
                  }),
                )
              }
            />
          )}
        </main>

        <DetailPanel
          selected={selected}
          pipeline={pipeline}
          busyAction={busyAction}
          onUpdate={updateDocument}
          onDelete={deleteCurrentDocument}
          onClassify={() =>
            selected &&
            runAction("classify", () =>
              requestJson(`/api/documents/${selected.id}/classify?force=true`, {
                method: "POST",
              }),
            )
          }
          onExtract={() =>
            selected &&
            runAction("extract", () =>
              requestJson(`/api/documents/${selected.id}/extract?force=true`, {
                method: "POST",
              }),
            )
          }
        />
      </div>
    </div>
  );
}

function Toolbar({
  status,
  docType,
  search,
  sourceChannel,
  onStatus,
  onDocType,
  onSearch,
  onSourceChannel,
}: {
  status: string;
  docType: string;
  search: string;
  sourceChannel: string;
  onStatus: (value: string) => void;
  onDocType: (value: string) => void;
  onSearch: (value: string) => void;
  onSourceChannel: (value: string) => void;
}) {
  return (
    <div className="grid grid-cols-1 gap-2 md:grid-cols-[1.1fr_0.8fr_0.8fr_0.8fr]">
      <input
        value={search}
        onChange={(event) => onSearch(event.target.value)}
        placeholder="Поиск по имени или hash"
        className="rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm outline-none focus:border-blue-500"
      />
      <select
        value={status}
        onChange={(event) => onStatus(event.target.value)}
        className="rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm"
      >
        {STATUS_FILTERS.map((item) => (
          <option key={item.value} value={item.value}>
            {item.label}
          </option>
        ))}
      </select>
      <select
        value={docType}
        onChange={(event) => onDocType(event.target.value)}
        className="rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm"
      >
        <option value="">Все типы</option>
        {DOC_TYPES.filter((item) => item.value).map((item) => (
          <option key={item.value} value={item.value}>
            {item.label}
          </option>
        ))}
      </select>
      <input
        value={sourceChannel}
        onChange={(event) => onSourceChannel(event.target.value)}
        placeholder="Источник"
        className="rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm outline-none focus:border-blue-500"
      />
    </div>
  );
}

function typeSourceBadge(source: string | undefined, guessedType: string) {
  if (!source && !guessedType)
    return (
      <span className="rounded bg-slate-700 px-1.5 py-0.5 text-xs text-slate-400">
        авто
      </span>
    );
  if (source === "manual")
    return (
      <span className="rounded bg-green-900 px-1.5 py-0.5 text-xs text-green-300">
        вручную
      </span>
    );
  if (source === "extension" || (!source && guessedType))
    return (
      <span className="rounded bg-blue-900 px-1.5 py-0.5 text-xs text-blue-300">
        ↑ расширение
      </span>
    );
  if (source === "ai")
    return (
      <span className="rounded bg-violet-900 px-1.5 py-0.5 text-xs text-violet-300">
        ИИ
      </span>
    );
  return (
    <span className="rounded bg-slate-700 px-1.5 py-0.5 text-xs text-slate-400">
      {TYPE_SOURCE_LABEL[source ?? ""] ?? source}
    </span>
  );
}

function pendingFileStatusIcon(status: PendingFileStatus) {
  if (status === "uploading")
    return (
      <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-blue-400 border-t-transparent" />
    );
  if (status === "done") return <span className="text-emerald-400">✓</span>;
  if (status === "error") return <span className="text-red-400">✗</span>;
  if (status === "quarantined")
    return <span className="text-amber-400">⚠</span>;
  if (status === "duplicate") return <span className="text-slate-400">≡</span>;
  return null;
}

function UploadPanel({
  dragging,
  uploading,
  uploadDocType,
  uploadSourceChannel,
  autoProcess,
  autoVerify,
  manualUploadType,
  uploadProject,
  uploadSiteObject,
  vectorizeDrawings,
  vectorizeMethod,
  sheetFormat,
  pdfDpi,
  autoUpscale,
  unpackArchives,
  runNtdCheck,
  checkPrices,
  createSpecTable,
  autoStartUpload,
  importUrlValue,
  importingUrl,
  pendingFiles,
  fileInputRef,
  onDrag,
  onDragReset,
  onUploadDocType,
  onUploadSourceChannel,
  onAutoProcess,
  onAutoVerify,
  onManualUploadType,
  onUploadProject,
  onUploadSiteObject,
  onVectorizeDrawings,
  onVectorizeMethod,
  onSheetFormat,
  onPdfDpi,
  onAutoUpscale,
  onUnpackArchives,
  onRunNtdCheck,
  onCheckPrices,
  onCreateSpecTable,
  onAutoStartUpload,
  onImportUrlValue,
  onImportUrl,
  onAddFiles,
  onRemoveFile,
  onSetFileType,
  onSetFileVectorize,
  onSetFilePdfPages,
  onRotateFile,
  onUpload,
  onClearDone,
  onClearAll,
  onRetryFile,
}: {
  dragging: boolean;
  uploading: boolean;
  uploadDocType: string;
  uploadSourceChannel: string;
  autoProcess: boolean;
  autoVerify: boolean;
  manualUploadType: boolean;
  uploadProject: string;
  uploadSiteObject: string;
  vectorizeDrawings: boolean;
  vectorizeMethod: string;
  sheetFormat: string;
  pdfDpi: number;
  autoUpscale: boolean;
  unpackArchives: boolean;
  runNtdCheck: boolean;
  checkPrices: boolean;
  createSpecTable: boolean;
  autoStartUpload: boolean;
  importUrlValue: string;
  importingUrl: boolean;
  pendingFiles: PendingFile[];
  fileInputRef: RefObject<HTMLInputElement | null>;
  onDrag: (value: boolean) => void;
  onDragReset: () => void;
  onUploadDocType: (value: string) => void;
  onUploadSourceChannel: (value: string) => void;
  onAutoProcess: (value: boolean) => void;
  onAutoVerify: (value: boolean) => void;
  onManualUploadType: (value: boolean) => void;
  onUploadProject: (value: string) => void;
  onUploadSiteObject: (value: string) => void;
  onVectorizeDrawings: (value: boolean) => void;
  onVectorizeMethod: (value: string) => void;
  onSheetFormat: (value: string) => void;
  onPdfDpi: (value: number) => void;
  onAutoUpscale: (value: boolean) => void;
  onUnpackArchives: (value: boolean) => void;
  onRunNtdCheck: (value: boolean) => void;
  onCheckPrices: (value: boolean) => void;
  onCreateSpecTable: (value: boolean) => void;
  onAutoStartUpload: (value: boolean) => void;
  onImportUrlValue: (value: string) => void;
  onImportUrl: () => void;
  onAddFiles: (files: FileList | File[], suggestedProject?: string | null) => void;
  onRemoveFile: (id: string) => void;
  onSetFileType: (id: string, type: string) => void;
  onSetFileVectorize: (id: string, value: boolean) => void;
  onSetFilePdfPages: (id: string, pages: string) => void;
  onRotateFile: (id: string) => void;
  onUpload: () => void;
  onClearDone: () => void;
  onClearAll: () => void;
  onRetryFile: (id: string) => void;
}) {
  const pendingCount = pendingFiles.filter(
    (f) => f.status === "pending",
  ).length;
  const uploadedCount = pendingFiles.filter((f) => f.status === "done").length;
  const errorCount = pendingFiles.filter((f) => f.status === "error").length;
  const quarantinedCount = pendingFiles.filter(
    (f) => f.status === "quarantined",
  ).length;
  const duplicateCount = pendingFiles.filter(
    (f) => f.status === "duplicate",
  ).length;
  const doneCount = uploadedCount + quarantinedCount + duplicateCount;

  return (
    <section className="mt-5 grid gap-5 lg:grid-cols-[minmax(0,1fr)_380px]">
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept={ACCEPT_ALL_DOCUMENTS}
        className="hidden"
        onChange={(event) => {
          if (event.target.files) onAddFiles(event.target.files);
          // Reset so same file can be re-selected
          event.target.value = "";
        }}
      />

      <div className="flex flex-col gap-3">
        {/* Drop zone — compact when files are queued */}
        <div
          data-upload-zone="true"
          onDragOver={(event) => {
            event.preventDefault();
            onDrag(true);
          }}
          onDragLeave={() => onDrag(false)}
          onDrop={(event) => {
            event.preventDefault();
            onDragReset();
            void extractDroppedFilesFromDataTransfer(event.dataTransfer).then(
              ({ files, rootFolderName }) => {
                if (files.length) onAddFiles(files, rootFolderName);
              },
            );
          }}
          onClick={() => fileInputRef.current?.click()}
          className={`flex cursor-pointer flex-col items-center justify-center rounded-md border border-dashed px-6 text-center transition ${
            pendingFiles.length > 0
              ? "min-h-[80px] py-4"
              : "min-h-[260px] py-10"
          } ${
            dragging
              ? "border-blue-400 bg-blue-950/40"
              : "border-slate-700 bg-slate-900 hover:border-slate-500"
          }`}
        >
          <div className="text-sm font-semibold text-slate-300">
            {uploading ? "Идёт загрузка…" : "Перетащите или выберите файлы"}
          </div>
          <div className="mt-1 text-xs text-slate-400">
            можно перетащить папку или вставить скриншот (Ctrl+V)
          </div>
          {pendingFiles.length === 0 && (
            <div className="mt-2 max-w-lg text-xs text-slate-400">
              Все 74 формата: PDF, сканы (PNG/JPG/TIFF/BMP/WEBP), CAD и 3D (DWG/DXF/STEP/IGES/IFC/STL/BREP/FCStd),
              ЧПУ (NC/G-code), офис (DOCX/DOC/ODT/RTF/XLSX/ODS/PPTX), ЭДО XML УПД, архивы (ZIP/7Z/TAR/GZ), EML/MSG
              <br />
              <span className="text-blue-400">
                XML УПД → мгновенно без LLM · Векторный PDF → 2D DXF · Растр чертежа → виды, параметры ТП и 3D
              </span>
            </div>
          )}
        </div>

        {/* File queue */}
        {pendingFiles.length > 0 && (
          <div className="overflow-hidden rounded-md border border-slate-800">
            <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-3 py-2">
              <span className="text-xs text-slate-400">
                Очередь: {pendingCount} ожидает
                {uploadedCount > 0 && `, ${uploadedCount} загружено`}
                {errorCount > 0 && (
                  <span className="text-red-400">, {errorCount} ошибок</span>
                )}
                {quarantinedCount > 0 && (
                  <span className="text-amber-400">
                    , {quarantinedCount} карантин
                  </span>
                )}
                {duplicateCount > 0 && `, ${duplicateCount} дублей`}
              </span>
              <div className="flex items-center gap-3">
                {doneCount > 0 && (
                  <button
                    onClick={onClearDone}
                    className="text-xs text-slate-400 hover:text-slate-300"
                  >
                    Очистить завершённые
                  </button>
                )}
                {pendingFiles.some((f) => f.status !== "uploading") && (
                  <button
                    onClick={onClearAll}
                    className="text-xs text-red-400/80 hover:text-red-300"
                  >
                    Очистить очередь
                  </button>
                )}
              </div>
            </div>
            <div className="max-h-[340px] divide-y divide-slate-800 overflow-y-auto">
              {pendingFiles.map((pf) => {
                const typeLabel =
                  DOC_TYPES.find((t) => t.value === pf.confirmedType)?.label ??
                  "Авто";
                const detectedLabel = pf.detectedType
                  ? (DOC_TYPES.find((t) => t.value === pf.detectedType)
                      ?.label ?? pf.detectedType)
                  : null;

                return (
                  <div
                    key={pf.id}
                    className="flex items-start gap-2 px-3 py-2.5"
                  >
                    {/* Status icon / thumbnail */}
                    <div className="mt-0.5 flex shrink-0 items-center gap-1.5">
                      <div className="w-4 text-center text-sm">
                        {pendingFileStatusIcon(pf.status)}
                      </div>
                      {pf.previewUrl && (
                        // eslint-disable-next-line @next/next/no-img-element
                        <img
                          src={pf.previewUrl}
                          alt=""
                          className="h-9 w-9 rounded border border-slate-700 object-cover"
                        />
                      )}
                    </div>

                    {/* File info */}
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="truncate text-xs font-medium text-slate-200">
                          {pf.file.name}
                        </span>
                        <span className="shrink-0 text-xs text-slate-400">
                          {fmtBytes(pf.file.size)}
                        </span>
                      </div>

                      {/* Type & contextual "В вектор" row */}
                      <div className="mt-1 flex flex-wrap items-center gap-1.5">
                        {pf.status === "pending" ||
                        pf.status === "uploading" ? (
                          <>
                            {/* Editable type selector */}
                            <select
                              aria-label={`Тип документа для ${pf.file.name}`}
                              value={pf.confirmedType}
                              disabled={
                                pf.status === "uploading" ||
                                (manualUploadType && !!uploadDocType)
                              }
                              onChange={(e) =>
                                onSetFileType(pf.id, e.target.value)
                              }
                              className="rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 text-xs text-slate-200 disabled:opacity-50"
                            >
                              {DOC_TYPES.map((t) => (
                                <option key={t.value} value={t.value}>
                                  {t.label}
                                </option>
                              ))}
                            </select>
                            {/* Source badge — shown when guessed from extension or filename */}
                            {pf.guessedType &&
                              pf.guessedType === pf.confirmedType &&
                              !pf.userOverrodeType &&
                              typeSourceBadge(
                                pf.guessSource ?? "extension",
                                pf.guessedType,
                              )}
                            {/* Contextual "В вектор" toggle for raster/PDF drawings */}
                            {isVectorizableDrawingExt(pf.file.name) &&
                              (pf.confirmedType === "drawing" ||
                                uploadDocType === "drawing" ||
                                vectorizeDrawings) && (
                                <label
                                  className="inline-flex cursor-pointer items-center gap-1 rounded border border-emerald-700/60 bg-emerald-950/40 px-1.5 py-0.5 text-xs text-emerald-300"
                                  title="Векторный PDF → 2D DXF напрямую; растр/скан → разбор по видам + параметры ТП + 3D"
                                >
                                  <input
                                    type="checkbox"
                                    checked={Boolean(
                                      pf.vectorize ?? vectorizeDrawings,
                                    )}
                                    disabled={pf.status === "uploading"}
                                    onChange={(e) =>
                                      onSetFileVectorize(
                                        pf.id,
                                        e.target.checked,
                                      )
                                    }
                                  />
                                  <span>В вектор</span>
                                </label>
                              )}
                            {pf.file.name.toLowerCase().endsWith(".pdf") &&
                              Boolean(pf.vectorize ?? vectorizeDrawings) &&
                              (pf.confirmedType === "drawing" ||
                                uploadDocType === "drawing" ||
                                vectorizeDrawings) && (
                                <input
                                  type="text"
                                  value={pf.pdfPages ?? ""}
                                  disabled={pf.status === "uploading"}
                                  onChange={(e) =>
                                    onSetFilePdfPages(pf.id, e.target.value)
                                  }
                                  placeholder="Стр: 1 / 1-3 / все"
                                  aria-label={`Страницы PDF для ${pf.file.name}`}
                                  className="w-28 rounded border border-slate-700 bg-slate-950 px-1.5 py-0.5 text-xs text-slate-200 placeholder-slate-500"
                                />
                              )}
                          </>
                        ) : (
                          <>
                            {/* After upload: show confirmed + detected + direct CAD/doc links */}
                            <span className="text-xs text-slate-400">
                              {typeLabel}
                            </span>
                            {detectedLabel && detectedLabel !== typeLabel && (
                              <>
                                <span className="text-xs text-slate-400">
                                  →
                                </span>
                                <span className="text-xs text-emerald-400">
                                  {detectedLabel}
                                </span>
                                {typeSourceBadge(
                                  pf.detectedTypeSource,
                                  pf.detectedType ?? "",
                                )}
                              </>
                            )}
                            {detectedLabel &&
                              detectedLabel === typeLabel &&
                              typeSourceBadge(
                                pf.detectedTypeSource,
                                pf.detectedType ?? "",
                              )}
                            {pf.cadGenerationId && (
                              <Link
                                href={`/cad/${pf.cadGenerationId}`}
                                className="rounded bg-emerald-700/80 px-1.5 py-0.5 text-xs font-medium text-white hover:bg-emerald-600"
                              >
                                Открыть в CAD →
                              </Link>
                            )}
                            {pf.documentId && (
                              <Link
                                href={`/documents?id=${pf.documentId}`}
                                className="rounded border border-slate-700 px-1.5 py-0.5 text-xs text-slate-300 hover:bg-slate-800"
                              >
                                Карточка →
                              </Link>
                            )}
                          </>
                        )}
                      </div>

                      {/* Upload progress bar */}
                      {pf.status === "uploading" &&
                        pf.progress !== undefined && (
                          <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-slate-700">
                            <div
                              className="h-full rounded-full bg-blue-500 transition-all duration-150"
                              style={{ width: `${pf.progress}%` }}
                            />
                          </div>
                        )}

                      {/* Result detail */}
                      {pf.detail && (
                        <div
                          className={`mt-0.5 text-xs ${
                            pf.status === "error"
                              ? "text-red-400"
                              : pf.status === "quarantined"
                                ? "text-amber-400"
                                : pf.status === "duplicate"
                                  ? "text-slate-400"
                                  : "text-emerald-400"
                          }`}
                        >
                          {pf.status === "duplicate" && pf.duplicateOf ? (
                            <Link
                              href={`/documents?id=${pf.duplicateOf}`}
                              className="underline hover:text-slate-300"
                              title="Открыть оригинал"
                            >
                              дубликат →
                            </Link>
                          ) : (
                            pf.detail
                          )}
                        </div>
                      )}
                    </div>

                    {/* Action buttons */}
                    <div className="ml-1 flex shrink-0 items-center gap-1">
                      {pf.status === "pending" &&
                        isRasterImageExt(pf.file.name) && (
                          <button
                            type="button"
                            onClick={() => onRotateFile(pf.id)}
                            className="text-slate-400 hover:text-sky-400"
                            title="Повернуть на 90°"
                          >
                            ↻
                          </button>
                        )}
                      {pf.status === "error" && (
                        <button
                          onClick={() => onRetryFile(pf.id)}
                          className="text-slate-400 hover:text-blue-400"
                          title="Повторить загрузку"
                        >
                          ↺
                        </button>
                      )}
                      {pf.status !== "uploading" && (
                        <button
                          onClick={() => onRemoveFile(pf.id)}
                          className="text-slate-400 hover:text-red-400"
                          title="Убрать из очереди"
                        >
                          ×
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            {/* Upload button */}
            {pendingCount > 0 && (
              <div className="border-t border-slate-800 bg-slate-950 px-3 py-2">
                <button
                  onClick={onUpload}
                  disabled={uploading}
                  className="w-full rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-500 disabled:opacity-50 transition-colors"
                >
                  {uploading
                    ? "Загружается…"
                    : `Загрузить ${pendingCount} ${pendingCount === 1 ? "файл" : pendingCount < 5 ? "файла" : "файлов"}`}
                </button>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Settings panel */}
      <div className="rounded-md border border-slate-800 bg-slate-900 p-4">
        <h2 className="text-sm font-semibold">Параметры партии</h2>
        <label className="mt-4 block text-xs text-slate-400">
          Канал загрузки
          <select
            value={uploadSourceChannel}
            onChange={(event) => onUploadSourceChannel(event.target.value)}
            className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
          >
            <option value="upload">Ручная загрузка</option>
            <option value="email">Email</option>
            <option value="manual">Ввод вручную</option>
            <option value="scanner">Сканер</option>
            <option value="other">Другой</option>
          </select>
        </label>
        <label className="mt-4 block text-xs text-slate-400">
          Тип документа (для всей партии)
          <select
            value={uploadDocType}
            onChange={(event) => onUploadDocType(event.target.value)}
            className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
          >
            {DOC_TYPES.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        {uploadDocType && (
          <p className="mt-1 text-xs text-slate-400">
            Тип применяется ко всей партии. Для каждого файла можно задать свой
            тип в очереди выше.
          </p>
        )}
        <label className="mt-4 flex items-center gap-2 text-sm text-slate-300">
          <input
            type="checkbox"
            checked={manualUploadType}
            disabled={!uploadDocType}
            onChange={(event) => onManualUploadType(event.target.checked)}
            suppressHydrationWarning
          />
          <span>
            Закрепить тип (игнорировать авто)
            <span className="block text-xs text-slate-400 mt-0.5">
              Если включено — тип партии перекрывает авто-определение по файлу
            </span>
          </span>
        </label>
        <label className="mt-3 flex items-center gap-2 text-sm text-slate-300">
          <input
            type="checkbox"
            checked={autoProcess}
            onChange={(event) => onAutoProcess(event.target.checked)}
            suppressHydrationWarning
          />
          Запускать полный пайплайн
        </label>
        <label
          className={`mt-3 flex items-start gap-2 text-sm ${
            autoProcess ? "text-slate-300" : "cursor-not-allowed text-slate-400"
          }`}
        >
          <input
            type="checkbox"
            checked={autoVerify}
            disabled={!autoProcess}
            onChange={(event) => onAutoVerify(event.target.checked)}
            className="mt-0.5"
            suppressHydrationWarning
          />
          <span>
            Автоматически проверять и утверждать
            <span className="mt-0.5 block text-xs text-slate-400">
              Повторное извлечение проверочными моделями, утверждение при 95%+
              консенсусе
            </span>
          </span>
        </label>

        {/* Project / Site object binding */}
        <div className="mt-4 grid grid-cols-2 gap-2 border-t border-slate-800 pt-3">
          <label className="block text-xs text-slate-400">
            Проект
            <input
              type="text"
              value={uploadProject}
              onChange={(e) => onUploadProject(e.target.value)}
              placeholder="Напр. Заказ-2026"
              className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-500"
            />
          </label>
          <label className="block text-xs text-slate-400">
            Объект / Цех
            <input
              type="text"
              value={uploadSiteObject}
              onChange={(e) => onUploadSiteObject(e.target.value)}
              placeholder="Цех №2"
              className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-500"
            />
          </label>
        </div>

        {/* Drawings & CAD vectorization block */}
        <div className="mt-4 rounded-md border border-emerald-900/50 bg-emerald-950/20 p-3">
          <label className="flex items-start gap-2 text-sm text-emerald-200">
            <input
              type="checkbox"
              checked={vectorizeDrawings}
              onChange={(e) => onVectorizeDrawings(e.target.checked)}
              className="mt-0.5"
              suppressHydrationWarning
            />
            <span>
              <span className="font-medium">В вектор (растровые и PDF чертежи)</span>
              <span className="mt-0.5 block text-xs text-slate-400">
                Векторный PDF → 2D DXF за &lt;1с; растр → виды, параметры ТП и 3D-модель
              </span>
            </span>
          </label>
          {vectorizeDrawings && (
            <div className="mt-2.5 space-y-2 border-t border-emerald-900/40 pt-2.5 text-xs">
              <label className="block text-slate-400">
                Режим оцифровки
                <select
                  value={vectorizeMethod}
                  onChange={(e) => onVectorizeMethod(e.target.value)}
                  className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-slate-100"
                >
                  <option value="auto">
                    Авто (PDF-вектор → 2D DXF · Растр → Агент CAD 3D + ТП)
                  </option>
                  <option value="cad_api">
                    3D-модель + параметры ТП (CAD API)
                  </option>
                  <option value="cad_agent">
                    3D-модель + параметры ТП (Агент CAD)
                  </option>
                  <option value="flat_svg">
                    Только быстрый 2D-контур (Копия листа DXF / SVG)
                  </option>
                  <option value="cad_agent_2d">
                    2D-чертёж по ЕСКД (Агент 2D)
                  </option>
                </select>
              </label>
              <div className="grid grid-cols-2 gap-2">
                <label className="block text-slate-400">
                  Формат листа
                  <select
                    value={sheetFormat}
                    onChange={(e) => onSheetFormat(e.target.value)}
                    className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-100"
                  >
                    <option value="">Авто</option>
                    <option value="A4">A4</option>
                    <option value="A3">A3</option>
                    <option value="A2">A2</option>
                    <option value="A1">A1</option>
                    <option value="A0">A0</option>
                  </select>
                </label>
                <label className="block text-slate-400">
                  DPI для PDF
                  <select
                    value={pdfDpi}
                    onChange={(e) => onPdfDpi(Number(e.target.value))}
                    className="mt-1 w-full rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-100"
                  >
                    <option value={150}>150 DPI</option>
                    <option value={300}>300 DPI</option>
                    <option value={600}>600 DPI</option>
                  </select>
                </label>
              </div>
              <label className="flex items-center gap-2 text-slate-300">
                <input
                  type="checkbox"
                  checked={autoUpscale}
                  onChange={(e) => onAutoUpscale(e.target.checked)}
                />
                Апскейл мелких размеров и шрифта
              </label>
            </div>
          )}
        </div>

        {/* Smart contextual options for archives / NTD / prices / tables */}
        <div className="mt-4 space-y-2 border-t border-slate-800 pt-3 text-xs text-slate-300">
          <p className="font-medium text-slate-400">Умная обработка</p>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={unpackArchives}
              onChange={(e) => onUnpackArchives(e.target.checked)}
              suppressHydrationWarning
            />
            Распаковывать архивы и вложения (ZIP/7Z/TAR/EML)
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={runNtdCheck}
              onChange={(e) => onRunNtdCheck(e.target.checked)}
              suppressHydrationWarning
            />
            Проверить по базе ГОСТ / НТД
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={checkPrices}
              onChange={(e) => onCheckPrices(e.target.checked)}
              suppressHydrationWarning
            />
            Сверить цены с историей и каталогом
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={createSpecTable}
              onChange={(e) => onCreateSpecTable(e.target.checked)}
              suppressHydrationWarning
            />
            Создать Spec-таблицу (Excel / ODS / CSV)
          </label>
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={autoStartUpload}
              onChange={(e) => onAutoStartUpload(e.target.checked)}
              suppressHydrationWarning
            />
            Загружать сразу при выборе файлов
          </label>
        </div>

        {/* Import from URL */}
        <div className="mt-4 border-t border-slate-800 pt-3">
          <p className="text-xs font-medium text-slate-400">Импорт по ссылке (URL)</p>
          <div className="mt-1.5 flex gap-1.5">
            <input
              type="url"
              value={importUrlValue}
              onChange={(e) => onImportUrlValue(e.target.value)}
              placeholder="https://..."
              aria-label="URL документа для импорта"
              className="min-w-0 flex-1 rounded border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-slate-100 placeholder-slate-500"
            />
            <button
              type="button"
              disabled={importingUrl || !importUrlValue.trim()}
              onClick={onImportUrl}
              className="rounded bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
            >
              {importingUrl ? "…" : "Импорт"}
            </button>
          </div>
        </div>

        {/* Legend */}
        <div className="mt-5 border-t border-slate-800 pt-4">
          <p className="text-xs font-medium text-slate-400">Источник типа</p>
          <div className="mt-2 flex flex-col gap-1.5">
            {typeSourceBadge("extension", "drawing")}
            <span className="text-xs text-slate-400">
              — определён по расширению файла
            </span>
            {typeSourceBadge("ai", "")}
            <span className="text-xs text-slate-400">
              — определён ИИ после анализа
            </span>
            {typeSourceBadge("manual", "")}
            <span className="text-xs text-slate-400">— задан вручную</span>
          </div>
        </div>
      </div>
    </section>
  );
}

function RegistryPanel({
  items,
  total,
  selectedId,
  selectedIds,
  selectAllMatching,
  busyAction,
  loadingMore,
  onSelect,
  onToggle,
  onToggleAll,
  onSelectAllMatching,
  onClearSelection,
  onBatch,
  onLoadMore,
}: {
  items: WorkspaceItem[];
  total: number;
  selectedId: string | null;
  selectedIds: Set<string>;
  selectAllMatching: boolean;
  busyAction: string | null;
  loadingMore: boolean;
  onSelect: (id: string) => void;
  onToggle: (id: string, checked: boolean) => void;
  onToggleAll: (checked: boolean) => void;
  onSelectAllMatching: () => void;
  onClearSelection: () => void;
  onBatch: (path: string, body?: Record<string, unknown>) => void;
  onLoadMore?: () => void;
}) {
  const pageIsFull = items.length < total;
  const pageAllChecked =
    items.length > 0 && items.every((i) => selectedIds.has(i.document.id));

  return (
    <section className="mt-5 overflow-hidden rounded-md border border-slate-800">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-3 py-2">
        <span className="text-sm text-slate-300">
          Документы: {total}
          {items.length < total && ` (показано ${items.length})`}
        </span>
        <div className="flex flex-wrap gap-2">
          <button
            onClick={() => onBatch("batch/process")}
            disabled={!selectedIds.size || Boolean(busyAction)}
            className="rounded-md bg-slate-700 px-3 py-1.5 text-xs hover:bg-slate-600 disabled:opacity-50"
          >
            Обработать
          </button>
          <button
            onClick={() => onBatch("bulk-delete", { delete_files: true })}
            disabled={!selectedIds.size || Boolean(busyAction)}
            className="rounded-md bg-red-950 px-3 py-1.5 text-xs text-red-200 hover:bg-red-900 disabled:opacity-50"
          >
            {busyAction === "bulk-delete"
              ? "Удаление…"
              : selectedIds.size > 0
                ? `Удалить (${selectedIds.size})`
                : "Удалить"}
          </button>
        </div>
      </div>

      {/* Select-all banner — shown when page is fully checked but there are more pages */}
      {pageAllChecked && pageIsFull && (
        <div className="flex items-center justify-between border-b border-slate-800 bg-blue-950/30 px-3 py-2 text-xs text-blue-300">
          {selectAllMatching ? (
            <>
              <span>Выбраны все {selectedIds.size} документов</span>
              <button
                onClick={onClearSelection}
                className="underline hover:text-blue-100"
              >
                Снять выбор
              </button>
            </>
          ) : (
            <>
              <span>
                Выбрано {selectedIds.size} из {total}.
              </span>
              <button
                onClick={onSelectAllMatching}
                className="underline hover:text-blue-100"
              >
                Выбрать все {total} документов
              </button>
            </>
          )}
        </div>
      )}

      <DocumentTable
        items={items}
        selectedId={selectedId}
        selectedIds={selectedIds}
        onSelect={onSelect}
        onToggle={onToggle}
        onToggleAll={onToggleAll}
      />

      {items.length < total && onLoadMore && (
        <div className="border-t border-slate-800 px-3 py-3 text-center">
          <button
            onClick={onLoadMore}
            disabled={loadingMore}
            className="rounded-md bg-slate-800 px-4 py-1.5 text-xs text-slate-300 hover:bg-slate-700 disabled:opacity-50"
          >
            {loadingMore
              ? "Загружаю…"
              : `Загрузить ещё (${total - items.length} документов)`}
          </button>
        </div>
      )}
    </section>
  );
}

function QueuePanel({
  items,
  pipelineCurrent,
  statusCounts,
  selectedId,
  selectedIds,
  busyAction,
  onSelect,
  onBatchProcess,
  onBatchClassify,
  onBatchEmbeddings,
  onBatchMemory,
}: {
  items: WorkspaceItem[];
  pipelineCurrent: {
    document: {
      id: string;
      file_name: string;
      status: string;
      doc_type: string | null;
    } | null;
    pipeline: PipelineStatus | null;
  } | null;
  statusCounts: Record<string, number>;
  selectedId: string | null;
  selectedIds: Set<string>;
  busyAction: string | null;
  onSelect: (id: string) => void;
  onBatchProcess: () => void;
  onBatchClassify: () => void;
  onBatchEmbeddings: () => void;
  onBatchMemory: () => void;
}) {
  // pipelineCurrent comes from /api/documents/pipeline-current — the doc
  // actually on the GPU right now (by most-recent job updated_at).
  const currentDoc = pipelineCurrent?.document ?? null;
  const currentId = currentDoc?.id ?? null;

  // If the GPU doc isn't in workspace's top-100 list, prepend a synthetic row
  // so the user always sees what's being processed right now.
  const currentInList = currentId
    ? items.some((i) => i.document.id === currentId)
    : false;
  const displayItems: WorkspaceItem[] =
    currentDoc && !currentInList
      ? [
          {
            document: {
              id: currentDoc.id,
              file_name: currentDoc.file_name,
              status: currentDoc.status,
              doc_type: currentDoc.doc_type,
              doc_type_confidence: null,
              file_hash: "",
              file_size: 0,
              mime_type: "",
              source_channel: null,
              created_at: "",
              updated_at: "",
            },
            pipeline: (pipelineCurrent?.pipeline ?? {
              processing_status: "running",
              current_step: null,
              processing_error: null,
              pipeline_steps: [],
              extraction_count: 0,
              artifact_count: 0,
              graph_status: null,
              graph_scope: null,
              graph_error: null,
              memory_chunks: 0,
              evidence_spans: 0,
              graph_nodes: 0,
              graph_edges: 0,
              graph_review_pending: 0,
              embedding_records: 0,
              ntd_checks: 0,
              ntd_open_findings: 0,
            }) as PipelineStatus,
          },
          ...items,
        ]
      : items;

  // Total active count from the full DB (status_counts covers all pages).
  const totalActive =
    (statusCounts.ingested ?? 0) +
    (statusCounts.classifying ?? 0) +
    (statusCounts.extracting ?? 0);
  // Queue = total active minus the one currently on the GPU.
  const queueCount = Math.max(totalActive - (currentDoc ? 1 : 0), 0);

  return (
    <section className="mt-5 space-y-4">
      <div className="flex flex-wrap gap-2">
        {[
          { label: "Полный пайплайн", handler: onBatchProcess },
          { label: "Классификация", handler: onBatchClassify },
          { label: "Память и граф", handler: onBatchMemory },
          { label: "Векторизация", handler: onBatchEmbeddings },
        ].map((item) => (
          <button
            key={item.label}
            onClick={item.handler}
            disabled={!selectedIds.size || Boolean(busyAction)}
            className="rounded-md bg-slate-700 px-3 py-2 text-sm hover:bg-slate-600 disabled:opacity-50"
          >
            {item.label}
          </button>
        ))}
      </div>
      <div className="rounded-md border border-slate-800 bg-slate-900/60 px-3 py-2 text-xs text-slate-400">
        Обработка строго последовательная — один документ за раз (GPU).{" "}
        {currentDoc ? (
          <span className="text-blue-300">Сейчас: {currentDoc.file_name}</span>
        ) : (
          <span className="text-slate-400">Сейчас: простаивает</span>
        )}{" "}
        · В очереди: {queueCount}
      </div>
      <div className="overflow-hidden rounded-md border border-slate-800">
        <div className="grid grid-cols-[minmax(220px,1.1fr)_minmax(360px,2fr)_90px] border-b border-slate-800 bg-slate-900 px-3 py-2 text-xs text-slate-400">
          <span>Документ</span>
          <span>Этапы</span>
          <span>Прогресс</span>
        </div>
        {displayItems.map((item) => (
          <button
            key={item.document.id}
            onClick={() => onSelect(item.document.id)}
            className={`grid w-full grid-cols-[minmax(220px,1.1fr)_minmax(360px,2fr)_90px] items-center gap-3 border-b border-slate-900 px-3 py-3 text-left text-sm hover:bg-slate-900 ${
              selectedId === item.document.id ? "bg-slate-900" : ""
            }`}
          >
            <span className="min-w-0">
              <span className="block truncate font-medium text-slate-100">
                {item.document.file_name}
              </span>
              <span className="text-xs text-slate-400">
                {statusLabel(item.document.status)}
                {item.document.id === currentId ? (
                  <span className="ml-2 text-blue-300">● идёт</span>
                ) : (
                  isPipelineActive(item) && (
                    <span className="ml-2 text-amber-300">ожидает</span>
                  )
                )}
              </span>
              {item.pipeline?.processing_error && (
                <span className="mt-1 block truncate text-xs text-red-300">
                  {item.pipeline.processing_error}
                </span>
              )}
            </span>
            <PipelineSteps steps={pipelineSteps(item.pipeline ?? {})} compact />
            <ProgressBar
              value={pipelineProgress(item.pipeline ?? {})}
              failed={Boolean(item.pipeline?.processing_error)}
            />
          </button>
        ))}
        {!displayItems.length && (
          <div className="p-8 text-center text-sm text-slate-400">
            Нет данных
          </div>
        )}
      </div>
    </section>
  );
}

function DocumentTable({
  items,
  selectedId,
  selectedIds,
  onSelect,
  onToggle,
  onToggleAll,
}: {
  items: WorkspaceItem[];
  selectedId: string | null;
  selectedIds: Set<string>;
  onSelect: (id: string) => void;
  onToggle: (id: string, checked: boolean) => void;
  onToggleAll: (checked: boolean) => void;
}) {
  const checkedOnPage = items.filter((i) =>
    selectedIds.has(i.document.id),
  ).length;
  const allChecked = items.length > 0 && checkedOnPage === items.length;
  const indeterminate = checkedOnPage > 0 && checkedOnPage < items.length;

  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[880px] border-collapse text-sm">
        <thead className="bg-slate-900 text-xs text-slate-400">
          <tr>
            <th className="w-10 px-3 py-2 text-left">
              <input
                type="checkbox"
                checked={allChecked}
                ref={(el) => {
                  if (el) el.indeterminate = indeterminate;
                }}
                onChange={(e) => onToggleAll(e.target.checked)}
                disabled={items.length === 0}
                title="Выбрать все"
              />
            </th>
            <th className="px-3 py-2 text-left">Файл</th>
            <th className="px-3 py-2 text-left">Тип</th>
            <th className="px-3 py-2 text-left">Статус</th>
            <th className="px-3 py-2 text-left">Память</th>
            <th className="px-3 py-2 text-left">Граф</th>
            <th className="px-3 py-2 text-left">Дата</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr
              key={item.document.id}
              onClick={() => onSelect(item.document.id)}
              className={`cursor-pointer border-t border-slate-900 hover:bg-slate-900 ${
                selectedId === item.document.id ? "bg-slate-900" : ""
              }`}
            >
              <td
                className="px-3 py-3"
                onClick={(event) => event.stopPropagation()}
              >
                <input
                  type="checkbox"
                  checked={selectedIds.has(item.document.id)}
                  onChange={(event) =>
                    onToggle(item.document.id, event.target.checked)
                  }
                />
              </td>
              <td className="max-w-[360px] px-3 py-3">
                <div className="truncate font-medium">
                  {item.document.file_name}
                </div>
                <div className="text-xs text-slate-400">
                  {fmtBytes(item.document.file_size)} ·{" "}
                  {item.document.source_channel ?? "upload"}
                </div>
              </td>
              <td className="px-3 py-3">
                {docTypeLabel(item.document.doc_type)}
              </td>
              <td className="px-3 py-3">{statusLabel(item.document.status)}</td>
              <td className="px-3 py-3">{item.pipeline?.memory_chunks ?? 0}</td>
              <td className="px-3 py-3">
                {item.pipeline?.graph_nodes ?? 0}/
                {item.pipeline?.graph_edges ?? 0}
              </td>
              <td className="px-3 py-3 text-slate-400">
                {new Date(item.document.created_at).toLocaleDateString("ru-RU", { timeZone: tz() })}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!items.length && (
        <div className="p-8 text-center text-sm text-slate-400">
          Нет документов
        </div>
      )}
    </div>
  );
}

function GraphPanel({
  selected,
  summary,
  dependencies,
  dependencyQuery,
  linkType,
  customLinkType,
  targetQuery,
  targetDocumentId,
  selectedTargetDoc,
  targetSearchResults,
  linkedDocNames,
  busyAction,
  isAdmin,
  showGraphDebug,
  onToggleGraphDebug,
  onDependencyQuery,
  onSearchDependencies,
  onLinkType,
  onCustomLinkType,
  onTargetQuery,
  onSelectTargetDoc,
  onCreateLink,
  onDeleteLink,
  onRebuild,
}: {
  selected: DocumentItem | null;
  summary: ManagementSummary | null;
  dependencies: DependenciesSummary | null;
  dependencyQuery: string;
  linkType: string;
  customLinkType: string;
  targetQuery: string;
  targetDocumentId: string;
  selectedTargetDoc: SearchDocument | null;
  targetSearchResults: SearchDocument[];
  linkedDocNames: Record<
    string,
    { file_name: string; doc_type: string | null }
  >;
  busyAction: string | null;
  isAdmin: boolean;
  showGraphDebug: boolean;
  onToggleGraphDebug: () => void;
  onDependencyQuery: (value: string) => void;
  onSearchDependencies: () => void;
  onLinkType: (value: string) => void;
  onCustomLinkType: (value: string) => void;
  onTargetQuery: (value: string) => void;
  onSelectTargetDoc: (doc: SearchDocument | null) => void;
  onCreateLink: () => void;
  onDeleteLink: (id: string) => void;
  onRebuild: (scope: string) => void;
}) {
  if (!selected) return <EmptySelection />;
  const linkTypeLabel = (value: string) =>
    LINK_TYPE_PRESETS.find((p) => p.value === value)?.label ?? value;
  const docTypeLabel = (value: string | null) =>
    value ? (DOC_TYPE_LABELS[value] ?? value) : null;
  const showResults =
    !selectedTargetDoc &&
    targetQuery.trim().length > 0 &&
    targetSearchResults.length > 0;
  return (
    <section className="mt-5 space-y-5">
      <p className="text-sm text-slate-400">
        Свяжите этот документ с другими — счётом, чертежом, договором, КП —
        чтобы быстро находить связанные файлы. Связь работает в обе стороны.
      </p>
      <div className="rounded-md border border-slate-800 bg-slate-900 p-4 space-y-4">
        <div>
          <label className="mb-1 block text-xs text-slate-400">
            1. Найдите документ, с которым нужно связать
          </label>
          {selectedTargetDoc ? (
            <div className="flex items-center justify-between rounded-md border border-blue-700 bg-blue-950/40 px-3 py-2 text-sm">
              <span className="text-slate-200">
                {selectedTargetDoc.file_name}
                {docTypeLabel(selectedTargetDoc.doc_type)
                  ? ` (${docTypeLabel(selectedTargetDoc.doc_type)})`
                  : ""}
              </span>
              <button
                onClick={() => onSelectTargetDoc(null)}
                className="rounded-md px-2 py-1 text-xs text-slate-400 hover:bg-slate-800"
              >
                Изменить
              </button>
            </div>
          ) : (
            <div className="relative">
              <input
                value={targetQuery}
                onChange={(event) => onTargetQuery(event.target.value)}
                placeholder="Начните вводить имя файла…"
                className="w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm"
              />
              {showResults && (
                <ul className="absolute z-10 mt-1 w-full max-h-56 overflow-auto rounded-md border border-slate-700 bg-slate-950 shadow-lg">
                  {targetSearchResults
                    .filter((item) => item.id !== selected.id)
                    .map((item) => (
                      <li key={item.id}>
                        <button
                          onClick={() => onSelectTargetDoc(item)}
                          className="block w-full px-3 py-2 text-left text-sm text-slate-200 hover:bg-slate-800"
                        >
                          {item.file_name}
                          {docTypeLabel(item.doc_type) && (
                            <span className="ml-2 text-xs text-slate-400">
                              {docTypeLabel(item.doc_type)}
                            </span>
                          )}
                        </button>
                      </li>
                    ))}
                </ul>
              )}
              {targetQuery.trim().length > 0 &&
                targetSearchResults.length === 0 && (
                  <p className="mt-1 text-xs text-slate-400">
                    Ничего не найдено — попробуйте другую часть имени файла.
                  </p>
                )}
            </div>
          )}
        </div>

        <div>
          <label className="mb-1 block text-xs text-slate-400">
            2. Укажите, как документы связаны
          </label>
          <div className="grid gap-2 md:grid-cols-2">
            <select
              value={linkType}
              onChange={(event) => onLinkType(event.target.value)}
              className="rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm"
            >
              {LINK_TYPE_PRESETS.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
            {linkType === "custom" && (
              <input
                value={customLinkType}
                onChange={(event) => onCustomLinkType(event.target.value)}
                placeholder="Свой тип связи"
                className="rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm"
              />
            )}
          </div>
        </div>

        <button
          onClick={onCreateLink}
          disabled={!targetDocumentId || Boolean(busyAction)}
          className="rounded-md bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
        >
          3. Связать документы
        </button>
      </div>

      <div className="rounded-md border border-slate-800 bg-slate-900 p-4">
        <h3 className="mb-3 text-sm font-medium text-slate-300">
          Связанные документы ({summary?.links.length ?? 0})
        </h3>
        {!summary?.links.length ? (
          <p className="text-sm text-slate-400">
            Пока нет связанных документов.
          </p>
        ) : (
          <ul className="space-y-2">
            {summary.links.map((link) => {
              const target =
                link.linked_entity_type === "document"
                  ? linkedDocNames[link.linked_entity_id]
                  : undefined;
              return (
                <li
                  key={link.id}
                  className="flex items-center justify-between rounded-md border border-slate-800 bg-slate-950 px-3 py-2 text-sm"
                >
                  <div>
                    <span className="text-slate-200">
                      {target
                        ? target.file_name
                        : `${link.linked_entity_type}: ${link.linked_entity_id.slice(0, 8)}…`}
                    </span>
                    <span className="ml-2 text-xs text-slate-400">
                      {linkTypeLabel(link.link_type)}
                      {target?.doc_type
                        ? ` · ${DOC_TYPE_LABELS[target.doc_type] ?? target.doc_type}`
                        : ""}
                    </span>
                  </div>
                  <button
                    onClick={() => onDeleteLink(link.id)}
                    className="rounded-md px-2 py-1 text-xs text-red-400 hover:bg-red-950"
                  >
                    Удалить
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {isAdmin && (
        <div>
          <button
            onClick={onToggleGraphDebug}
            className="text-xs text-slate-400 underline hover:text-slate-300"
          >
            {showGraphDebug ? "Скрыть" : "Показать"} технические детали графа
            памяти
          </button>
        </div>
      )}

      {isAdmin && showGraphDebug && (
        <div className="space-y-5">
          <p className="text-xs text-slate-400">
            Окружение графа памяти для этого документа (узлы/рёбра, до которых
            можно дойти за 2 шага от него). Это локальный срез, а не граф
            целиком — общую картину (все узлы/связи, god nodes, кластеры)
            смотрите в{" "}
            <Link
              href="/settings/memory"
              className="text-blue-400 underline"
            >
              Настройки → Память → Графовая аналитика
            </Link>
            .
          </p>
          <div className="grid gap-4 md:grid-cols-2">
            <Metric
              label="Узлы графа (этот документ)"
              value={dependencies?.total_nodes ?? 0}
            />
            <Metric
              label="Рёбра графа (этот документ)"
              value={dependencies?.total_edges ?? 0}
            />
          </div>
          <div className="rounded-md border border-slate-800 bg-slate-900 p-4">
            <div className="grid gap-2 md:grid-cols-[1fr_auto_auto]">
              <input
                value={dependencyQuery}
                onChange={(event) => onDependencyQuery(event.target.value)}
                placeholder="Поиск по зависимостям"
                className="rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm"
              />
              <button
                onClick={onSearchDependencies}
                className="rounded-md bg-slate-700 px-3 py-2 text-sm"
              >
                Найти
              </button>
              <div className="flex gap-2">
                <button
                  onClick={() => onRebuild("compact")}
                  disabled={Boolean(busyAction)}
                  className="rounded-md bg-slate-700 px-3 py-2 text-sm disabled:opacity-50"
                >
                  Compact
                </button>
                <button
                  onClick={() => onRebuild("extended")}
                  disabled={Boolean(busyAction)}
                  className="rounded-md bg-slate-700 px-3 py-2 text-sm disabled:opacity-50"
                >
                  Extended
                </button>
              </div>
            </div>
          </div>
          <div className="grid gap-4 xl:grid-cols-2">
            <ListPanel
              title="Узлы памяти"
              items={(dependencies?.nodes ?? []).map((node) => ({
                id: node.id,
                title: `${node.node_type}: ${node.title}`,
                detail:
                  node.summary ?? `confidence ${node.confidence.toFixed(2)}`,
              }))}
            />
            <ListPanel
              title="Ребра графа"
              items={(dependencies?.edges ?? []).map((edge) => ({
                id: edge.id,
                title: edge.edge_type,
                detail:
                  edge.reason ??
                  `${edge.source_node_id.slice(0, 8)} -> ${edge.target_node_id.slice(0, 8)}`,
              }))}
            />
          </div>
        </div>
      )}
    </section>
  );
}

function NtdPanel({
  selected,
  pipeline,
  busyAction,
  onRun,
  onCreateSource,
}: {
  selected: DocumentItem | null;
  pipeline: PipelineStatus | null;
  busyAction: string | null;
  onRun: () => void;
  onCreateSource: () => void;
}) {
  if (!selected) return <EmptySelection />;
  return (
    <section className="mt-5 space-y-5">
      <div className="grid gap-4 md:grid-cols-3">
        <Metric label="Проверок" value={pipeline?.ntd_checks ?? 0} />
        <Metric
          label="Открытых замечаний"
          value={pipeline?.ntd_open_findings ?? 0}
        />
        <Metric label="Evidence spans" value={pipeline?.evidence_spans ?? 0} />
      </div>
      <div className="flex flex-wrap gap-2 rounded-md border border-slate-800 bg-slate-900 p-4">
        <button
          onClick={onRun}
          disabled={Boolean(busyAction)}
          className="rounded-md bg-blue-600 px-3 py-2 text-sm text-white disabled:opacity-50"
        >
          Проверить на соответствие НТД
        </button>
        <button
          onClick={onCreateSource}
          disabled={Boolean(busyAction)}
          className="rounded-md bg-slate-700 px-3 py-2 text-sm disabled:opacity-50"
        >
          Занести как НТД
        </button>
        <Link
          href="/settings/ntd"
          className="rounded-md bg-slate-700 px-3 py-2 text-sm hover:bg-slate-600"
        >
          База НТД
        </Link>
      </div>
    </section>
  );
}

function isWatchdogError(pipeline: PipelineStatus | null): boolean {
  return (
    pipeline?.processing_status === "failed" &&
    pipeline?.current_step === "watchdog_reset"
  );
}

function DetailPanel({
  selected,
  pipeline,
  busyAction,
  onUpdate,
  onDelete,
  onClassify,
  onExtract,
}: {
  selected: DocumentItem | null;
  pipeline: PipelineStatus | null;
  busyAction: string | null;
  onUpdate: (patch: Record<string, unknown>) => void;
  onDelete: () => void;
  onClassify: () => void;
  onExtract: () => void;
}) {
  return (
    <aside className="min-w-0 bg-slate-950 p-5">
      {!selected ? (
        <EmptySelection />
      ) : (
        <div className="space-y-5">
          <div>
            <h2 className="line-clamp-2 text-lg font-semibold">
              {selected.file_name}
            </h2>
            <p className="mt-1 text-xs text-slate-400">
              {selected.mime_type} · {fmtBytes(selected.file_size)}
            </p>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <Metric
              label="Извлечений"
              value={pipeline?.extraction_count ?? 0}
              compact
            />
            <Metric label="Граф" value={pipeline?.graph_nodes ?? 0} compact />
            <Metric
              label="Векторов"
              value={pipeline?.embedding_records ?? 0}
              compact
            />
            <Metric
              label="НТД"
              value={pipeline?.ntd_open_findings ?? 0}
              compact
            />
          </div>
          <PipelineProgressCard pipeline={pipeline} />
          <label
            key={`${selected.id}-file-name`}
            className="block text-xs text-slate-400"
          >
            Имя файла
            <input
              defaultValue={selected.file_name}
              onBlur={(event) => {
                const nextValue = event.target.value.trim();
                if (nextValue && nextValue !== selected.file_name) {
                  onUpdate({ file_name: nextValue });
                }
              }}
              className="mt-1 w-full rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm text-slate-100"
            />
          </label>
          <label className="block text-xs text-slate-400">
            Тип документа
            <select
              value={selected.doc_type ?? ""}
              onChange={(event) =>
                onUpdate({
                  doc_type: event.target.value || null,
                  manual_doc_type_override: Boolean(event.target.value),
                })
              }
              className="mt-1 w-full rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm text-slate-100"
            >
              {DOC_TYPES.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
          <label className="block text-xs text-slate-400">
            Статус
            <select
              value={selected.status}
              onChange={(event) => onUpdate({ status: event.target.value })}
              className="mt-1 w-full rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm text-slate-100"
            >
              {STATUS_FILTERS.filter((item) => item.value).map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </label>
          <label
            key={`${selected.id}-source`}
            className="block text-xs text-slate-400"
          >
            Источник
            <input
              defaultValue={selected.source_channel ?? ""}
              onBlur={(event) => {
                const nextValue = event.target.value.trim() || null;
                if (nextValue !== selected.source_channel) {
                  onUpdate({ source_channel: nextValue });
                }
              }}
              className="mt-1 w-full rounded-md border border-slate-800 bg-slate-900 px-3 py-2 text-sm text-slate-100"
            />
          </label>
          <div className="grid grid-cols-2 gap-2">
            <button
              onClick={onClassify}
              disabled={Boolean(busyAction)}
              className="rounded-md bg-slate-700 px-3 py-2 text-sm hover:bg-slate-600 disabled:opacity-50"
            >
              Классифицировать
            </button>
            <button
              onClick={onExtract}
              disabled={Boolean(busyAction)}
              className="rounded-md bg-slate-700 px-3 py-2 text-sm hover:bg-slate-600 disabled:opacity-50"
            >
              Распознать
            </button>
            <Link
              href={`/documents/${selected.id}/review`}
              prefetch={false}
              className="rounded-md bg-slate-700 px-3 py-2 text-center text-sm hover:bg-slate-600"
            >
              Review
            </Link>
            <a
              href={`${API}/api/documents/${selected.id}/download`}
              className="rounded-md bg-slate-700 px-3 py-2 text-center text-sm hover:bg-slate-600"
            >
              Скачать
            </a>
          </div>
          <button
            onClick={onDelete}
            disabled={Boolean(busyAction)}
            className="w-full rounded-md bg-red-950 px-3 py-2 text-sm text-red-200 hover:bg-red-900 disabled:opacity-50"
          >
            Удалить полностью
          </button>
          {pipeline?.processing_error && isWatchdogError(pipeline) && (
            <div className="rounded-md border border-amber-800 bg-amber-950/30 p-3 text-sm">
              <p className="font-medium text-amber-300">
                Извлечение заняло слишком долго
              </p>
              <p className="mt-1 text-xs text-amber-400/80">
                Документ отправлен на ручную проверку. Если модель всё ещё
                работает — подождите и обновите страницу. Иначе запустите
                извлечение повторно.
              </p>
              <button
                onClick={onExtract}
                disabled={Boolean(busyAction)}
                className="mt-2 rounded-md bg-amber-700 px-3 py-1.5 text-xs text-white hover:bg-amber-600 disabled:opacity-50"
              >
                Повторить извлечение
              </button>
            </div>
          )}
          {pipeline?.processing_error && !isWatchdogError(pipeline) && (
            <div className="rounded-md border border-red-900 bg-red-950/30 p-3 text-sm text-red-200">
              {pipeline.processing_error}
            </div>
          )}
        </div>
      )}
    </aside>
  );
}

function Metric({
  label,
  value,
  compact = false,
}: {
  label: string;
  value: number;
  compact?: boolean;
}) {
  return (
    <div className="rounded-md border border-slate-800 bg-slate-900 p-3">
      <p className="text-xs text-slate-400">{label}</p>
      <p
        className={
          compact ? "mt-1 text-lg font-semibold" : "mt-1 text-2xl font-semibold"
        }
      >
        {value}
      </p>
    </div>
  );
}

function ListPanel({
  title,
  items,
}: {
  title: string;
  items: Array<{
    id: string;
    title: string;
    detail: string;
    action?: () => void;
  }>;
}) {
  return (
    <div className="rounded-md border border-slate-800 bg-slate-900 p-3">
      <h3 className="text-xs font-semibold uppercase text-slate-400">
        {title}
      </h3>
      <div className="mt-2 max-h-96 overflow-y-auto divide-y divide-slate-800">
        {items.map((item) => (
          <div key={item.id} className="flex gap-2 py-2">
            <div className="min-w-0 flex-1">
              <div className="truncate text-sm text-slate-100">
                {item.title}
              </div>
              <div className="mt-1 line-clamp-2 text-xs text-slate-400">
                {item.detail}
              </div>
            </div>
            {item.action && (
              <button
                onClick={item.action}
                className="self-start rounded-md bg-red-950 px-2 py-1 text-xs text-red-200"
              >
                Удалить
              </button>
            )}
          </div>
        ))}
        {!items.length && (
          <div className="py-6 text-sm text-slate-400">Нет данных</div>
        )}
      </div>
    </div>
  );
}

function EmptySelection() {
  return (
    <div className="rounded-md border border-slate-800 bg-slate-900 p-8 text-center text-sm text-slate-400">
      Выберите документ
    </div>
  );
}
