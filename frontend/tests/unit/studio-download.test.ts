import { afterEach, describe, expect, it, vi } from "vitest";

import {
  downloadStudioBlob,
  formatGenerationTitle,
  resultUrl,
  shareGenerationResult,
  sourceUrl,
} from "@/lib/studio-api";

describe("studio image URLs and blob downloads", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    delete (window as unknown as Record<string, unknown>).AidocsBlob;
    delete (window as unknown as Record<string, unknown>).Capacitor;
  });

  it("builds resultUrl and sourceUrl with optional download flag", () => {
    expect(resultUrl("abc")).toBe("/api/image-gen/abc/result");
    expect(resultUrl("abc", true)).toBe("/api/image-gen/abc/result?thumb=true");
    expect(resultUrl("abc", false, true)).toBe(
      "/api/image-gen/abc/result?download=true",
    );
    expect(sourceUrl("abc", 0, "original", true)).toBe(
      "/api/image-gen/abc/source?index=0&variant=original&download=true",
    );
  });

  it("downloads an authenticated blob using Content-Disposition filename on web", async () => {
    const fakeBlob = new Blob(["png-bytes"], { type: "image/png" });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(fakeBlob, {
        status: 200,
        headers: {
          "Content-Disposition": 'attachment; filename="studio-123.png"',
        },
      }),
    );

    const createObjectURL = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:mock-123");
    const revokeObjectURL = vi
      .spyOn(URL, "revokeObjectURL")
      .mockImplementation(() => undefined);
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);

    let capturedDownload = "";
    const appendSpy = vi
      .spyOn(document.body, "appendChild")
      .mockImplementation((node) => {
        if (node instanceof HTMLAnchorElement) {
          capturedDownload = node.download;
        }
        return node;
      });
    vi.spyOn(document.body, "removeChild").mockImplementation((node) => node);

    const outcome = await downloadStudioBlob(
      "/api/image-gen/123/result?download=true",
      "fallback.png",
    );

    expect(outcome).toEqual({
      savedAs: "studio-123.png",
      location: "browser",
    });
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(appendSpy).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(capturedDownload).toBe("studio-123.png");
    expect(revokeObjectURL).not.toHaveBeenCalled();
  });

  it("saves directly to Android Gallery via AidocsBlob.saveNamed inside mobile app", async () => {
    const saveNamed = vi.fn().mockReturnValue("GALLERY");
    (window as unknown as Record<string, unknown>).AidocsBlob = { saveNamed };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(new Uint8Array([137, 80, 78, 71]), {
        status: 200,
        headers: {
          "Content-Type": "image/png",
          "Content-Disposition": 'attachment; filename="studio-mobile.png"',
        },
      }),
    );

    const outcome = await downloadStudioBlob(
      "/api/image-gen/m1/result?download=true",
      "fallback.png",
    );

    expect(outcome).toEqual({
      savedAs: "studio-mobile.png",
      location: "gallery",
    });
    expect(saveNamed).toHaveBeenCalledTimes(1);
    expect(saveNamed.mock.calls[0][0]).toMatch(/^data:image\/png;base64,/);
    expect(saveNamed.mock.calls[0][1]).toBe("studio-mobile.png");
  });

  it("shares drawing file via Capacitor Filesystem + Share plugins", async () => {
    const writeFile = vi
      .fn()
      .mockResolvedValue({ uri: "file:///cache/studio-s1.png" });
    const share = vi.fn().mockResolvedValue({});
    (window as unknown as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        Filesystem: { writeFile },
        Share: { share },
      },
    };
    const fakeBlob = new Blob(["png-bytes"], { type: "image/png" });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(fakeBlob, {
        status: 200,
        headers: {
          "Content-Disposition": 'attachment; filename="studio-s1.png"',
        },
      }),
    );

    const ok = await shareGenerationResult("s1", "Чертёж");
    expect(ok).toBe(true);
    expect(writeFile).toHaveBeenCalledWith(
      expect.objectContaining({
        path: "studio-s1.png",
        directory: "CACHE",
      }),
    );
    expect(share).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Чертёж",
        files: ["file:///cache/studio-s1.png"],
      }),
    );
  });

  it("formats 2600-char Ideogram JSON prompts into clean short labels", () => {
    const canonicalJson = JSON.stringify({
      instruction_caption: {
        high_level_instruction:
          "Perform an exact frontal 2D orthographic CAD restoration...",
      },
    });
    expect(
      formatGenerationTitle(
        { operation: "cleanup", prompt: canonicalJson },
        "Очистить/чертёж",
      ),
    ).toBe("Очистить/чертёж");

    const customJson = JSON.stringify({
      instruction_caption: {
        high_level_instruction:
          "Perform an exact frontal 2D orthographic CAD restoration. Additional user requirement: убери печать в углу",
      },
    });
    expect(
      formatGenerationTitle(
        { operation: "cleanup", prompt: customJson },
        "Очистить/чертёж",
      ),
    ).toBe("убери печать в углу");
  });
});
