import { describe, expect, it, vi } from "vitest";
import {
  getActiveCadContext,
  getActiveWorkspaceContext,
  setActiveCadContext,
  setActiveTabularSurface,
} from "@/lib/workspace-context";
import {
  getCadCommands,
  setCadCommands,
  subscribeCadCommands,
} from "@/lib/cad-command-bus";
import { pickNearestEntity } from "@/components/cad/FlatCadEditor";
import type { IrEntity } from "@/lib/studio-api";

describe("CAD UX, command bus, and workspace context", () => {
  it("tracks active_cad_context alongside tabular surface in workspace context", () => {
    setActiveTabularSurface(null);
    setActiveCadContext(null);
    expect(getActiveWorkspaceContext()).toBeUndefined();

    setActiveCadContext({
      generation_id: "gen-123",
      mode: "3d",
      title: "Кронштейн",
      revision: 2,
      selected_operation_id: "operation:1",
    });
    expect(getActiveCadContext()?.generation_id).toBe("gen-123");
    expect(getActiveWorkspaceContext()).toEqual({
      active_cad_context: {
        generation_id: "gen-123",
        mode: "3d",
        title: "Кронштейн",
        revision: 2,
        selected_operation_id: "operation:1",
      },
    });

    setActiveCadContext(null);
    expect(getActiveWorkspaceContext()).toBeUndefined();
  });

  it("publishes and notifies contextual CAD commands for Ctrl+K palette", () => {
    const listener = vi.fn();
    const unsub = subscribeCadCommands(listener);
    const run = vi.fn();

    setCadCommands([{ id: "fit", label: "Вписать модель", shortcut: "F", run }]);
    expect(listener).toHaveBeenCalledTimes(1);
    expect(getCadCommands()).toHaveLength(1);
    getCadCommands()[0].run();
    expect(run).toHaveBeenCalledTimes(1);

    setCadCommands([]);
    unsub();
  });

  it("picks nearest segment/circle/text on single click in FlatCadEditor (Turbo Canvas fallback)", () => {
    const entities = [
      {
        id: "seg-1",
        type: "segment",
        p1: { x: 10, y: 10 },
        p2: { x: 110, y: 10 },
        line_class: "contour",
        width_class: "main",
        confidence: 1,
        origin: "human",
        assurance: "human_approved",
      },
      {
        id: "cir-1",
        type: "circle",
        center: { x: 200, y: 200 },
        radius: 30,
        line_class: "contour",
        width_class: "main",
        confidence: 1,
        origin: "human",
        assurance: "human_approved",
      },
    ] as IrEntity[];

    expect(pickNearestEntity(entities, { x: 55, y: 13 }, 8)?.id).toBe("seg-1");
    expect(pickNearestEntity(entities, { x: 230, y: 202 }, 8)?.id).toBe("cir-1");
    expect(pickNearestEntity(entities, { x: 200, y: 200 }, 8)).toBeNull();
  });
});
