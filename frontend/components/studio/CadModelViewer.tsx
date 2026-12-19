"use client";

import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { STLLoader } from "three/examples/jsm/loaders/STLLoader.js";

import type { CadTopologyBody, CadTopologyMesh } from "@/lib/studio-api";
import type { OperationBounds } from "@/lib/emg-tree";

export type CadDisplayStyle = "shaded_edges" | "shaded" | "wireframe" | "xray";
export type CadProjectionMode = "orthographic" | "perspective";

export interface CadSectionPlane {
  enabled: boolean;
  axis: "x" | "y" | "z";
  /** 0..1 position across model bounding box along axis. */
  ratio: number;
  inverted?: boolean;
}

export interface CadViewCommand {
  type:
    | "fit_model"
    | "fit_selection"
    | "zoom_in"
    | "zoom_out"
    | "view_front"
    | "view_back"
    | "view_top"
    | "view_bottom"
    | "view_left"
    | "view_right"
    | "view_iso";
  nonce: number;
}

export interface CadDraftPreview {
  kind: string;
  centerX?: number;
  centerY?: number;
  z?: number;
  diameter?: number;
  width?: number;
  height?: number;
  depth?: number;
  axis?: "z" | "radial";
  angleDeg?: number;
}

interface Props {
  url: string;
  loadingLabel: string;
  errorLabel: string;
  topologyUrl?: string;
  selectedFaceKey?: string | null;
  onFaceSelect?: (faceKey: string | null) => void;
  selectedEdgeKey?: string | null;
  onEdgeSelect?: (edgeKey: string | null) => void;
  secondaryFaceKey?: string | null;
  secondaryEdgeKey?: string | null;
  operationBounds?: Map<string, OperationBounds>;
  flaggedOperationIds?: Set<string>;
  selectedOperationId?: string | null;
  onOperationClick?: (operationId: string | null) => void;
  heightClassName?: string;
  viewCommand?: CadViewCommand;
  displayStyle?: CadDisplayStyle;
  projectionMode?: CadProjectionMode;
  sectionPlane?: CadSectionPlane;
  hiddenBodyIndices?: Set<number>;
  explodeFactor?: number;
  showDatumPlanes?: boolean;
  draftPreview?: CadDraftPreview | null;
  onBodiesLoaded?: (bodies: CadTopologyBody[]) => void;
  onTopologyLoaded?: (mesh: CadTopologyMesh) => void;
}

const BODY_PALETTE = [
  0xd4d4d8,
  0x93c5fd,
  0x86efac,
  0xfcd34d,
  0xf9a8d4,
  0xc4b5fd,
  0xfdba74,
  0x67e8f9,
];
const SELECTED_COLOR = 0x38bdf8;
const SECONDARY_COLOR = 0x34d399;
const HOVER_FACE_COLOR = 0x7dd3fc;
const HOVER_EDGE_COLOR = 0x7dd3fc;
const FLAGGED_COLOR = 0xf59e0b;
const EDGE_BASE_COLOR = 0x27272a;
const EDGE_XRAY_COLOR = 0x94a3b8;

function bodyBaseColor(bodyIndex: number): number {
  return BODY_PALETTE[Math.abs(bodyIndex) % BODY_PALETTE.length];
}

export default function CadModelViewer({
  url,
  loadingLabel,
  errorLabel,
  topologyUrl,
  selectedFaceKey,
  onFaceSelect,
  selectedEdgeKey,
  onEdgeSelect,
  secondaryFaceKey,
  secondaryEdgeKey,
  operationBounds,
  flaggedOperationIds,
  selectedOperationId,
  onOperationClick,
  heightClassName = "h-[360px] sm:h-[440px]",
  viewCommand,
  displayStyle = "shaded_edges",
  projectionMode = "perspective",
  sectionPlane,
  hiddenBodyIndices,
  explodeFactor = 0,
  showDatumPlanes = false,
  draftPreview = null,
  onBodiesLoaded,
  onTopologyLoaded,
}: Props) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const sceneRef = useRef<THREE.Scene | null>(null);
  const facesRef = useRef<Map<string, THREE.Mesh> | null>(null);
  const edgesRef = useRef<Map<string, THREE.Line> | null>(null);
  const cosmeticEdgesRef = useRef<THREE.LineSegments | null>(null);
  const mergedMeshRef = useRef<THREE.Mesh | null>(null);
  const datumGroupRef = useRef<THREE.Group | null>(null);
  const draftGroupRef = useRef<THREE.Group | null>(null);
  const bodiesMetaRef = useRef<CadTopologyBody[]>([]);
  const centerRef = useRef(new THREE.Vector3());
  const boundsGroupRef = useRef<THREE.Group | null>(null);
  const perspCameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  const orthoCameraRef = useRef<THREE.OrthographicCamera | null>(null);
  const activeCameraRef = useRef<THREE.Camera | null>(null);
  const controlsRef = useRef<OrbitControls | null>(null);
  const modelBoxRef = useRef<THREE.Box3 | null>(null);
  const modelRadiusRef = useRef<number>(1);
  const clipPlaneRef = useRef<THREE.Plane>(new THREE.Plane(new THREE.Vector3(0, 0, -1), 0));
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);

  const hoveredFaceKeyRef = useRef<string | null>(null);
  const hoveredEdgeKeyRef = useRef<string | null>(null);
  const selectedFaceKeyRef = useRef(selectedFaceKey);
  selectedFaceKeyRef.current = selectedFaceKey;
  const secondaryFaceKeyRef = useRef(secondaryFaceKey);
  secondaryFaceKeyRef.current = secondaryFaceKey;
  const selectedEdgeKeyRef = useRef(selectedEdgeKey);
  selectedEdgeKeyRef.current = selectedEdgeKey;
  const secondaryEdgeKeyRef = useRef(secondaryEdgeKey);
  secondaryEdgeKeyRef.current = secondaryEdgeKey;
  const syncFaceColorsRef = useRef<() => void>(() => {});
  const syncEdgeColorsRef = useRef<() => void>(() => {});

  const viewCommandRef = useRef(viewCommand);
  viewCommandRef.current = viewCommand;
  const projectionModeRef = useRef(projectionMode);
  projectionModeRef.current = projectionMode;
  const displayStyleRef = useRef(displayStyle);
  displayStyleRef.current = displayStyle;
  const sectionPlaneRef = useRef(sectionPlane);
  sectionPlaneRef.current = sectionPlane;
  const hiddenBodiesRef = useRef(hiddenBodyIndices);
  hiddenBodiesRef.current = hiddenBodyIndices;
  const explodeFactorRef = useRef(explodeFactor);
  explodeFactorRef.current = explodeFactor;
  const onBodiesLoadedRef = useRef(onBodiesLoaded);
  onBodiesLoadedRef.current = onBodiesLoaded;
  const onTopologyLoadedRef = useRef(onTopologyLoaded);
  onTopologyLoadedRef.current = onTopologyLoaded;
  const onFaceSelectRef = useRef(onFaceSelect);
  onFaceSelectRef.current = onFaceSelect;
  const onEdgeSelectRef = useRef(onEdgeSelect);
  onEdgeSelectRef.current = onEdgeSelect;

  const hitBoxesRef = useRef<Map<string, THREE.Box3>>(new Map());
  const overlayRef = useRef({
    operationBounds,
    flaggedOperationIds,
    selectedOperationId,
    onOperationClick,
  });
  overlayRef.current = {
    operationBounds,
    flaggedOperationIds,
    selectedOperationId,
    onOperationClick,
  };

  const getActiveCamera = (): THREE.PerspectiveCamera | THREE.OrthographicCamera | null => {
    if (projectionModeRef.current === "orthographic" && orthoCameraRef.current) {
      return orthoCameraRef.current;
    }
    return perspCameraRef.current;
  };

  const syncOrthoFrustum = (width: number, height: number, distance: number) => {
    const ortho = orthoCameraRef.current;
    const persp = perspCameraRef.current;
    if (!ortho || !persp) return;
    const aspect = Math.max(0.01, width / Math.max(1, height));
    const halfH = Math.max(
      0.5,
      distance * Math.tan(THREE.MathUtils.degToRad(persp.fov / 2)),
    );
    ortho.left = -halfH * aspect;
    ortho.right = halfH * aspect;
    ortho.top = halfH;
    ortho.bottom = -halfH;
    ortho.updateProjectionMatrix();
  };

  const applyViewCommand = (command: CadViewCommand | undefined) => {
    if (!command) return;
    const persp = perspCameraRef.current;
    const ortho = orthoCameraRef.current;
    const controls = controlsRef.current;
    const host = hostRef.current;
    if (!persp || !ortho || !controls || !host) return;
    const active = getActiveCamera();
    if (!active) return;

    if (command.type === "zoom_in" || command.type === "zoom_out") {
      const factor = command.type === "zoom_in" ? 0.75 : 4 / 3;
      if (active instanceof THREE.OrthographicCamera) {
        active.zoom = Math.max(0.05, Math.min(200, active.zoom / factor));
        active.updateProjectionMatrix();
      } else {
        const offset = active.position.clone().sub(controls.target);
        active.position.copy(controls.target).addScaledVector(offset, factor);
      }
      controls.update();
      return;
    }

    const selectedId = overlayRef.current.selectedOperationId;
    const targetBox =
      command.type === "fit_selection" && selectedId
        ? hitBoxesRef.current.get(selectedId)
        : modelBoxRef.current;
    if (!targetBox || targetBox.isEmpty()) return;

    const center = targetBox.getCenter(new THREE.Vector3());
    const size = targetBox.getSize(new THREE.Vector3());
    const radius = Math.max(size.length() / 2, 0.001);

    const viewDirMap: Record<string, [number, number, number]> = {
      view_front: [0, -1, 0],
      view_back: [0, 1, 0],
      view_right: [1, 0, 0],
      view_left: [-1, 0, 0],
      view_top: [0, -0.001, 1],
      view_bottom: [0, -0.001, -1],
      view_iso: [1.2, -1.4, 1.05],
    };

    let direction: THREE.Vector3;
    const preset = viewDirMap[command.type];
    if (preset) {
      direction = new THREE.Vector3(...preset).normalize();
    } else {
      direction = active.position.clone().sub(controls.target).normalize();
      if (direction.lengthSq() === 0) direction.set(1, -1, 0.75).normalize();
    }

    const verticalFov = THREE.MathUtils.degToRad(persp.fov);
    const horizontalFov = 2 * Math.atan(Math.tan(verticalFov / 2) * persp.aspect);
    const limitingFov = Math.max(0.01, Math.min(verticalFov, horizontalFov));
    const distance = (radius / Math.sin(limitingFov / 2)) * 1.18;

    controls.target.copy(center);
    persp.position.copy(center).addScaledVector(direction, distance);
    ortho.position.copy(center).addScaledVector(direction, distance);
    ortho.zoom = 1;
    syncOrthoFrustum(host.clientWidth, host.clientHeight, distance);
    persp.updateProjectionMatrix();
    controls.update();
  };

  const syncMaterialStyles = () => {
    const style = displayStyleRef.current;
    const sec = sectionPlaneRef.current;
    const hidden = hiddenBodiesRef.current;
    const explode = explodeFactorRef.current;
    const renderer = rendererRef.current;

    const clipPlanes: THREE.Plane[] = [];
    if (sec?.enabled && modelBoxRef.current) {
      const box = modelBoxRef.current;
      const axis = sec.axis;
      const minVal = box.min[axis];
      const maxVal = box.max[axis];
      const pos = minVal + (maxVal - minVal) * Math.max(0, Math.min(1, sec.ratio));
      const sign = sec.inverted ? 1 : -1;
      const normal = new THREE.Vector3(
        axis === "x" ? sign : 0,
        axis === "y" ? sign : 0,
        axis === "z" ? sign : 0,
      );
      clipPlaneRef.current.setFromNormalAndCoplanarPoint(
        normal,
        new THREE.Vector3(
          axis === "x" ? pos : 0,
          axis === "y" ? pos : 0,
          axis === "z" ? pos : 0,
        ),
      );
      clipPlanes.push(clipPlaneRef.current);
    }
    if (renderer) {
      renderer.localClippingEnabled = clipPlanes.length > 0;
    }

    // Compute per-body explode translation vector (from assembly centroid to body centroid).
    const bodies = bodiesMetaRef.current;
    const bodyOffsets = new Map<number, THREE.Vector3>();
    if (bodies.length > 1 && explode > 0) {
      const assemblyCenter = new THREE.Vector3();
      bodies.forEach((b) => {
        assemblyCenter.x += b.centroid[0];
        assemblyCenter.y += b.centroid[1];
        assemblyCenter.z += b.centroid[2];
      });
      assemblyCenter.divideScalar(bodies.length);
      const spread = modelRadiusRef.current * 0.9 * explode;
      bodies.forEach((b, idx) => {
        const dir = new THREE.Vector3(
          b.centroid[0] - assemblyCenter.x,
          b.centroid[1] - assemblyCenter.y,
          b.centroid[2] - assemblyCenter.z,
        );
        if (dir.lengthSq() < 1e-4) {
          dir.set(0, idx % 2 === 0 ? 1 : -1, idx * 0.4);
        }
        dir.normalize().multiplyScalar(spread);
        bodyOffsets.set(b.body_index, dir);
      });
    }

    const applySurfaceStyle = (mesh: THREE.Mesh, bodyIndex: number) => {
      const mat = mesh.material as THREE.MeshStandardMaterial;
      mat.wireframe = style === "wireframe";
      mat.transparent = style === "xray";
      mat.opacity = style === "xray" ? 0.34 : 1.0;
      mat.depthWrite = style !== "xray";
      mat.clippingPlanes = clipPlanes;
      mat.needsUpdate = true;
      const isHidden = hidden?.has(bodyIndex) ?? false;
      mesh.visible = !isHidden;
      const offset = bodyOffsets.get(bodyIndex);
      if (offset) {
        mesh.position.copy(offset);
      } else {
        mesh.position.set(0, 0, 0);
      }
    };

    if (facesRef.current && facesRef.current.size > 0) {
      facesRef.current.forEach((mesh) => {
        const bIdx = Number(mesh.userData.bodyIndex ?? 0);
        applySurfaceStyle(mesh, bIdx);
      });
      if (mergedMeshRef.current) mergedMeshRef.current.visible = false;
    } else if (mergedMeshRef.current) {
      applySurfaceStyle(mergedMeshRef.current, 0);
    }

    const showEdges = style === "shaded_edges" || style === "xray" || style === "wireframe";
    if (edgesRef.current && edgesRef.current.size > 0) {
      edgesRef.current.forEach((line, key) => {
        const bIdx = Number(line.userData.bodyIndex ?? 0);
        const isHidden = hidden?.has(bIdx) ?? false;
        line.visible = !isHidden && showEdges;
        const mat = line.material as THREE.LineBasicMaterial;
        mat.clippingPlanes = clipPlanes;
        if (
          key !== selectedEdgeKeyRef.current &&
          key !== secondaryEdgeKeyRef.current &&
          key !== hoveredEdgeKeyRef.current
        ) {
          mat.color.set(style === "xray" ? EDGE_XRAY_COLOR : EDGE_BASE_COLOR);
          mat.opacity = style === "xray" ? 0.85 : 0.72;
        }
        const offset = bodyOffsets.get(bIdx);
        if (offset) line.position.copy(offset);
        else line.position.set(0, 0, 0);
      });
      if (cosmeticEdgesRef.current) cosmeticEdgesRef.current.visible = false;
    } else if (cosmeticEdgesRef.current) {
      cosmeticEdgesRef.current.visible = showEdges;
      const mat = cosmeticEdgesRef.current.material as THREE.LineBasicMaterial;
      mat.clippingPlanes = clipPlanes;
    }
  };

  const syncFaceColors = () => {
    const faces = facesRef.current;
    if (!faces) return;
    const selected = selectedFaceKeyRef.current;
    const secondary = secondaryFaceKeyRef.current;
    const hovered = hoveredFaceKeyRef.current;
    faces.forEach((mesh, key) => {
      const material = mesh.material as THREE.MeshStandardMaterial;
      const bIdx = Number(mesh.userData.bodyIndex ?? 0);
      if (key === selected) {
        material.color.set(SELECTED_COLOR);
      } else if (key === secondary) {
        material.color.set(SECONDARY_COLOR);
      } else if (key === hovered) {
        material.color.set(HOVER_FACE_COLOR);
      } else {
        material.color.set(bodyBaseColor(bIdx));
      }
    });
  };
  syncFaceColorsRef.current = syncFaceColors;

  const syncEdgeColors = () => {
    const edgeLines = edgesRef.current;
    if (!edgeLines) return;
    const selected = selectedEdgeKeyRef.current;
    const secondary = secondaryEdgeKeyRef.current;
    const hovered = hoveredEdgeKeyRef.current;
    const style = displayStyleRef.current;
    const baseColor = style === "xray" ? EDGE_XRAY_COLOR : EDGE_BASE_COLOR;
    edgeLines.forEach((line, key) => {
      const material = line.material as THREE.LineBasicMaterial;
      if (key === selected) {
        material.color.set(SELECTED_COLOR);
        material.opacity = 1;
      } else if (key === secondary) {
        material.color.set(SECONDARY_COLOR);
        material.opacity = 1;
      } else if (key === hovered) {
        material.color.set(HOVER_EDGE_COLOR);
        material.opacity = 1;
      } else {
        material.color.set(baseColor);
        material.opacity = style === "xray" ? 0.85 : 0.72;
      }
    });
  };
  syncEdgeColorsRef.current = syncEdgeColors;

  const syncDraftPreview = () => {
    const group = draftGroupRef.current;
    if (!group) return;
    while (group.children.length) {
      const child = group.children[group.children.length - 1];
      group.remove(child);
      child.traverse((obj) => {
        if (
          obj instanceof THREE.Mesh ||
          obj instanceof THREE.LineSegments ||
          obj instanceof THREE.Line
        ) {
          obj.geometry.dispose();
          const materials = Array.isArray(obj.material)
            ? obj.material
            : [obj.material];
          materials.forEach((material) => material.dispose());
        }
      });
    }
    if (!draftPreview || state !== "ready") return;

    const diameter =
      draftPreview.diameter && draftPreview.diameter > 0
        ? draftPreview.diameter
        : 10;
    const width =
      draftPreview.width && draftPreview.width > 0 ? draftPreview.width : 20;
    const height =
      draftPreview.height && draftPreview.height > 0 ? draftPreview.height : 20;
    const depth =
      draftPreview.depth && draftPreview.depth > 0 ? draftPreview.depth : 10;
    const cx = draftPreview.centerX ?? 0;
    const cy = draftPreview.centerY ?? 0;
    const cz = draftPreview.z ?? 0;

    const isCylinderKind =
      draftPreview.kind === "hole" ||
      draftPreview.kind === "boss" ||
      draftPreview.kind === "revolve" ||
      draftPreview.kind === "groove";
    const useCylinder =
      isCylinderKind ||
      (draftPreview.diameter != null && draftPreview.width == null);

    const geometry: THREE.BufferGeometry = useCylinder
      ? new THREE.CylinderGeometry(diameter / 2, diameter / 2, depth, 32)
      : new THREE.BoxGeometry(width, height, depth);

    const ghostMaterial = new THREE.MeshBasicMaterial({
      color: 0x38bdf8,
      transparent: true,
      opacity: 0.28,
      depthWrite: false,
    });
    const wireMaterial = new THREE.LineBasicMaterial({
      color: 0x7dd3fc,
      transparent: true,
      opacity: 0.85,
    });
    const ghostMesh = new THREE.Mesh(geometry, ghostMaterial);
    const ghostWire = new THREE.LineSegments(
      new THREE.EdgesGeometry(geometry),
      wireMaterial,
    );
    ghostMesh.add(ghostWire);

    const center = centerRef.current;
    ghostMesh.position.set(cx - center.x, cy - center.y, cz - center.z);
    if (useCylinder) {
      if (draftPreview.axis === "radial") {
        const rad = THREE.MathUtils.degToRad(draftPreview.angleDeg ?? 0);
        ghostMesh.quaternion.setFromUnitVectors(
          new THREE.Vector3(0, 1, 0),
          new THREE.Vector3(Math.cos(rad), Math.sin(rad), 0),
        );
      } else {
        ghostMesh.rotation.x = Math.PI / 2;
      }
    }
    group.add(ghostMesh);
  };

  const syncBoundsOverlay = () => {
    const group = boundsGroupRef.current;
    if (!group) return;
    while (group.children.length) {
      const child = group.children[group.children.length - 1];
      group.remove(child);
      if (child instanceof THREE.LineSegments) {
        child.geometry.dispose();
        (child.material as THREE.Material).dispose();
      }
    }
    const {
      operationBounds: bounds,
      flaggedOperationIds: flagged,
      selectedOperationId: selected,
    } = overlayRef.current;
    const boxes = new Map<string, THREE.Box3>();
    const center = centerRef.current;
    bounds?.forEach((box, id) => {
      const box3 = new THREE.Box3(
        new THREE.Vector3(box.x_min - center.x, box.y_min - center.y, box.z_min - center.z),
        new THREE.Vector3(box.x_max - center.x, box.y_max - center.y, box.z_max - center.z),
      );
      boxes.set(id, box3);
      const isSelected = id === selected;
      const isFlagged = flagged?.has(id) ?? false;
      if (!isSelected && !isFlagged) return;
      const helper = new THREE.Box3Helper(
        box3,
        new THREE.Color(isSelected ? SELECTED_COLOR : FLAGGED_COLOR),
      );
      const material = helper.material as THREE.LineBasicMaterial;
      material.transparent = true;
      material.opacity = isSelected ? 0.95 : 0.55;
      group.add(helper);
    });
    hitBoxesRef.current = boxes;
  };

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    setState("loading");
    hoveredFaceKeyRef.current = null;
    hoveredEdgeKeyRef.current = null;
    facesRef.current = null;
    edgesRef.current = null;
    cosmeticEdgesRef.current = null;
    mergedMeshRef.current = null;
    bodiesMetaRef.current = [];
    centerRef.current.set(0, 0, 0);
    hitBoxesRef.current = new Map();

    let frame = 0;
    let disposed = false;
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x14161a);
    sceneRef.current = scene;

    const persp = new THREE.PerspectiveCamera(36, 1, 0.01, 100000);
    persp.up.set(0, 0, 1);
    perspCameraRef.current = persp;

    const ortho = new THREE.OrthographicCamera(-50, 50, 50, -50, -100000, 100000);
    ortho.up.set(0, 0, 1);
    orthoCameraRef.current = ortho;

    activeCameraRef.current =
      projectionModeRef.current === "orthographic" ? ortho : persp;

    const renderer = new THREE.WebGLRenderer({
      antialias: true,
      powerPreference: "high-performance",
      preserveDrawingBuffer: true,
    });
    rendererRef.current = renderer;
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.shadowMap.enabled = true;
    renderer.domElement.dataset.testid = "cad-3d-canvas";
    renderer.domElement.style.width = "100%";
    renderer.domElement.style.height = "100%";
    renderer.domElement.style.display = "block";
    renderer.domElement.style.cursor = "grab";
    host.appendChild(renderer.domElement);

    const controls = new OrbitControls(activeCameraRef.current, renderer.domElement);
    controlsRef.current = controls;
    controls.enableDamping = true;
    controls.dampingFactor = 0.08;
    controls.screenSpacePanning = true;

    scene.add(new THREE.HemisphereLight(0xf8fafc, 0x27272a, 2.3));
    const key = new THREE.DirectionalLight(0xffffff, 2.8);
    key.position.set(4, -3, 6);
    key.castShadow = true;
    scene.add(key);
    const fill = new THREE.DirectionalLight(0xdbeafe, 1.3);
    fill.position.set(-4, 3, 2);
    scene.add(fill);
    const rim = new THREE.DirectionalLight(0xfef3c7, 0.8);
    rim.position.set(0, 5, -4);
    scene.add(rim);

    const resize = () => {
      const width = Math.max(1, host.clientWidth);
      const height = Math.max(1, host.clientHeight);
      renderer.setSize(width, height, false);
      persp.aspect = width / height;
      persp.updateProjectionMatrix();
      const dist = Math.max(
        1,
        persp.position.distanceTo(controls.target) || modelRadiusRef.current * 3,
      );
      syncOrthoFrustum(width, height, dist);
    };
    const observer = new ResizeObserver(resize);
    observer.observe(host);
    resize();

    const boundsGroup = new THREE.Group();
    scene.add(boundsGroup);
    boundsGroupRef.current = boundsGroup;

    const datumGroup = new THREE.Group();
    datumGroup.visible = false;
    scene.add(datumGroup);
    datumGroupRef.current = datumGroup;

    const draftGroup = new THREE.Group();
    scene.add(draftGroup);
    draftGroupRef.current = draftGroup;

    const raycaster = new THREE.Raycaster();
    const pointer = new THREE.Vector2();
    let pointerDown: { x: number; y: number; button: number } | null = null;
    let hoverRafId = 0;
    let hoverClientX = 0;
    let hoverClientY = 0;

    const onPointerDown = (event: PointerEvent) => {
      pointerDown = { x: event.clientX, y: event.clientY, button: event.button };
    };
    renderer.domElement.addEventListener("pointerdown", onPointerDown);

    const onPointerMove = (event: PointerEvent) => {
      if (event.buttons !== 0) return;
      hoverClientX = event.clientX;
      hoverClientY = event.clientY;
      if (hoverRafId !== 0) return;
      hoverRafId = window.requestAnimationFrame(() => {
        hoverRafId = 0;
        if (disposed) return;
        const cam = activeCameraRef.current;
        if (!cam) return;
        const rect = renderer.domElement.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        pointer.x = ((hoverClientX - rect.left) / rect.width) * 2 - 1;
        pointer.y = -((hoverClientY - rect.top) / rect.height) * 2 + 1;
        raycaster.setFromCamera(pointer, cam);

        let nextEdgeKey: string | null = null;
        if (onEdgeSelectRef.current && edgesRef.current) {
          const edgeTargets = Array.from(edgesRef.current.values()).filter(
            (l) => l.visible,
          );
          if (edgeTargets.length) {
            const edgeHit = raycaster.intersectObjects(edgeTargets, false)[0];
            if (edgeHit) {
              nextEdgeKey =
                ((edgeHit.object as THREE.Line).userData.edgeKey as string) ??
                null;
            }
          }
        }

        let nextFaceKey: string | null = null;
        if (onFaceSelectRef.current && facesRef.current) {
          const faceTargets = Array.from(facesRef.current.values()).filter(
            (m) => m.visible,
          );
          if (faceTargets.length) {
            const faceHit = raycaster.intersectObjects(faceTargets, false)[0];
            if (faceHit) {
              nextFaceKey =
                ((faceHit.object as THREE.Mesh).userData.faceKey as string) ??
                null;
            }
          }
        }

        if (hoveredEdgeKeyRef.current !== nextEdgeKey) {
          hoveredEdgeKeyRef.current = nextEdgeKey;
          syncEdgeColorsRef.current();
        }
        if (hoveredFaceKeyRef.current !== nextFaceKey) {
          hoveredFaceKeyRef.current = nextFaceKey;
          syncFaceColorsRef.current();
        }
        renderer.domElement.style.cursor =
          nextEdgeKey || nextFaceKey ? "pointer" : "grab";
      });
    };
    renderer.domElement.addEventListener("pointermove", onPointerMove);

    const onPointerLeave = () => {
      if (hoverRafId !== 0) {
        window.cancelAnimationFrame(hoverRafId);
        hoverRafId = 0;
      }
      hoveredEdgeKeyRef.current = null;
      hoveredFaceKeyRef.current = null;
      syncEdgeColorsRef.current();
      syncFaceColorsRef.current();
      renderer.domElement.style.cursor = "grab";
    };
    renderer.domElement.addEventListener("pointerleave", onPointerLeave);

    const onClick = (event: MouseEvent) => {
      const down = pointerDown;
      pointerDown = null;
      if (
        down &&
        (down.button !== 0 ||
          Math.hypot(event.clientX - down.x, event.clientY - down.y) > 4)
      ) {
        return;
      }
      const { onOperationClick: opClick } = overlayRef.current;
      const faceSelect = onFaceSelectRef.current;
      const edgeSelect = onEdgeSelectRef.current;
      if (!faceSelect && !opClick && !edgeSelect) return;
      const cam = activeCameraRef.current;
      if (!cam) return;
      const rect = renderer.domElement.getBoundingClientRect();
      pointer.x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
      pointer.y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
      raycaster.setFromCamera(pointer, cam);

      if (edgeSelect) {
        const edgeTargets = edgesRef.current
          ? Array.from(edgesRef.current.values()).filter((l) => l.visible)
          : [];
        const edgeHit = edgeTargets.length
          ? raycaster.intersectObjects(edgeTargets, false)[0]
          : undefined;
        edgeSelect(
          edgeHit
            ? ((edgeHit.object as THREE.Line).userData.edgeKey as string)
            : null,
        );
      }
      const targets: THREE.Object3D[] = facesRef.current
        ? Array.from(facesRef.current.values()).filter((m) => m.visible)
        : mergedMeshRef.current && mergedMeshRef.current.visible
          ? [mergedMeshRef.current]
          : [];
      const hit = raycaster.intersectObjects(targets, false)[0];
      if (faceSelect) {
        const hitKey =
          hit && facesRef.current
            ? ((hit.object as THREE.Mesh).userData.faceKey as string)
            : null;
        faceSelect(hitKey);
      }
      if (opClick) {
        let bestId: string | null = null;
        let bestVolume = Infinity;
        if (hit) {
          hitBoxesRef.current.forEach((box3, id) => {
            if (!box3.containsPoint(hit.point)) return;
            const size = box3.getSize(new THREE.Vector3());
            const volume = size.x * size.y * size.z;
            if (volume < bestVolume) {
              bestVolume = volume;
              bestId = id;
            }
          });
        }
        opClick(bestId);
      }
    };
    renderer.domElement.addEventListener("click", onClick);

    const initViewportFrame = (bounds: THREE.Box3) => {
      const center = bounds.getCenter(new THREE.Vector3());
      centerRef.current.copy(center);
      modelBoxRef.current = new THREE.Box3(
        bounds.min.clone().sub(center),
        bounds.max.clone().sub(center),
      );
      const size = bounds.getSize(new THREE.Vector3());
      const radius = Math.max(size.length() / 2, 0.001);
      modelRadiusRef.current = radius;
      raycaster.params.Line = { threshold: radius * 0.012 };

      const grid = new THREE.GridHelper(radius * 4, 24, 0x3f3f46, 0x22252b);
      grid.rotation.x = Math.PI / 2;
      grid.position.z = -size.z / 2 - radius * 0.01;
      scene.add(grid);

      const planeSize = radius * 2.2;
      const makeDatum = (color: number, rotX: number, rotY: number) => {
        const m = new THREE.Mesh(
          new THREE.PlaneGeometry(planeSize, planeSize),
          new THREE.MeshBasicMaterial({
            color,
            transparent: true,
            opacity: 0.08,
            side: THREE.DoubleSide,
            depthWrite: false,
          }),
        );
        m.rotation.set(rotX, rotY, 0);
        return m;
      };
      datumGroup.add(makeDatum(0x38bdf8, 0, 0)); // XY
      datumGroup.add(makeDatum(0x4ade80, Math.PI / 2, 0)); // XZ
      datumGroup.add(makeDatum(0xf87171, 0, Math.PI / 2)); // YZ

      persp.near = radius / 100;
      persp.far = radius * 100;
      const initPos = new THREE.Vector3(radius * 1.8, -radius * 2.1, radius * 1.55);
      persp.position.copy(initPos);
      ortho.position.copy(initPos);
      persp.updateProjectionMatrix();
      syncOrthoFrustum(host.clientWidth, host.clientHeight, initPos.length());
      controls.target.set(0, 0, 0);
      controls.update();
      return center;
    };

    const mountTopologyMesh = (
      mesh: CadTopologyMesh,
      center: THREE.Vector3,
      mergedMesh: THREE.Mesh | null,
      cosmeticEdges: THREE.LineSegments | null,
    ): boolean => {
      if (disposed || !mesh || !Array.isArray(mesh.faces) || mesh.faces.length === 0) {
        return false;
      }
      if (Array.isArray(mesh.bodies)) {
        bodiesMetaRef.current = mesh.bodies;
        onBodiesLoadedRef.current?.(mesh.bodies);
      }
      onTopologyLoadedRef.current?.(mesh);
      const faces = new Map<string, THREE.Mesh>();
      for (const face of mesh.faces) {
        if (!face.vertices?.length || !face.triangles?.length) continue;
        const bIdx = Number(face.body_index ?? 0);
        const positions = new Float32Array(face.vertices.length * 3);
        face.vertices.forEach(([x, y, z], i) => {
          positions[i * 3] = x - center.x;
          positions[i * 3 + 1] = y - center.y;
          positions[i * 3 + 2] = z - center.z;
        });
        const faceGeometry = new THREE.BufferGeometry();
        faceGeometry.setAttribute(
          "position",
          new THREE.BufferAttribute(positions, 3),
        );
        faceGeometry.setIndex(face.triangles.flat());
        faceGeometry.computeVertexNormals();
        const faceMesh = new THREE.Mesh(
          faceGeometry,
          new THREE.MeshStandardMaterial({
            color: bodyBaseColor(bIdx),
            metalness: 0.22,
            roughness: 0.48,
            side: THREE.DoubleSide,
          }),
        );
        faceMesh.userData.faceKey = face.key;
        faceMesh.userData.bodyIndex = bIdx;
        faceMesh.castShadow = true;
        faceMesh.receiveShadow = true;
        faceMesh.visible = false;
        scene.add(faceMesh);
        faces.set(face.key, faceMesh);
      }

      const edgeLines = new Map<string, THREE.Line>();
      for (const edgeItem of mesh.edges ?? []) {
        if (!edgeItem.polyline || edgeItem.polyline.length < 2) continue;
        const bIdx = Number(edgeItem.body_index ?? 0);
        const positions = new Float32Array(edgeItem.polyline.length * 3);
        edgeItem.polyline.forEach(([x, y, z], i) => {
          positions[i * 3] = x - center.x;
          positions[i * 3 + 1] = y - center.y;
          positions[i * 3 + 2] = z - center.z;
        });
        const edgeGeometry = new THREE.BufferGeometry();
        edgeGeometry.setAttribute(
          "position",
          new THREE.BufferAttribute(positions, 3),
        );
        const edgeLine = new THREE.Line(
          edgeGeometry,
          new THREE.LineBasicMaterial({
            color: EDGE_BASE_COLOR,
            transparent: true,
            opacity: 0.72,
          }),
        );
        edgeLine.userData.edgeKey = edgeItem.key;
        edgeLine.userData.bodyIndex = bIdx;
        scene.add(edgeLine);
        edgeLines.set(edgeItem.key, edgeLine);
      }
      if (!disposed && edgeLines.size > 0) {
        if (cosmeticEdges) cosmeticEdges.visible = false;
        edgesRef.current = edgeLines;
      }
      if (disposed || faces.size === 0) return false;
      if (mergedMesh) mergedMesh.visible = false;
      faces.forEach((faceMesh) => {
        faceMesh.visible = true;
      });
      facesRef.current = faces;
      syncMaterialStyles();
      syncFaceColorsRef.current();
      syncEdgeColorsRef.current();
      renderer.domElement.dataset.topologyReady = "true";
      return true;
    };

    const loadTopologyOnlyFallback = () => {
      if (!topologyUrl || disposed) {
        if (!disposed) setState("error");
        return;
      }
      fetch(topologyUrl, { credentials: "include" })
        .then((res) => (res.ok ? (res.json() as Promise<CadTopologyMesh>) : null))
        .then((mesh) => {
          if (disposed || !mesh || !Array.isArray(mesh.faces) || mesh.faces.length === 0) {
            if (!disposed) setState("error");
            return;
          }
          const bounds = new THREE.Box3();
          const pt = new THREE.Vector3();
          for (const face of mesh.faces) {
            for (const [x, y, z] of face.vertices ?? []) {
              pt.set(x, y, z);
              bounds.expandByPoint(pt);
            }
          }
          if (bounds.isEmpty()) {
            if (!disposed) setState("error");
            return;
          }
          const center = initViewportFrame(bounds);
          const ok = mountTopologyMesh(mesh, center, null, null);
          if (!ok) {
            if (!disposed) setState("error");
            return;
          }
          setState("ready");
          syncBoundsOverlay();
          applyViewCommand(viewCommandRef.current);
        })
        .catch(() => {
          if (!disposed) setState("error");
        });
    };

    new STLLoader().load(
      url,
      (geometry) => {
        if (disposed) {
          geometry.dispose();
          return;
        }
        geometry.computeVertexNormals();
        geometry.computeBoundingBox();
        const bounds = geometry.boundingBox;
        if (!bounds) {
          loadTopologyOnlyFallback();
          return;
        }
        const center = initViewportFrame(bounds);

        const edges = new THREE.LineSegments(
          new THREE.EdgesGeometry(geometry, 25),
          new THREE.LineBasicMaterial({
            color: EDGE_BASE_COLOR,
            transparent: true,
            opacity: 0.72,
          }),
        );
        edges.position.set(-center.x, -center.y, -center.z);
        scene.add(edges);
        cosmeticEdgesRef.current = edges;

        const mergedMaterial = new THREE.MeshStandardMaterial({
          color: bodyBaseColor(0),
          metalness: 0.22,
          roughness: 0.48,
          side: THREE.DoubleSide,
        });
        const mergedGeometry = geometry.clone();
        mergedGeometry.translate(-center.x, -center.y, -center.z);
        const mergedMesh = new THREE.Mesh(mergedGeometry, mergedMaterial);
        mergedMesh.castShadow = true;
        mergedMesh.receiveShadow = true;
        scene.add(mergedMesh);
        mergedMeshRef.current = mergedMesh;

        setState("ready");
        syncBoundsOverlay();
        syncMaterialStyles();
        applyViewCommand(viewCommandRef.current);

        if (!topologyUrl) return;
        fetch(topologyUrl, { credentials: "include" })
          .then((res) =>
            res.ok ? (res.json() as Promise<CadTopologyMesh>) : null,
          )
          .then((mesh) => {
            if (mesh) mountTopologyMesh(mesh, center, mergedMesh, edges);
          })
          .catch(() => {
            // Topology is best-effort; merged STL remains visible.
          });
      },
      undefined,
      () => loadTopologyOnlyFallback(),
    );

    const animate = () => {
      controls.update();
      const cam = activeCameraRef.current ?? persp;
      renderer.render(scene, cam);
      frame = window.requestAnimationFrame(animate);
    };
    animate();

    return () => {
      disposed = true;
      window.cancelAnimationFrame(frame);
      if (hoverRafId !== 0) {
        window.cancelAnimationFrame(hoverRafId);
        hoverRafId = 0;
      }
      observer.disconnect();
      renderer.domElement.removeEventListener("pointerdown", onPointerDown);
      renderer.domElement.removeEventListener("pointermove", onPointerMove);
      renderer.domElement.removeEventListener("pointerleave", onPointerLeave);
      renderer.domElement.removeEventListener("click", onClick);
      controls.dispose();
      scene.traverse((object) => {
        if (
          object instanceof THREE.Mesh ||
          object instanceof THREE.LineSegments ||
          object instanceof THREE.Line
        ) {
          object.geometry.dispose();
          const materials = Array.isArray(object.material)
            ? object.material
            : [object.material];
          materials.forEach((material) => material.dispose());
        }
      });
      renderer.dispose();
      renderer.domElement.remove();
      hoveredFaceKeyRef.current = null;
      hoveredEdgeKeyRef.current = null;
      boundsGroupRef.current = null;
      datumGroupRef.current = null;
      draftGroupRef.current = null;
      sceneRef.current = null;
      perspCameraRef.current = null;
      orthoCameraRef.current = null;
      activeCameraRef.current = null;
      controlsRef.current = null;
      modelBoxRef.current = null;
      rendererRef.current = null;
    };
  }, [url, topologyUrl]);

  // Switch between Orthographic and Perspective cameras smoothly without reloading.
  useEffect(() => {
    const persp = perspCameraRef.current;
    const ortho = orthoCameraRef.current;
    const controls = controlsRef.current;
    const host = hostRef.current;
    if (!persp || !ortho || !controls || !host) return;
    const prev = activeCameraRef.current;
    const next = projectionMode === "orthographic" ? ortho : persp;
    if (prev && prev !== next) {
      next.position.copy(prev.position);
      next.quaternion.copy(prev.quaternion);
      const dist = Math.max(1, prev.position.distanceTo(controls.target));
      if (next instanceof THREE.OrthographicCamera) {
        next.zoom = 1;
        syncOrthoFrustum(host.clientWidth, host.clientHeight, dist);
      } else {
        persp.updateProjectionMatrix();
      }
      activeCameraRef.current = next;
      controls.object = next;
      controls.update();
    }
  }, [projectionMode]);

  useEffect(() => {
    if (datumGroupRef.current) {
      datumGroupRef.current.visible = Boolean(showDatumPlanes);
    }
  }, [showDatumPlanes]);

  useEffect(() => {
    applyViewCommand(viewCommand);
  }, [viewCommand]);

  useEffect(() => {
    syncMaterialStyles();
  }, [displayStyle, sectionPlane, hiddenBodyIndices, explodeFactor, selectedEdgeKey, secondaryEdgeKey]);

  useEffect(() => {
    syncFaceColors();
  }, [selectedFaceKey, secondaryFaceKey]);

  useEffect(() => {
    syncEdgeColors();
  }, [selectedEdgeKey, secondaryEdgeKey, displayStyle]);

  useEffect(() => {
    syncDraftPreview();
  }, [draftPreview, state]);

  useEffect(() => {
    syncBoundsOverlay();
  }, [operationBounds, flaggedOperationIds, selectedOperationId]);

  return (
    <div
      ref={hostRef}
      className={`relative w-full overflow-hidden bg-[#14161a] ${heightClassName}`}
    >
      {state !== "ready" && (
        <div
          className={`pointer-events-none absolute inset-0 z-10 grid place-items-center text-sm ${state === "error" ? "text-red-400" : "text-zinc-400"}`}
        >
          {state === "error" ? errorLabel : loadingLabel}
        </div>
      )}
    </div>
  );
}
