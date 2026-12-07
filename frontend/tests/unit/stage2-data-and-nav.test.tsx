import { describe, expect, it } from "vitest";
import { unwrapList } from "@/lib/typed-api";
import { matchesWorkspacePreset } from "@/lib/nav-catalog";
import { DEFAULT_QUERY_OPTIONS } from "@/lib/query-provider";

describe("Stage 2C data normalizer and workspace presets", () => {
  it("unwrapList normalizes arrays, envelopes, error shapes, and nullish values", () => {
    expect(unwrapList<number>([1, 2, 3])).toEqual([1, 2, 3]);
    expect(unwrapList<{ id: string }>({ items: [{ id: "a" }] })).toEqual([
      { id: "a" },
    ]);
    expect(unwrapList<{ id: string }>({ orders: [{ id: "o1" }] })).toEqual([
      { id: "o1" },
    ]);
    expect(unwrapList({ detail: "boom" })).toEqual([]);
    expect(unwrapList(null)).toEqual([]);
    expect(unwrapList(undefined)).toEqual([]);
  });

  it("matchesWorkspacePreset filters sections according to preset role", () => {
    expect(matchesWorkspacePreset("all", "cad")).toBe(true);
    expect(matchesWorkspacePreset("all", "invoices")).toBe(true);
    expect(matchesWorkspacePreset("all", "settings")).toBe(true);

    expect(matchesWorkspacePreset("procurement", "invoices")).toBe(true);
    expect(matchesWorkspacePreset("procurement", "suppliers")).toBe(true);
    expect(matchesWorkspacePreset("procurement", "cad")).toBe(false);

    expect(matchesWorkspacePreset("engineer", "cad")).toBe(true);
    expect(matchesWorkspacePreset("engineer", "engineering")).toBe(true);
    expect(matchesWorkspacePreset("engineer", "equipment")).toBe(true);
    expect(matchesWorkspacePreset("engineer", "tooling")).toBe(true);
    expect(matchesWorkspacePreset("engineer", "invoices")).toBe(false);

    expect(matchesWorkspacePreset("operator", "work_orders")).toBe(true);
    expect(matchesWorkspacePreset("operator", "quarantine")).toBe(true);
    expect(matchesWorkspacePreset("operator", "cad")).toBe(false);
  });

  it("disables background polling by default in React Query options", () => {
    expect(DEFAULT_QUERY_OPTIONS.queries.refetchIntervalInBackground).toBe(
      false,
    );
  });
});
