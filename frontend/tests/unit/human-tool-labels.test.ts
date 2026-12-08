import { describe, expect, it } from "vitest";
import {
  formatCapabilityBadge,
  formatToolBatchSummary,
  formatToolMessageLabel,
  normalizeAndCompactPlanSteps,
  pluralRu,
} from "@/lib/human-tool-labels";

describe("human-tool-labels", () => {
  it("formats tech operations and CNC programs in natural Russian", () => {
    const args = {
      action: "operation_add",
      entity_id: "123e4567-e89b-12d3-a456-426614174000",
      body: { sequence_no: 15, name: "Фрезерная с ЧПУ" },
    };
    expect(formatToolMessageLabel("tech", args, "calling")).toBe(
      "Добавляю операцию 015 «Фрезерная с ЧПУ»",
    );
    expect(formatToolMessageLabel("tech", args, "done", { status: "ok" })).toBe(
      "Добавлена операция 015 «Фрезерная с ЧПУ»",
    );

    expect(
      formatToolMessageLabel(
        "tech",
        { action: "operation_add", body: { operation_type: "milling" } },
        "done",
      ),
    ).toBe("Добавлена операция фрезерования");

    expect(
      formatToolMessageLabel("tech", { action: "generate_cnc_programs" }, "calling"),
    ).toBe("Пишу управляющую программу (УП) для ЧПУ");
    expect(
      formatToolMessageLabel("tech", { action: "generate_cnc_programs" }, "done"),
    ).toBe("Написана управляющая программа (УП)");
  });

  it("handles search queries, error envelopes, and never leaks UUIDs", () => {
    expect(
      formatToolMessageLabel(
        "search",
        { action: "research", query: "насос КМ 100-80-160" },
        "done",
        { status: "ok" },
      ),
    ).toBe("Проверены источники в интернете: «насос КМ 100-80-160»");

    const errLabel = formatToolMessageLabel(
      "tech",
      {
        action: "operation_add",
        entity_id: "123e4567-e89b-12d3-a456-426614174000",
        body: { name: "Токарная" },
      },
      "done",
      { version: "tool_result.v1", status: "error", error: "failed" },
    );
    expect(errLabel).toContain("Не удалось выполнить:");
    expect(errLabel).not.toContain("123e4567");
  });

  it("formats capability badges in Russian", () => {
    expect(formatCapabilityBadge("tech")).toBe("Техпроцессы");
    expect(formatCapabilityBadge("technology__create_process")).toBe("Техпроцессы");
    expect(formatCapabilityBadge("tool_catalog")).toBe("Каталоги инструмента");
  });

  it("summarizes batches of 13 operations with Russian pluralization", () => {
    expect(pluralRu(1, "операция", "операции", "операций")).toBe("операция");
    expect(pluralRu(2, "операция", "операции", "операций")).toBe("операции");
    expect(pluralRu(5, "операция", "операции", "операций")).toBe("операций");
    expect(pluralRu(13, "операция", "операции", "операций")).toBe("операций");
    expect(pluralRu(21, "операция", "операции", "операций")).toBe("операция");

    const items = Array.from({ length: 13 }, (_, idx) => ({
      tool: "tech",
      args: { action: "operation_add", body: { sequence_no: (idx + 1) * 5, name: `Оп ${idx + 1}` } },
      status: "done",
      result: { status: "ok" },
    }));
    const summary = formatToolBatchSummary(items);
    expect(summary).toContain("Добавлено 13 операций в техпроцесс");
    expect(summary).toContain("и ещё 11");
  });

  it("normalizes and compacts legacy replayed 13x 'tech: tech' plan steps", () => {
    const legacySteps = Array.from({ length: 13 }, () => ({
      text: "tech: tech",
      irreversible: false,
    }));
    const compacted = normalizeAndCompactPlanSteps(legacySteps);
    expect(compacted).toHaveLength(1);
    expect(compacted[0].text).not.toContain("tech: tech");
    expect(compacted[0].text).toContain("Техпроцессы");
    expect(compacted[0].text).toContain("13 шагов");
  });
});
