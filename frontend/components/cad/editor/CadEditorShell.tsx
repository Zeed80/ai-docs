"use client";

import dynamic from "next/dynamic";
import Link from "next/link";
import { useTranslations } from "next-intl";
import {
  ArrowDownCircle,
  ArrowUpCircle,
  Box,
  Check,
  CircleDot,
  Columns2,
  Download,
  ExternalLink,
  FileText,
  GitBranch,
  Grid3x3,
  Layers,
  Maximize,
  MessageSquare,
  Minimize,
  Minus,
  PenTool,
  PlusSquare,
  Redo2,
  RotateCw,
  Ruler,
  Scale,
  Scissors,
  Settings,
  Slash,
  Spline,
  Square,
  SquaresIntersect,
  SquaresUnite,
  Undo2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import FeatureTreePanel, {
  type OperationTreeIssue,
} from "@/components/cad/editor/FeatureTreePanel";
import AssumptionsStrip, {
  type EdgeRepairTarget,
} from "@/components/cad/editor/AssumptionsStrip";
import BlockersAlternativesPanel from "@/components/cad/editor/BlockersAlternativesPanel";
import CadStatusBar from "@/components/cad/editor/CadStatusBar";
import ResizablePane from "@/components/cad/editor/ResizablePane";
import Viewport from "@/components/cad/editor/Viewport";
import PropertiesPanel2, {
  type AddFeatureDraftKind,
} from "@/components/cad/editor/PropertiesPanel2";
import OperationProvenancePanel from "@/components/cad/editor/OperationProvenancePanel";
import TopologyPickerPanel from "@/components/cad/editor/TopologyPickerPanel";
import Ribbon, {
  RibbonButton,
  RibbonDivider,
  RibbonGroup,
  type RibbonTabId,
} from "@/components/cad/editor/Ribbon";
import SketchCanvas from "@/components/cad/editor/sketch/SketchCanvas";
import type { SketchTargetKind } from "@/components/cad/editor/sketch/SketchToolbar";
import FlatCadEditor from "@/components/cad/FlatCadEditor";
import ProfileHolesEditor from "@/components/cad/ProfileHolesEditor";
import SpecEditorPanel from "@/components/cad/SpecEditorPanel";
import EngineeringModelGraphPanel from "@/components/engineering/EngineeringModelGraphPanel";
import type {
  CadDisplayStyle,
  CadDraftPreview,
  CadProjectionMode,
  CadSectionPlane,
  CadViewCommand,
} from "@/components/studio/CadModelViewer";
import { getApiBaseUrl } from "@/lib/api-base";
import { setCadCommands } from "@/lib/cad-command-bus";
import { setActiveCadContext } from "@/lib/workspace-context";

const AssistantPanel = dynamic(
  () =>
    import("@/components/chat/assistant-panel").then((m) => ({
      default: m.AssistantPanel,
    })),
  {
    ssr: false,
    loading: () => <div className="h-full w-full bg-zinc-950" />,
  },
);
import type { SketchProfileSegment } from "@/lib/cad-sketch-api";
import {
  buildEmgTree,
  operationBoundsFromFeatureResults,
  operationsNeedingReview,
} from "@/lib/emg-tree";
import {
  engineeringApi,
  type EngineeringDesignHistory,
  type EngineeringModelGraphRevision,
} from "@/lib/engineering-api";
import {
  approveCadAsDrafter,
  approveCadAsNormcontroller,
  artifactUrl,
  correctSpec,
  diagnosticsPackageUrl,
  getCadCertification,
  getGeneration,
  rebuildSolidInput,
  solidPreviewUrl,
  workingExportUrl,
  type CadCertification,
  type CadTopologyBody,
  type Generation,
  type KernelEdgeDescriptor,
  type KernelFaceDescriptor,
  type Solid3dSummary,
  type SpecAssumption,
  type SpecVerification,
} from "@/lib/studio-api";

type WorkspaceMode = "model3d" | "drawing2d" | "split" | "graph";

const STATUS_LABEL: Record<string, string> = {
  blocked: "Заблокировано",
  built_unverified: "Собрано, не проверено",
  preview_review_required: "Черновик — требует проверки",
  verified: "Проверено",
};

function StatusBadge({ solid }: { solid?: Solid3dSummary }) {
  if (!solid) return null;
  const status =
    solid.build_status ?? (solid.built ? "built_unverified" : "blocked");
  const tone = !solid.built
    ? "bg-red-500/15 text-red-300"
    : status === "preview_review_required"
      ? "bg-amber-500/15 text-amber-300"
      : status === "verified"
        ? "bg-emerald-500/15 text-emerald-300"
        : "bg-sky-500/15 text-sky-300";
  return (
    <span className={`rounded px-2 py-1 text-[11px] font-medium ${tone}`}>
      {STATUS_LABEL[status] ?? status}
    </span>
  );
}

function FullscreenButton({
  targetRef,
}: {
  targetRef: React.RefObject<HTMLDivElement | null>;
}) {
  const [isFullscreen, setIsFullscreen] = useState(false);
  useEffect(() => {
    const onChange = () => setIsFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);
  return (
    <button
      type="button"
      onClick={() => {
        if (document.fullscreenElement) {
          void document.exitFullscreen();
        } else {
          void targetRef.current?.requestFullscreen();
        }
      }}
      title={isFullscreen ? "Выйти из полноэкранного режима" : "На весь экран"}
      className="rounded border border-white/15 p-1.5 text-zinc-300 hover:bg-white/5"
    >
      {isFullscreen ? (
        <Minimize className="h-4 w-4" />
      ) : (
        <Maximize className="h-4 w-4" />
      )}
    </button>
  );
}

export default function CadEditorShell({
  generationId,
}: {
  generationId: string;
}) {
  const t = useTranslations("studio");
  const shellRef = useRef<HTMLDivElement | null>(null);
  const [gen, setGen] = useState<Generation | null>(null);
  const [graphRevision, setGraphRevision] =
    useState<EngineeringModelGraphRevision | null>(null);
  const [selectedOperationId, setSelectedOperationId] = useState<string | null>(
    null,
  );
  const [focusedAssertionId, setFocusedAssertionId] = useState<string | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [rebuildTaskId, setRebuildTaskId] = useState<string | null>(null);
  const [rebuildStatus, setRebuildStatus] = useState<string | null>(null);
  const [workspaceMode, setWorkspaceMode] = useState<WorkspaceMode>("model3d");
  const [ribbonTab, setRibbonTab] = useState<RibbonTabId>("features");
  const [addFeatureDraft, setAddFeatureDraft] =
    useState<AddFeatureDraftKind | null>(null);
  const [booleanDraftOp, setBooleanDraftOp] = useState<
    "fuse" | "cut" | "common"
  >("fuse");
  const [sketchModeActive, setSketchModeActive] = useState(false);
  const [sketchTargetKind, setSketchTargetKind] =
    useState<SketchTargetKind>("boss");
  const [exportedSketchProfile, setExportedSketchProfile] = useState<
    SketchProfileSegment[] | null
  >(null);
  const [deleteBusyId, setDeleteBusyId] = useState<string | null>(null);
  const [pendingDeleteOpId, setPendingDeleteOpId] = useState<string | null>(
    null,
  );
  const [pickedEdgeKey, setPickedEdgeKey] = useState<string | null>(null);
  const [selectedFaceKey, setSelectedFaceKey] = useState<string | null>(null);
  const [selectedEdgeKey, setSelectedEdgeKey] = useState<string | null>(null);
  const [edgeRepairTarget, setEdgeRepairTarget] =
    useState<EdgeRepairTarget | null>(null);
  const [pickedFace, setPickedFace] = useState<KernelFaceDescriptor | null>(
    null,
  );
  const [patternDraftActive, setPatternDraftActive] = useState(false);
  const [certification, setCertification] = useState<CadCertification | null>(
    null,
  );
  const [designHistory, setDesignHistory] =
    useState<EngineeringDesignHistory | null>(null);
  const [historyCursor, setHistoryCursor] = useState<number | null>(null);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [agentBanner, setAgentBanner] = useState<string | null>(null);
  const [pendingAgentReload, setPendingAgentReload] = useState(false);
  const [viewportContextMenu, setViewportContextMenu] = useState<{
    x: number;
    y: number;
    opId: string | null;
  } | null>(null);
  const [externalViewCommand, setExternalViewCommand] =
    useState<CadViewCommand | null>(null);
  const [draftPreview, setDraftPreview] = useState<CadDraftPreview | null>(
    null,
  );

  const triggerViewCommand = useCallback((type: CadViewCommand["type"]) => {
    setExternalViewCommand((prev) => ({ type, nonce: (prev?.nonce ?? 0) + 1 }));
  }, []);

  // Classic CAD 3D Viewport controls
  const [displayStyle, setDisplayStyle] =
    useState<CadDisplayStyle>("shaded_edges");
  const [projectionMode, setProjectionMode] =
    useState<CadProjectionMode>("orthographic");
  const [sectionPlane, setSectionPlane] = useState<CadSectionPlane>({
    enabled: false,
    axis: "z",
    ratio: 0.5,
    inverted: false,
  });
  const [measureActive, setMeasureActive] = useState(false);
  const [showMassProps, setShowMassProps] = useState(false);
  const [loadedBodies, setLoadedBodies] = useState<CadTopologyBody[]>([]);
  const [hiddenBodyIndices, setHiddenBodyIndices] = useState<Set<number>>(
    () => new Set(),
  );
  const [explodeFactor, setExplodeFactor] = useState(0);

  const load = useCallback(async () => {
    try {
      const [nextGen, nextGraph, nextCertification, nextHistory] =
        await Promise.all([
          getGeneration(generationId),
          engineeringApi
            .getGenerationModelGraph(generationId)
            .catch(() => null),
          getCadCertification(generationId).catch(() => null),
          engineeringApi
            .getGenerationDesignHistory(generationId)
            .catch(() => null),
        ]);
      setGen(nextGen);
      setGraphRevision(nextGraph);
      setCertification(nextCertification);
      setDesignHistory(nextHistory);
      setHistoryCursor((current) =>
        current !== null &&
        nextHistory?.revisions.some((item) => item.revision === current)
          ? current
          : (nextHistory?.current_revision ?? null),
      );
      setError(null);
    } catch (e) {
      setError(String((e as Error).message ?? e));
    }
  }, [generationId]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!rebuildTaskId) return;
    let cancelled = false;
    let timer = 0;
    let ticks = 0;
    const poll = () => {
      engineeringApi
        .getTaskStatus(rebuildTaskId)
        .then(async (task) => {
          if (cancelled) return;
          setRebuildStatus(task.status);
          if (["SUCCESS", "FAILURE", "REVOKED"].includes(task.status)) {
            setRebuildTaskId(null);
            const resultError = (task.result as { error?: string } | null)
              ?.error;
            if (task.status === "SUCCESS" && !resultError) {
              await load();
              if (pendingAgentReload) {
                setPendingAgentReload(false);
                setAgentBanner("Света внесла правку в 3D-модель");
              }
            } else {
              setPendingAgentReload(false);
              setError(
                resultError ??
                  `Пересборка завершилась со статусом ${task.status}`,
              );
            }
            return;
          }
          ticks += 1;
          timer = window.setTimeout(poll, ticks < 15 ? 400 : 1200);
        })
        .catch((e) => {
          if (cancelled) return;
          setRebuildTaskId(null);
          setPendingAgentReload(false);
          setError(String(e));
        });
    };
    timer = window.setTimeout(poll, 350);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [rebuildTaskId, load, pendingAgentReload]);

  const tree = useMemo(
    () => (graphRevision ? buildEmgTree(graphRevision.graph) : null),
    [graphRevision],
  );

  useEffect(() => {
    if (!tree) return;
    setSelectedOperationId((current) =>
      current && tree.operations.some((op) => op.id === current)
        ? current
        : (tree.operations[0]?.id ?? null),
    );
  }, [tree]);

  const selectedOperation = useMemo(
    () => tree?.operations.find((op) => op.id === selectedOperationId) ?? null,
    [tree, selectedOperationId],
  );
  const selectedFeatures = useMemo(() => {
    if (!tree || !selectedOperation) return [];
    return selectedOperation.featureIds
      .map((fid) => tree.featuresById.get(fid.replace(/^feature:/, "")))
      .filter((f): f is NonNullable<typeof f> => Boolean(f));
  }, [tree, selectedOperation]);

  const solid = gen?.params?.solid_3d as Solid3dSummary | undefined;
  const specForEditing = (gen?.params?.spec_corrected ?? gen?.params?.spec) as
    Record<string, unknown> | undefined;
  const specAssumptions = (gen?.params?.spec_assumptions ??
    []) as SpecAssumption[];
  const specVerification = gen?.params?.spec_verification as
    SpecVerification | undefined;
  const assumptions = useMemo(() => solid?.assumptions ?? [], [solid]);
  const guessedOperationIds = useMemo(
    () => operationsNeedingReview(tree?.operations ?? [], assumptions),
    [tree, assumptions],
  );
  const operationBounds = useMemo(
    () =>
      operationBoundsFromFeatureResults(
        (solid?.verification as Record<string, unknown> | undefined)
          ?.feature_results ?? solid?.kernel_report?.feature_results,
      ),
    [solid],
  );
  const edges = useMemo<KernelEdgeDescriptor[]>(
    () => solid?.kernel_report?.edges ?? [],
    [solid],
  );
  const faces = useMemo<KernelFaceDescriptor[]>(
    () => solid?.kernel_report?.faces ?? [],
    [solid],
  );
  const bodies = useMemo<CadTopologyBody[]>(
    () =>
      loadedBodies.length > 0
        ? loadedBodies
        : (solid?.kernel_report?.bodies ?? []),
    [loadedBodies, solid],
  );

  const operationIssues = useMemo(() => {
    const issues = new Map<string, OperationTreeIssue[]>();
    const add = (operationId: string, issue: OperationTreeIssue) => {
      const current = issues.get(operationId) ?? [];
      if (
        !current.some(
          (item) => item.code === issue.code && item.message === issue.message,
        )
      ) {
        current.push(issue);
        issues.set(operationId, current);
      }
    };
    const operationByFeature = new Map<string, string>();
    for (const operation of tree?.operations ?? []) {
      for (const featureId of operation.featureIds) {
        operationByFeature.set(featureId, operation.id);
      }
    }
    for (const item of solid?.kernel_report?.feature_results ?? []) {
      const index = Number(item.feature_index);
      if (!Number.isInteger(index) || String(item.status) !== "failed")
        continue;
      const operationId = `operation:${index}`;
      if (!tree?.operations.some((operation) => operation.id === operationId))
        continue;
      add(operationId, {
        code: "KERNEL_FEATURE_FAILED",
        message: String(item.reason ?? "Kernel operation failed"),
        source: "kernel",
      });
    }
    const criticalIds = new Set(
      graphRevision?.graph.verification?.critical_unresolved_assertion_ids ??
        [],
    );
    for (const assertion of graphRevision?.graph.assertions ?? []) {
      if (!criticalIds.has(assertion.id) || assertion.state !== "active")
        continue;
      const operationId = assertion.subject_id.startsWith("operation:")
        ? assertion.subject_id
        : operationByFeature.get(assertion.subject_id);
      if (!operationId) continue;
      add(operationId, {
        code: "CRITICAL_ASSERTION_UNRESOLVED",
        message: assertion.predicate,
        source: "model_graph",
      });
    }
    return issues;
  }, [graphRevision, solid, tree]);

  const handleOperationClick = useCallback((operationId: string | null) => {
    if (operationId) {
      setFocusedAssertionId(null);
      setSelectedOperationId(operationId);
    }
  }, []);

  async function handleRebuildNow() {
    setBusy(true);
    setError(null);
    try {
      const result = await rebuildSolidInput(generationId);
      if (result.rebuild_task_id) {
        setRebuildTaskId(result.rebuild_task_id);
        setRebuildStatus("QUEUED");
      } else {
        await load();
      }
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(false);
    }
  }

  async function handleCertification() {
    setBusy(true);
    setError(null);
    try {
      const next =
        certification?.status === "drafter_approved"
          ? await approveCadAsNormcontroller(generationId)
          : await approveCadAsDrafter(generationId, "mechanical");
      setCertification(next);
      await load();
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(false);
    }
  }

  // Instant Undo/Redo without blocking window.prompt dialog!
  const restoreHistory = useCallback(
    async (direction: "undo" | "redo") => {
      const revisions = designHistory?.revisions ?? [];
      if (revisions.length < 2 || historyCursor === null) return;
      const currentIndex = revisions.findIndex(
        (item) => item.revision === historyCursor,
      );
      const targetIndex = currentIndex + (direction === "undo" ? -1 : 1);
      const target = revisions[targetIndex];
      if (!target) return;
      setBusy(true);
      setError(null);
      try {
        const result = await engineeringApi.restoreGenerationDesignRevision(
          generationId,
          {
            target_revision: target.revision,
            note:
              direction === "undo"
                ? `Отмена действия (откат к r${target.revision})`
                : `Повтор действия (возврат к r${target.revision})`,
            idempotency_key: `restore-design:${crypto.randomUUID()}`,
          },
        );
        setHistoryCursor(target.revision);
        setRebuildTaskId(result.rebuild_task_id);
        setRebuildStatus("QUEUED");
      } catch (e) {
        setError(String((e as Error).message ?? e));
      } finally {
        setBusy(false);
      }
    },
    [designHistory, generationId, historyCursor],
  );

  const handleDeleteOperation = useCallback(
    async (operationId: string, reason: string) => {
      setDeleteBusyId(operationId);
      setError(null);
      try {
        const result = await engineeringApi.removeGenerationModelGraphFeature(
          generationId,
          operationId,
          {
            note: reason.trim() || "Удалено пользователем в 3D-редакторе",
            idempotency_key: `remove-feature:${crypto.randomUUID()}`,
          },
        );
        setHistoryCursor(null);
        setRebuildTaskId(result.rebuild_task_id);
        setRebuildStatus("QUEUED");
      } catch (e) {
        setError(String((e as Error).message ?? e));
      } finally {
        setDeleteBusyId(null);
      }
    },
    [generationId],
  );

  const handleRepairEdge = useCallback(
    async (target: EdgeRepairTarget, edgeKey: string) => {
      const edge = edges.find((item) => item.key === edgeKey);
      if (!edge || edge.vertices.length === 0) {
        setError("Не удалось получить геометрию выбранного ребра");
        return;
      }
      const atZ =
        edge.vertices.reduce((sum, v) => sum + v.z, 0) / edge.vertices.length;
      const atDiameter =
        (edge.vertices.reduce((sum, v) => sum + Math.hypot(v.x, v.y), 0) /
          edge.vertices.length) *
        2;
      const listKey = target.kind === "chamfer" ? "chamfers" : "fillets";
      const body = (specForEditing?.main_view ?? {}) as Record<string, unknown>;
      const list = ((body[listKey] ?? []) as Record<string, unknown>[]).map(
        (item) => ({ ...item }),
      );
      if (target.index >= list.length) {
        setError(
          `Не найдена запись ${listKey}[${target.index}] в спецификации — возможно, она уже была изменена`,
        );
        return;
      }
      list[target.index] = {
        ...list[target.index],
        at_z_mm: Math.round(atZ * 100) / 100,
        at_diameter_mm: Math.round(atDiameter * 100) / 100,
      };
      setBusy(true);
      setError(null);
      try {
        const result = await correctSpec(
          generationId,
          { [listKey]: list },
          { rebuild: true },
        );
        setEdgeRepairTarget(null);
        setSelectedEdgeKey(null);
        if (result.rebuild_task_id) {
          setRebuildTaskId(result.rebuild_task_id);
          setRebuildStatus("QUEUED");
        } else {
          await load();
        }
      } catch (e) {
        setError(String((e as Error).message ?? e));
      } finally {
        setBusy(false);
      }
    },
    [edges, generationId, load, specForEditing],
  );

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if ((event.altKey && event.key.toLowerCase() === "a") || ((event.ctrlKey || event.metaKey) && event.key === "/")) {
        event.preventDefault();
        setAssistantOpen((v) => !v);
        return;
      }
      const target = event.target as HTMLElement | null;
      const typing =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (typing) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
        event.preventDefault();
        void restoreHistory(event.shiftKey ? "redo" : "undo");
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "y") {
        event.preventDefault();
        void restoreHistory("redo");
        return;
      }
      if (event.key === "Delete" && selectedOperationId && !deleteBusyId && !sketchModeActive) {
        event.preventDefault();
        setPendingDeleteOpId(selectedOperationId);
        return;
      }
      if (event.key === "Escape") {
        if (viewportContextMenu) {
          setViewportContextMenu(null);
          return;
        }
        if (pendingDeleteOpId) {
          setPendingDeleteOpId(null);
          return;
        }
        if (sketchModeActive) {
          // SketchCanvas owns Escape confirmation when non-empty.
          return;
        }
        if (edgeRepairTarget) {
          setEdgeRepairTarget(null);
        } else if (addFeatureDraft) {
          setAddFeatureDraft(null);
        } else if (patternDraftActive) {
          setPatternDraftActive(false);
        } else if (measureActive) {
          setMeasureActive(false);
        }
        return;
      }
      if (
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        !sketchModeActive &&
        (workspaceMode === "model3d" || workspaceMode === "split")
      ) {
        const k = event.key.toLowerCase();
        if (k === "f") {
          event.preventDefault();
          triggerViewCommand(event.shiftKey ? "fit_selection" : "fit_model");
        } else if (event.key === "1") {
          triggerViewCommand("view_front");
        } else if (event.key === "2") {
          triggerViewCommand("view_back");
        } else if (event.key === "3") {
          triggerViewCommand("view_left");
        } else if (event.key === "4") {
          triggerViewCommand("view_right");
        } else if (event.key === "5") {
          triggerViewCommand("view_top");
        } else if (event.key === "6") {
          triggerViewCommand("view_bottom");
        } else if (event.key === "0" || event.key === "7") {
          triggerViewCommand("view_iso");
        } else if (k === "o") {
          setProjectionMode((prev) =>
            prev === "orthographic" ? "perspective" : "orthographic",
          );
        } else if (k === "w") {
          const order: CadDisplayStyle[] = [
            "shaded_edges",
            "wireframe",
            "xray",
            "shaded",
          ];
          setDisplayStyle((prev) => order[(order.indexOf(prev) + 1) % order.length]);
        } else if (k === "s") {
          setSectionPlane((prev) => ({ ...prev, enabled: !prev.enabled }));
        } else if (k === "m") {
          setMeasureActive((v) => !v);
        } else if (k === "k") {
          setWorkspaceMode("model3d");
          setAddFeatureDraft((prev) => prev ?? "boss");
          setSketchModeActive(true);
        }
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    selectedOperationId,
    deleteBusyId,
    sketchModeActive,
    edgeRepairTarget,
    addFeatureDraft,
    patternDraftActive,
    measureActive,
    pendingDeleteOpId,
    viewportContextMenu,
    workspaceMode,
    restoreHistory,
    triggerViewCommand,
  ]);

  // Open Sveta drawer on custom event (e.g. from context menu or command palette)
  useEffect(() => {
    const onOpenAssistant = (ev: Event) => {
      const prompt = (ev as CustomEvent<{ prompt?: string }>).detail?.prompt;
      setAssistantOpen(true);
      if (prompt) {
        window.setTimeout(() => {
          window.dispatchEvent(
            new CustomEvent("aidocs:ask", { detail: { text: prompt } }),
          );
        }, 120);
      }
    };
    window.addEventListener("cad-open-assistant", onOpenAssistant);
    return () => window.removeEventListener("cad-open-assistant", onOpenAssistant);
  }, []);

  // Listen for live mutations emitted by Sveta in chat
  useEffect(() => {
    const onDocUpdated = (ev: Event) => {
      const detail = (
        ev as CustomEvent<{
          generationId?: string;
          rebuildTaskId?: string | null;
        }>
      ).detail;
      if (!detail || detail.generationId !== generationId) return;
      if (detail.rebuildTaskId) {
        setHistoryCursor(null);
        setPendingAgentReload(true);
        setRebuildTaskId(detail.rebuildTaskId);
        setRebuildStatus("QUEUED");
      } else {
        void load().then(() => {
          setAgentBanner("Света внесла правку в 3D-модель");
        });
      }
    };
    window.addEventListener("cad-document-updated", onDocUpdated);
    return () => window.removeEventListener("cad-document-updated", onDocUpdated);
  }, [generationId, load]);

  // Publish live 3D/sketch context to Sveta
  useEffect(() => {
    if (!gen) return;
    if (workspaceMode === "drawing2d") return; // FlatCadEditor publishes its own 2d_flat context
    const blockerCount =
      graphRevision?.graph.verification?.critical_unresolved_assertion_ids
        ?.length ?? 0;
    setActiveCadContext({
      generation_id: generationId,
      mode: sketchModeActive ? "sketch" : "3d",
      title:
        gen.prompt ||
        (gen.params?.source_filename as string | undefined) ||
        undefined,
      revision: graphRevision?.revision ?? null,
      has_model: Boolean((gen.params?.solid_3d as Solid3dSummary | undefined)?.built),
      selected_operation_id: selectedOperationId,
      selected_operation_kind: selectedOperation?.kind ?? null,
      selected_face_key: selectedFaceKey,
      selected_edge_key: selectedEdgeKey,
      blocker_count: blockerCount,
      assumption_count: (gen.params?.solid_3d as Solid3dSummary | undefined)
        ?.assumptions?.length,
    });
    return () => {
      setActiveCadContext(null);
    };
  }, [
    gen,
    generationId,
    graphRevision,
    selectedEdgeKey,
    selectedFaceKey,
    selectedOperation?.kind,
    selectedOperationId,
    sketchModeActive,
    workspaceMode,
  ]);

  const toggleBodyVisibility = useCallback((bodyIndex: number) => {
    setHiddenBodyIndices((prev) => {
      const next = new Set(prev);
      if (next.has(bodyIndex)) next.delete(bodyIndex);
      else next.add(bodyIndex);
      return next;
    });
  }, []);

  const isolateBody = useCallback(
    (bodyIndex: number) => {
      if (bodyIndex < 0) {
        setHiddenBodyIndices(new Set());
        return;
      }
      setHiddenBodyIndices(
        new Set(
          bodies
            .map((b) => b.body_index)
            .filter((idx) => idx !== bodyIndex),
        ),
      );
    },
    [bodies],
  );

  const openFeatureDraft = useCallback((kind: AddFeatureDraftKind) => {
    setWorkspaceMode("model3d");
    setPatternDraftActive(false);
    setAddFeatureDraft(kind);
  }, []);

  // Register contextual CAD commands into Ctrl+K Command Palette
  useEffect(() => {
    if (workspaceMode === "drawing2d") return; // FlatCadEditor owns commands in 2D mode
    setCadCommands([
      {
        id: "cad3d-sveta",
        label: "Открыть / скрыть ассистента Свету",
        shortcut: "Alt+A",
        run: () => setAssistantOpen((v) => !v),
      },
      {
        id: "cad3d-sketch",
        label: "3D: Новый 2D-эскиз",
        shortcut: "K",
        run: () => {
          setWorkspaceMode("model3d");
          setAddFeatureDraft((prev) => prev ?? sketchTargetKind);
          setSketchModeActive(true);
        },
      },
      {
        id: "cad3d-hole",
        label: "3D: Добавить отверстие",
        run: () => openFeatureDraft("hole"),
      },
      {
        id: "cad3d-boss",
        label: "3D: Добавить бобышку",
        run: () => openFeatureDraft("boss"),
      },
      {
        id: "cad3d-pocket",
        label: "3D: Добавить карман (вырез)",
        run: () => openFeatureDraft("pocket"),
      },
      {
        id: "cad3d-fillet",
        label: "3D: Скругление ребра",
        run: () => openFeatureDraft("fillet"),
      },
      {
        id: "cad3d-chamfer",
        label: "3D: Фаска на ребре",
        run: () => openFeatureDraft("chamfer"),
      },
      {
        id: "cad3d-shell",
        label: "3D: Оболочка",
        run: () => openFeatureDraft("shell"),
      },
      {
        id: "cad3d-section",
        label: "3D: Включить / выключить сечение",
        shortcut: "S",
        run: () =>
          setSectionPlane((prev) => ({ ...prev, enabled: !prev.enabled })),
      },
      {
        id: "cad3d-measure",
        label: "3D: Включить / выключить рулетку",
        shortcut: "M",
        run: () => setMeasureActive((v) => !v),
      },
      {
        id: "cad3d-mass",
        label: "3D: Показать / скрыть МЦХ и массу",
        run: () => setShowMassProps((v) => !v),
      },
      {
        id: "cad3d-ortho",
        label: "3D: Переключить Орто / Перспектива",
        shortcut: "O",
        run: () =>
          setProjectionMode((prev) =>
            prev === "orthographic" ? "perspective" : "orthographic",
          ),
      },
      {
        id: "cad3d-fit",
        label: "3D: Вписать всю модель",
        shortcut: "F",
        run: () => triggerViewCommand("fit_model"),
      },
      {
        id: "cad3d-rebuild",
        label: "3D: Пересобрать модель",
        run: () => void handleRebuildNow(),
      },
      {
        id: "cad3d-undo",
        label: "3D: Отменить последнее действие",
        shortcut: "Ctrl+Z",
        run: () => void restoreHistory("undo"),
      },
      {
        id: "cad3d-redo",
        label: "3D: Повторить действие",
        shortcut: "Ctrl+Shift+Z",
        run: () => void restoreHistory("redo"),
      },
    ]);
    return () => setCadCommands([]);
  }, [
    openFeatureDraft,
    restoreHistory,
    sketchTargetKind,
    triggerViewCommand,
    workspaceMode,
  ]);

  if (!gen) {
    return (
      <div className="grid h-screen place-items-center bg-zinc-950 text-sm text-zinc-400">
        {error ?? "Загрузка…"}
      </div>
    );
  }

  const previewKind = !gen.accepted ? "preview" : "artifact";
  const modelUrl =
    previewKind === "preview"
      ? solidPreviewUrl(generationId, "stl")
      : artifactUrl(generationId, "stl");
  const topologyUrl =
    previewKind === "preview" && solid?.paths?.topology
      ? solidPreviewUrl(generationId, "topology")
      : gen.accepted
        ? artifactUrl(generationId, "topology")
        : undefined;
  const hasModel = Boolean(solid?.built && solid?.paths?.stl);
  const apiBase = getApiBaseUrl();

  return (
    <div
      ref={shellRef}
      className="flex h-screen flex-col overflow-hidden bg-zinc-950 text-zinc-100"
    >
      {/* Unified Classic CAD Header + Workspace Switcher */}
      <header className="flex flex-wrap items-center gap-2 border-b border-white/10 bg-zinc-900 px-3 py-1.5">
        <Link
          href={`/cad/${generationId}`}
          className="rounded border border-white/15 px-2.5 py-1 text-xs text-zinc-300 hover:bg-white/5"
        >
          ← Карточка чертежа
        </Link>
        <h1 className="min-w-0 max-w-xs truncate text-sm font-semibold text-zinc-100">
          {gen.prompt ||
            (gen.params?.source_filename as string | undefined) ||
            "CAD-студия"}
        </h1>

        {/* Interconnected Workspace Mode Switcher */}
        <nav
          aria-label="Рабочая среда CAD"
          className="flex items-center gap-0.5 rounded-md border border-white/10 bg-zinc-950 p-0.5 text-[11px]"
        >
          {(
            [
              ["model3d", "3D Модель", Box],
              ["drawing2d", "Чертёж ЕСКД", FileText],
              ["split", "Сверка 2D↔3D", Columns2],
              ["graph", "Граф EMG", GitBranch],
            ] as const
          ).map(([mode, label, Icon]) => (
            <button
              key={mode}
              type="button"
              aria-pressed={workspaceMode === mode}
              onClick={() => setWorkspaceMode(mode)}
              className={`flex items-center gap-1 rounded px-2.5 py-1 font-medium transition-colors ${
                workspaceMode === mode
                  ? "bg-sky-600 text-white"
                  : "text-zinc-400 hover:bg-white/5 hover:text-zinc-200"
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          ))}
        </nav>

        <span className="flex-1" />

        <span
          className={`rounded px-2 py-1 text-[10px] font-medium ${
            graphRevision?.graph_role === "design"
              ? "bg-violet-500/15 text-violet-300"
              : "bg-zinc-500/15 text-zinc-300"
          }`}
          title="Правки конструкции хранятся в отдельной ветке :design от результата распознавания"
        >
          {graphRevision?.graph_role === "design"
            ? `Конструкция r${graphRevision.revision}`
            : `Оцифровка r${graphRevision?.revision ?? 0}`}
        </span>
        <StatusBadge solid={solid} />
        {gen.accepted && (
          <span className="rounded bg-emerald-500/15 px-2 py-1 text-[10px] font-medium text-emerald-300">
            Принято
          </span>
        )}
        {rebuildTaskId && (
          <span className="text-[11px] text-sky-300">
            Пересборка… {rebuildStatus}
          </span>
        )}
        <button
          type="button"
          onClick={() => setAssistantOpen((v) => !v)}
          title="Чат со Светой по текущей модели (Alt+A)"
          className={`flex items-center gap-1.5 rounded border px-2.5 py-1 text-xs font-medium transition-colors ${
            assistantOpen
              ? "border-sky-400/50 bg-sky-500/20 text-sky-200"
              : "border-white/15 text-zinc-200 hover:bg-white/5"
          }`}
        >
          <MessageSquare className="h-3.5 w-3.5" />
          Света
        </button>
        <FullscreenButton targetRef={shellRef} />
      </header>

      {/* Classic Parametric CAD Ribbon */}
      {workspaceMode !== "drawing2d" && workspaceMode !== "graph" && (
        <Ribbon active={ribbonTab} onChange={setRibbonTab}>
          {ribbonTab === "sketch" && (
            <RibbonGroup label="2D Эскиз">
              <RibbonButton
                icon={<PenTool className="h-4 w-4" />}
                label={sketchModeActive ? "Закрыть эскиз" : "Новый эскиз"}
                onClick={() => {
                  if (!sketchModeActive) {
                    setWorkspaceMode("model3d");
                    setAddFeatureDraft(sketchTargetKind);
                    setSketchModeActive(true);
                  } else {
                    setSketchModeActive(false);
                  }
                }}
              />
              <span className="px-2 text-[11px] text-zinc-400">
                {sketchModeActive
                  ? "Нарисуйте замкнутый контур с ограничениями, затем нажмите «Использовать этот контур»."
                  : "Создайте 2D-эскиз с решателем ограничений — контур передастся в выбранную операцию."}
              </span>
            </RibbonGroup>
          )}
          {ribbonTab === "features" && (
            <>
              <RibbonGroup label="Профиль и объём">
                <RibbonButton
                  icon={<PenTool className="h-4 w-4" />}
                  label="Эскиз"
                  title="Открыть 2D-эскизник (K)"
                  onClick={() => {
                    setWorkspaceMode("model3d");
                    setAddFeatureDraft(sketchTargetKind);
                    setSketchModeActive(true);
                  }}
                />
                <RibbonButton
                  icon={<ArrowUpCircle className="h-4 w-4" />}
                  label="Бобышка"
                  onClick={() => openFeatureDraft("boss")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<ArrowDownCircle className="h-4 w-4" />}
                  label="Карман"
                  onClick={() => openFeatureDraft("pocket")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<CircleDot className="h-4 w-4" />}
                  label="Отверстие"
                  onClick={() => openFeatureDraft("hole")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Minus className="h-4 w-4" />}
                  label="Ребро"
                  onClick={() => openFeatureDraft("rib")}
                  disabled={!hasModel}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Токарные">
                <RibbonButton
                  icon={<Layers className="h-4 w-4" />}
                  label="Канавка"
                  onClick={() => openFeatureDraft("groove")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Square className="h-4 w-4" />}
                  label="Шпон. паз"
                  onClick={() => openFeatureDraft("keyway")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Settings className="h-4 w-4" />}
                  label="Резьба"
                  onClick={() => openFeatureDraft("thread")}
                  disabled={!hasModel}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Модификация">
                <RibbonButton
                  icon={<Spline className="h-4 w-4" />}
                  label="Скругление"
                  onClick={() => openFeatureDraft("fillet")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Slash className="h-4 w-4" />}
                  label="Фаска"
                  onClick={() => openFeatureDraft("chamfer")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Square className="h-4 w-4" />}
                  label="Оболочка"
                  onClick={() => openFeatureDraft("shell")}
                  disabled={!hasModel}
                />
              </RibbonGroup>
            </>
          )}
          {ribbonTab === "body" && (
            <>
              <RibbonGroup label="Компоненты / Сборка">
                <RibbonButton
                  icon={<PlusSquare className="h-4 w-4" />}
                  label="Тело (Призма)"
                  onClick={() => openFeatureDraft("extrude")}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<CircleDot className="h-4 w-4" />}
                  label="Тело (Вращ.)"
                  onClick={() => openFeatureDraft("revolve")}
                  disabled={!hasModel}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Булевы операции">
                <RibbonButton
                  icon={<SquaresUnite className="h-4 w-4" />}
                  label="Объединение"
                  onClick={() => {
                    setBooleanDraftOp("fuse");
                    openFeatureDraft("boolean");
                  }}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Minus className="h-4 w-4" />}
                  label="Вычитание"
                  onClick={() => {
                    setBooleanDraftOp("cut");
                    openFeatureDraft("boolean");
                  }}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<SquaresIntersect className="h-4 w-4" />}
                  label="Пересечение"
                  onClick={() => {
                    setBooleanDraftOp("common");
                    openFeatureDraft("boolean");
                  }}
                  disabled={!hasModel}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Массивы">
                <RibbonButton
                  icon={<Grid3x3 className="h-4 w-4" />}
                  label="Массив"
                  onClick={() => {
                    setWorkspaceMode("model3d");
                    setAddFeatureDraft(null);
                    setPatternDraftActive(true);
                  }}
                  disabled={!hasModel || !selectedOperationId}
                  title={
                    !hasModel
                      ? "Сначала нужна построенная 3D-модель"
                      : !selectedOperationId
                        ? "Сначала выберите операцию в дереве"
                        : undefined
                  }
                />
              </RibbonGroup>
            </>
          )}
          {ribbonTab === "spec" && (
            <span className="px-2 text-[11px] text-zinc-400">
              Редактирование наружного/внутреннего профиля, отверстий, фасок и основной надписи ГОСТ 2.104.
            </span>
          )}
          {ribbonTab === "inspect" && (
            <>
              <RibbonGroup label="История и сборка">
                <RibbonButton
                  icon={<Undo2 className="h-4 w-4" />}
                  label="Отменить"
                  onClick={() => void restoreHistory("undo")}
                  disabled={
                    busy ||
                    Boolean(rebuildTaskId) ||
                    historyCursor === null ||
                    !designHistory?.revisions.some(
                      (item) => item.revision < historyCursor,
                    )
                  }
                  title="Отменить последнее изменение (Ctrl+Z)"
                />
                <RibbonButton
                  icon={<Redo2 className="h-4 w-4" />}
                  label="Повторить"
                  onClick={() => void restoreHistory("redo")}
                  disabled={
                    busy ||
                    Boolean(rebuildTaskId) ||
                    historyCursor === null ||
                    !designHistory?.revisions.some(
                      (item) => item.revision > historyCursor,
                    )
                  }
                  title="Повторить отменённое изменение (Ctrl+Shift+Z)"
                />
                <RibbonButton
                  icon={<RotateCw className="h-4 w-4" />}
                  label="Пересобрать"
                  onClick={() => void handleRebuildNow()}
                  disabled={busy || Boolean(rebuildTaskId)}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Анализ 3D">
                <RibbonButton
                  icon={<Scissors className="h-4 w-4" />}
                  label="Сечение"
                  onClick={() =>
                    setSectionPlane((prev) => ({
                      ...prev,
                      enabled: !prev.enabled,
                    }))
                  }
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Ruler className="h-4 w-4" />}
                  label="Рулетка"
                  onClick={() => setMeasureActive((v) => !v)}
                  disabled={!hasModel}
                />
                <RibbonButton
                  icon={<Scale className="h-4 w-4" />}
                  label="МЦХ / Масса"
                  onClick={() => setShowMassProps((v) => !v)}
                  disabled={!hasModel}
                />
              </RibbonGroup>
              <RibbonDivider />
              <RibbonGroup label="Выпуск и экспорт">
                {!gen.accepted && (
                  <RibbonButton
                    icon={<Check className="h-4 w-4" />}
                    label={
                      certification?.status === "drafter_approved"
                        ? "Нормоконтроль"
                        : "Подписать"
                    }
                    onClick={() => void handleCertification()}
                    disabled={busy}
                  />
                )}
                <ExportMenu
                  generationId={generationId}
                  accepted={gen.accepted}
                  hasModel={hasModel}
                />
              </RibbonGroup>
            </>
          )}
        </Ribbon>
      )}

      {agentBanner && (
        <div className="flex items-center justify-between border-b border-sky-500/30 bg-sky-950/30 px-3 py-1.5 text-xs text-sky-200">
          <span>{agentBanner}</span>
          <div className="flex items-center gap-2">
            {historyCursor !== null &&
              designHistory?.revisions.some((item) => item.revision < historyCursor) && (
                <button
                  type="button"
                  onClick={() => {
                    setAgentBanner(null);
                    void restoreHistory("undo");
                  }}
                  className="rounded bg-sky-500/20 px-2 py-0.5 text-[11px] text-sky-100 hover:bg-sky-500/30"
                >
                  ↶ Отменить правку
                </button>
              )}
            <button
              type="button"
              onClick={() => setAgentBanner(null)}
              className="text-zinc-400 hover:text-white"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      {pendingDeleteOpId && (
        <div className="flex items-center justify-between border-b border-red-500/40 bg-red-950/30 px-3 py-1.5 text-xs text-red-200">
          <span>
            Удалить операцию «
            {tree?.operations.find((o) => o.id === pendingDeleteOpId)?.kind ??
              pendingDeleteOpId}
            »?
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={Boolean(deleteBusyId)}
              onClick={() => {
                const opId = pendingDeleteOpId;
                setPendingDeleteOpId(null);
                void handleDeleteOperation(
                  opId,
                  "Удалено пользователем в 3D-редакторе",
                );
              }}
              className="rounded bg-red-500/25 px-2.5 py-0.5 font-medium text-red-100 hover:bg-red-500/40"
            >
              Да, удалить
            </button>
            <button
              type="button"
              onClick={() => setPendingDeleteOpId(null)}
              className="rounded border border-white/15 px-2 py-0.5 text-zinc-200 hover:bg-white/10"
            >
              Отмена
            </button>
          </div>
        </div>
      )}

      {error && (
        <div className="flex items-center justify-between border-b border-red-500/30 bg-red-500/10 px-3 py-1.5 text-xs text-red-300">
          <span>{error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="text-red-200 hover:text-white"
          >
            ✕
          </button>
        </div>
      )}

      {/* Mass Properties (МЦХ) Strip */}
      {showMassProps && solid && (
        <div className="flex flex-wrap items-center gap-4 border-b border-sky-500/20 bg-sky-950/20 px-4 py-1.5 text-[11px] text-zinc-200">
          <span className="font-semibold text-sky-300">МЦХ детали:</span>
          {solid.bounds_mm && (
            <span>
              Габариты:{" "}
              <strong className="font-mono">
                {Number(solid.bounds_mm.x ?? 0).toFixed(1)} ×{" "}
                {Number(solid.bounds_mm.y ?? 0).toFixed(1)} ×{" "}
                {Number(solid.bounds_mm.z ?? 0).toFixed(1)} мм
              </strong>
            </span>
          )}
          {typeof solid.volume_mm3 === "number" && (
            <span>
              Объём:{" "}
              <strong className="font-mono">
                {(solid.volume_mm3 / 1000).toFixed(2)} см³
              </strong>
            </span>
          )}
          {typeof solid.kernel_report?.surface_area_mm2 === "number" && (
            <span>
              Площадь:{" "}
              <strong className="font-mono">
                {(solid.kernel_report.surface_area_mm2 / 100).toFixed(2)} см²
              </strong>
            </span>
          )}
          {typeof solid.mass_kg === "number" && (
            <span>
              Масса: <strong className="font-mono">{solid.mass_kg.toFixed(3)} кг</strong>
            </span>
          )}
          <span className="flex-1" />
          <button
            type="button"
            onClick={() => setShowMassProps(false)}
            className="text-zinc-400 hover:text-white"
          >
            ✕
          </button>
        </div>
      )}

      {/* Main Workspace Area */}
      {workspaceMode === "drawing2d" ? (
        <div className="min-h-0 flex-1 overflow-hidden">
          <FlatCadEditor gen={gen} onChanged={load} />
        </div>
      ) : workspaceMode === "graph" ? (
        <div className="min-h-0 flex-1 overflow-auto p-3">
          <EngineeringModelGraphPanel
            generationId={generationId}
            onError={setError}
          />
        </div>
      ) : (
        <div className="flex min-h-0 min-w-0 flex-1 overflow-hidden">
          <ResizablePane
            storageKey="cad-editor:treeWidth"
            defaultWidth={260}
            minWidth={190}
            maxWidth={420}
            side="left"
          >
            <aside className="h-full overflow-y-auto border-r border-white/10 bg-zinc-900/60">
              <div className="border-b border-white/10 px-3 py-2 text-[11px] font-medium uppercase tracking-wide text-zinc-400">
                Дерево построения
              </div>
              {tree ? (
                <FeatureTreePanel
                  operations={tree.operations}
                  guessedOperationIds={guessedOperationIds}
                  selectedId={selectedOperationId}
                  onSelect={(id) => {
                    setFocusedAssertionId(null);
                    setSelectedOperationId(id);
                  }}
                  onDelete={(id, reason) =>
                    void handleDeleteOperation(id, reason)
                  }
                  deleteBusyId={deleteBusyId}
                  operationIssues={operationIssues}
                  bodies={bodies}
                  hiddenBodyIndices={hiddenBodyIndices}
                  onToggleBodyVisibility={toggleBodyVisibility}
                  onIsolateBody={isolateBody}
                  onContextMenu={(opId, ev) => {
                    setViewportContextMenu({
                      x: Math.min(window.innerWidth - 230, Math.max(8, ev.clientX)),
                      y: Math.min(window.innerHeight - 260, Math.max(8, ev.clientY)),
                      opId,
                    });
                  }}
                />
              ) : (
                <p className="p-3 text-xs text-zinc-400">
                  Граф ещё не построен для этой генерации.
                </p>
              )}
            </aside>
          </ResizablePane>

          <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
            {ribbonTab === "spec" ? (
              <div className="min-h-0 flex-1 overflow-y-auto p-3">
                <ProfileHolesEditor
                  generationId={generationId}
                  spec={specForEditing}
                  verification={specVerification}
                  busy={busy}
                  onDone={(result) => {
                    if (result?.rebuild_task_id) {
                      setRebuildTaskId(result.rebuild_task_id);
                      setRebuildStatus("QUEUED");
                    } else {
                      void load();
                    }
                  }}
                  onError={setError}
                  t={t}
                />
                <SpecEditorPanel
                  generationId={generationId}
                  spec={specForEditing}
                  assumptions={specAssumptions}
                  busy={busy}
                  onDone={(result) => {
                    if (result?.rebuild_task_id) {
                      setRebuildTaskId(result.rebuild_task_id);
                      setRebuildStatus("QUEUED");
                    } else {
                      void load();
                    }
                  }}
                  onError={setError}
                  t={t}
                />
              </div>
            ) : sketchModeActive ? (
              <SketchCanvas
                onCancel={() => setSketchModeActive(false)}
                targetKind={sketchTargetKind}
                onTargetKindChange={(nextKind) => {
                  setSketchTargetKind(nextKind);
                  setAddFeatureDraft(nextKind);
                }}
                onExported={(profile) => {
                  setExportedSketchProfile(profile);
                  setAddFeatureDraft((prev) => prev ?? sketchTargetKind);
                  setSketchModeActive(false);
                }}
                onError={setError}
              />
            ) : (
              <>
                <div
                  className="flex min-h-0 min-w-0 flex-1 overflow-hidden"
                  onContextMenu={(e) => {
                    if (workspaceMode !== "model3d" && workspaceMode !== "split") return;
                    e.preventDefault();
                    setViewportContextMenu({
                      x: Math.min(window.innerWidth - 230, Math.max(8, e.clientX)),
                      y: Math.min(window.innerHeight - 260, Math.max(8, e.clientY)),
                      opId: selectedOperationId,
                    });
                  }}
                >
                  {workspaceMode === "split" && (
                    <div className="flex w-1/2 flex-col border-r border-white/10 bg-zinc-950">
                      <div className="flex items-center justify-between border-b border-white/10 px-3 py-1.5 text-[11px] text-zinc-400">
                        <span>Исходный чертёж (сверка 2D ↔ 3D)</span>
                        {solid?.paths?.overlay && (
                          <a
                            href={solidPreviewUrl(generationId, "overlay")}
                            target="_blank"
                            rel="noopener"
                            className="text-sky-300 hover:underline"
                          >
                            Наложение перепроекции ↗
                          </a>
                        )}
                      </div>
                      <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-2">
                        {/* eslint-disable-next-line @next/next/no-img-element */}
                        <img
                          src={`${apiBase}/api/image-gen/${generationId}/source`}
                          alt="Исходный чертёж"
                          className="max-h-full max-w-full object-contain"
                        />
                      </div>
                    </div>
                  )}
                  <Viewport
                    hasModel={hasModel}
                    modelUrl={modelUrl}
                    topologyUrl={topologyUrl}
                    faces={faces}
                    edges={edges}
                    bodies={bodies}
                    operationBounds={operationBounds}
                    flaggedOperationIds={guessedOperationIds}
                    selectedOperationId={selectedOperationId}
                    onOperationClick={handleOperationClick}
                    selectedFaceKey={selectedFaceKey}
                    onFaceSelect={(key) => {
                      setSelectedFaceKey(key);
                      if (key && !measureActive) setSelectedEdgeKey(null);
                      if (
                        key &&
                        (addFeatureDraft === "boss" ||
                          addFeatureDraft === "pocket" ||
                          addFeatureDraft === "hole" ||
                          addFeatureDraft === "rib")
                      ) {
                        const face = faces.find((item) => item.key === key);
                        if (face) setPickedFace(face);
                      }
                    }}
                    selectedEdgeKey={selectedEdgeKey}
                    edgePickActive={
                      Boolean(edgeRepairTarget) ||
                      addFeatureDraft === "fillet" ||
                      addFeatureDraft === "chamfer"
                    }
                    onEdgeSelect={(key) => {
                      if (key) {
                        setSelectedEdgeKey(key);
                        if (!measureActive) setSelectedFaceKey(null);
                        if (edgeRepairTarget) {
                          void handleRepairEdge(edgeRepairTarget, key);
                        } else if (
                          addFeatureDraft === "fillet" ||
                          addFeatureDraft === "chamfer"
                        ) {
                          setPickedEdgeKey(key);
                        }
                      }
                    }}
                    displayStyle={displayStyle}
                    onDisplayStyleChange={setDisplayStyle}
                    projectionMode={projectionMode}
                    onProjectionModeChange={setProjectionMode}
                    sectionPlane={sectionPlane}
                    onSectionPlaneChange={setSectionPlane}
                    measureActive={measureActive}
                    onMeasureActiveChange={setMeasureActive}
                    hiddenBodyIndices={hiddenBodyIndices}
                    explodeFactor={explodeFactor}
                    onExplodeFactorChange={setExplodeFactor}
                    onBodiesLoaded={setLoadedBodies}
                    externalViewCommand={externalViewCommand}
                    draftPreview={draftPreview}
                  />
                </div>
                <AssumptionsStrip
                  assumptions={assumptions}
                  operations={tree?.operations ?? []}
                  onSelectOperation={(id) => {
                    setFocusedAssertionId(null);
                    setSelectedOperationId(id);
                  }}
                  onRepairEdge={setEdgeRepairTarget}
                />
                {edgeRepairTarget && (
                  <div className="shrink-0 border-t border-sky-500/30 bg-sky-500/10 px-3 py-1.5 text-[11px] text-sky-200">
                    Кликните ребро на модели, чтобы задать положение{" "}
                    {edgeRepairTarget.kind === "chamfer"
                      ? "фаски"
                      : "скругления"}{" "}
                    №{edgeRepairTarget.index + 1}.{" "}
                    <button
                      type="button"
                      onClick={() => setEdgeRepairTarget(null)}
                      className="underline decoration-dotted hover:text-white"
                    >
                      Отмена
                    </button>
                  </div>
                )}
                {graphRevision && (
                  <BlockersAlternativesPanel
                    generationId={generationId}
                    graph={graphRevision.graph}
                    operations={tree?.operations ?? []}
                    onNavigate={(assertionId, operationId) => {
                      setFocusedAssertionId(assertionId);
                      if (operationId) setSelectedOperationId(operationId);
                    }}
                  />
                )}
              </>
            )}
            <CadStatusBar
              selectedOperation={selectedOperation}
              operationCount={tree?.operations.length ?? 0}
              needsReviewCount={guessedOperationIds.size}
              hasModel={hasModel}
              incrementalBuild={solid?.kernel_report?.incremental_build}
            />
          </main>

          {/* Clean Classic CAD PropertyManager Right Dock (Parameters FIRST!) */}
          <ResizablePane
            storageKey="cad-editor:propertiesWidth"
            defaultWidth={360}
            minWidth={280}
            maxWidth={540}
            side="right"
          >
            <aside className="h-full overflow-y-auto border-l border-white/10 bg-zinc-900/60">
              <div className="border-b border-white/10 px-3 py-2 text-[11px] font-medium uppercase tracking-wide text-zinc-400">
                Свойства и параметры
              </div>
              <PropertiesPanel2
                generationId={generationId}
                operation={selectedOperation}
                features={selectedFeatures}
                edges={edges}
                bodies={bodies}
                addFeatureDraft={addFeatureDraft}
                initialBooleanOp={booleanDraftOp}
                onAddFeatureDraftChange={setAddFeatureDraft}
                sketchModeActive={sketchModeActive}
                onStartSketch={() => setSketchModeActive(true)}
                exportedSketchProfile={exportedSketchProfile}
                onSketchProfileConsumed={() => setExportedSketchProfile(null)}
                pickedEdgeKey={pickedEdgeKey}
                onEdgeKeyConsumed={() => setPickedEdgeKey(null)}
                pickedFace={pickedFace}
                onFaceConsumed={() => setPickedFace(null)}
                patternDraftActive={patternDraftActive}
                onPatternDraftChange={setPatternDraftActive}
                onSaved={() => void load()}
                onRebuildQueued={(taskId) => {
                  setHistoryCursor(null);
                  setRebuildTaskId(taskId);
                  setRebuildStatus("QUEUED");
                }}
                onError={setError}
                onDraftPreviewChange={setDraftPreview}
              />
              <TopologyPickerPanel
                faces={faces}
                edges={edges}
                selectedFaceKey={selectedFaceKey}
                selectedEdgeKey={selectedEdgeKey}
                onSelectFace={(key) => {
                  setSelectedFaceKey(key);
                  if (
                    key &&
                    (addFeatureDraft === "boss" ||
                      addFeatureDraft === "pocket" ||
                      addFeatureDraft === "hole" ||
                      addFeatureDraft === "rib")
                  ) {
                    const face = faces.find((item) => item.key === key);
                    if (face) setPickedFace(face);
                  }
                }}
                onSelectEdge={(key) => {
                  setSelectedEdgeKey(key);
                  if (!key) return;
                  if (edgeRepairTarget) {
                    void handleRepairEdge(edgeRepairTarget, key);
                  } else if (
                    addFeatureDraft === "fillet" ||
                    addFeatureDraft === "chamfer"
                  ) {
                    setPickedEdgeKey(key);
                  }
                }}
              />
              {graphRevision && (
                <OperationProvenancePanel
                  generationId={generationId}
                  graph={graphRevision.graph}
                  operation={selectedOperation}
                  focusedAssertionId={focusedAssertionId}
                />
              )}
            </aside>
          </ResizablePane>

          {assistantOpen && (
            <ResizablePane
              storageKey="cad-editor:assistantWidth"
              defaultWidth={380}
              minWidth={300}
              maxWidth={560}
              side="right"
            >
              <aside className="flex h-full flex-col border-l border-white/10 bg-zinc-950">
                <div className="flex items-center justify-between border-b border-white/10 bg-zinc-900 px-3 py-1.5 text-xs">
                  <span className="font-medium text-sky-300">
                    Света · CAD-ассистент
                  </span>
                  <button
                    type="button"
                    onClick={() => setAssistantOpen(false)}
                    title="Закрыть панель Светы (Alt+A)"
                    className="rounded p-1 text-zinc-400 hover:bg-white/10 hover:text-white"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
                <div className="min-h-0 flex-1 overflow-hidden">
                  <AssistantPanel />
                </div>
              </aside>
            </ResizablePane>
          )}
        </div>
      )}

      {/* Right-click context menu for 3D viewport & feature tree */}
      {viewportContextMenu && (
        <div
          className="fixed inset-0 z-40"
          onClick={() => setViewportContextMenu(null)}
          onContextMenu={(e) => {
            e.preventDefault();
            setViewportContextMenu(null);
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{ left: viewportContextMenu.x, top: viewportContextMenu.y }}
            className="absolute z-50 w-56 rounded-md border border-white/15 bg-zinc-900 py-1 text-xs text-zinc-200 shadow-2xl"
          >
            {selectedFaceKey && (
              <button
                type="button"
                onClick={() => {
                  const face = faces.find((f) => f.key === selectedFaceKey);
                  if (face) setPickedFace(face);
                  setViewportContextMenu(null);
                  openFeatureDraft("hole");
                }}
                className="flex w-full items-center px-3 py-1.5 text-left text-sky-200 hover:bg-sky-500/15"
              >
                Отверстие на выбранной грани
              </button>
            )}
            {selectedEdgeKey && (
              <>
                <button
                  type="button"
                  onClick={() => {
                    setPickedEdgeKey(selectedEdgeKey);
                    setViewportContextMenu(null);
                    openFeatureDraft("chamfer");
                  }}
                  className="flex w-full items-center px-3 py-1.5 text-left text-sky-200 hover:bg-sky-500/15"
                >
                  Фаска на выбранном ребре
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setPickedEdgeKey(selectedEdgeKey);
                    setViewportContextMenu(null);
                    openFeatureDraft("fillet");
                  }}
                  className="flex w-full items-center px-3 py-1.5 text-left text-sky-200 hover:bg-sky-500/15"
                >
                  Скругление на выбранном ребре
                </button>
              </>
            )}
            {viewportContextMenu.opId && (
              <>
                <button
                  type="button"
                  onClick={() => {
                    setSelectedOperationId(viewportContextMenu.opId);
                    setViewportContextMenu(null);
                    triggerViewCommand("fit_selection");
                  }}
                  className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
                >
                  <span>Приблизить к операции</span>
                  <span className="text-[10px] text-zinc-400">Shift+F</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setSelectedOperationId(viewportContextMenu.opId);
                    setViewportContextMenu(null);
                    setAddFeatureDraft(null);
                    setPatternDraftActive(true);
                  }}
                  className="flex w-full items-center px-3 py-1.5 text-left hover:bg-white/10"
                >
                  Массив из операции…
                </button>
                <button
                  type="button"
                  onClick={() => {
                    const opId = viewportContextMenu.opId!;
                    setViewportContextMenu(null);
                    setPendingDeleteOpId(opId);
                  }}
                  className="flex w-full items-center justify-between px-3 py-1.5 text-left text-red-300 hover:bg-red-500/15"
                >
                  <span>Удалить операцию</span>
                  <span className="text-[10px] text-zinc-400">Del</span>
                </button>
                <div className="my-1 border-t border-white/10" />
              </>
            )}
            <button
              type="button"
              onClick={() => {
                setViewportContextMenu(null);
                triggerViewCommand("fit_model");
              }}
              className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
            >
              <span>Вписать всю модель</span>
              <span className="text-[10px] text-zinc-400">F</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setViewportContextMenu(null);
                setSectionPlane((prev) => ({ ...prev, enabled: !prev.enabled }));
              }}
              className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
            >
              <span>{sectionPlane.enabled ? "Скрыть сечение" : "Сечение X/Y/Z"}</span>
              <span className="text-[10px] text-zinc-400">S</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setViewportContextMenu(null);
                setMeasureActive((v) => !v);
              }}
              className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
            >
              <span>{measureActive ? "Выключить рулетку" : "Рулетка 3D"}</span>
              <span className="text-[10px] text-zinc-400">M</span>
            </button>
            <button
              type="button"
              onClick={() => {
                const opDesc = selectedOperation
                  ? `операции «${selectedOperation.kind}» (${selectedOperation.id})`
                  : "текущей 3D-модели";
                const extra = selectedFaceKey
                  ? `, выбрана грань ${selectedFaceKey}`
                  : selectedEdgeKey
                    ? `, выбрано ребро ${selectedEdgeKey}`
                    : "";
                setViewportContextMenu(null);
                window.dispatchEvent(
                  new CustomEvent("cad-open-assistant", {
                    detail: {
                      prompt: `Посмотри параметры ${opDesc}${extra} и помоги с дальнейшим редактированием.`,
                    },
                  }),
                );
              }}
              className="flex w-full items-center gap-1.5 border-t border-white/10 px-3 py-1.5 text-left text-sky-300 hover:bg-sky-500/15"
            >
              <span>✦ Спросить Свету об этом</span>
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function ExportMenu({
  generationId,
  accepted,
  hasModel,
}: {
  generationId: string;
  accepted: boolean;
  hasModel: boolean;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1.5 rounded border border-white/15 px-3 py-1.5 text-xs text-zinc-200 hover:bg-white/5"
      >
        <Download className="h-3.5 w-3.5" /> Экспорт ▾
      </button>
      {open && (
        <div
          className="absolute right-0 z-20 mt-1 w-48 rounded border border-white/10 bg-zinc-900 py-1 shadow-xl"
          onMouseLeave={() => setOpen(false)}
        >
          <div className="border-b border-white/5 px-3 py-1 text-[10px] text-zinc-400">
            {accepted ? "Подписанный выпуск" : "Рабочая ревизия (черновик)"}
          </div>
          {hasModel &&
            (["step", "stl", "iges", "dxf", "pdf"] as const).map((kind) => (
              <a
                key={kind}
                href={workingExportUrl(generationId, kind, accepted)}
                download
                className="flex items-center justify-between gap-1.5 px-3 py-1.5 text-xs text-zinc-200 hover:bg-white/10"
              >
                <span className="flex items-center gap-1.5">
                  <ExternalLink className="h-3 w-3 text-sky-400" />
                  {kind.toUpperCase()}
                </span>
                <span className="text-[9px] text-zinc-500">
                  {kind === "dxf" || kind === "pdf" ? "ЕСКД" : "3D"}
                </span>
              </a>
            ))}
          <a
            href={`${getApiBaseUrl()}/api/image-gen/${generationId}/model-graph/download`}
            download
            className="flex items-center gap-1.5 border-t border-white/5 px-3 py-1.5 text-xs text-zinc-300 hover:bg-white/10"
          >
            <Download className="h-3 w-3" /> Граф EMG (.emg.json)
          </a>
          <a
            href={diagnosticsPackageUrl(generationId)}
            download
            className="flex items-center gap-1.5 px-3 py-1.5 text-xs text-sky-200 hover:bg-sky-500/10"
          >
            <Download className="h-3 w-3" /> Диагностика ZIP
          </a>
        </div>
      )}
    </div>
  );
}
