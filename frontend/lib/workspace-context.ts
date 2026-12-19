"use client";

export type ActiveTabularSurface = {
  id: string;
  kind: "spec_table" | "sheet";
  title?: string;
  sheet_id?: string;
  write_policy: "approval" | "scratch";
};

export type ActiveCadContext = {
  generation_id: string;
  mode: "3d" | "sketch" | "2d_flat" | "2d_full";
  title?: string;
  revision?: number | null;
  has_model?: boolean;
  selected_operation_id?: string | null;
  selected_operation_kind?: string | null;
  selected_face_key?: string | null;
  selected_edge_key?: string | null;
  selected_entity_ids?: string[];
  entity_count?: number;
  blocker_count?: number;
  assumption_count?: number;
  unresolved_count?: number;
};

let activeSurface: ActiveTabularSurface | null = null;
let activeCad: ActiveCadContext | null = null;

export function setActiveTabularSurface(surface: ActiveTabularSurface | null) {
  activeSurface = surface;
  if (typeof window !== "undefined") {
    window.dispatchEvent(
      new CustomEvent("workspace-active-surface-changed", {
        detail: { surface },
      }),
    );
  }
}

export function getActiveTabularSurface(): ActiveTabularSurface | null {
  return activeSurface;
}

export function setActiveCadContext(ctx: ActiveCadContext | null) {
  activeCad = ctx;
  if (typeof window !== "undefined") {
    window.dispatchEvent(
      new CustomEvent("workspace-active-cad-changed", {
        detail: { cad: ctx },
      }),
    );
  }
}

export function getActiveCadContext(): ActiveCadContext | null {
  return activeCad;
}

export function getActiveWorkspaceContext():
  | {
      active_tabular_surface?: ActiveTabularSurface;
      active_cad_context?: ActiveCadContext;
    }
  | undefined {
  if (!activeSurface && !activeCad) return undefined;
  return {
    ...(activeSurface ? { active_tabular_surface: activeSurface } : {}),
    ...(activeCad ? { active_cad_context: activeCad } : {}),
  };
}
