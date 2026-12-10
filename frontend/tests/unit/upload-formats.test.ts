import { describe, expect, it } from "vitest";
import {
  ACCEPT_ALL_DOCUMENTS,
  ACCEPT_CAD_SCAN_FILES,
  ALL_ALLOWED_EXTENSIONS,
  isArchiveOrEmailExt,
  isTabularSpecExt,
  isVectorizableDrawingExt,
  smartGuessDocType,
} from "@/lib/upload-formats";

describe("upload-formats", () => {
  it("exposes all 70+ allowed extensions matching backend file_types.py", () => {
    expect(ALL_ALLOWED_EXTENSIONS.length).toBe(70);
    for (const ext of [
      ".7z",
      ".ods",
      ".rtf",
      ".pptx",
      ".ifc",
      ".stl",
      ".brep",
      ".fcstd",
      ".gcode",
      ".nc",
      ".parquet",
      ".tif",
      ".tiff",
    ]) {
      expect(ACCEPT_ALL_DOCUMENTS).toContain(ext);
    }
    expect(ACCEPT_CAD_SCAN_FILES).toContain(".tif");
    expect(ACCEPT_CAD_SCAN_FILES).toContain(".tiff");
    expect(ACCEPT_CAD_SCAN_FILES).toContain(".bmp");
  });

  it("guesses document types by extension and industrial filename patterns", () => {
    expect(smartGuessDocType("part.step")).toEqual({
      docType: "drawing",
      source: "extension",
    });
    expect(smartGuessDocType("price.ods")).toEqual({
      docType: "invoice",
      source: "extension",
    });
    expect(smartGuessDocType("АБВГ.711141.002_вал.pdf")).toEqual({
      docType: "drawing",
      source: "filename",
    });
    expect(smartGuessDocType("чертеж_корпус.tiff")).toEqual({
      docType: "drawing",
      source: "filename",
    });
    expect(smartGuessDocType("ON_NSCHFDOPPR_20261210.xml")).toEqual({
      docType: "invoice",
      source: "filename",
    });
    expect(smartGuessDocType("Договор_поставки_15.pdf")).toEqual({
      docType: "contract",
      source: "filename",
    });
    expect(smartGuessDocType("Каталог_инструмента_2026.pdf")).toEqual({
      docType: "supplier_catalog",
      source: "filename",
    });
    expect(smartGuessDocType("scan_001.pdf")).toEqual({
      docType: "",
      source: null,
    });
  });

  it("classifies vectorizable drawing, archive, and tabular extensions", () => {
    expect(isVectorizableDrawingExt("scan.tiff")).toBe(true);
    expect(isVectorizableDrawingExt("sheet.pdf")).toBe(true);
    expect(isVectorizableDrawingExt("model.step")).toBe(false);
    expect(isArchiveOrEmailExt("bundle.tar.gz")).toBe(true);
    expect(isArchiveOrEmailExt("pack.7z")).toBe(true);
    expect(isTabularSpecExt("spec.ods")).toBe(true);
  });
});
