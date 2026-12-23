import { afterEach, describe, expect, it, vi } from "vitest";

import {
  downloadStudioBlob,
  resultUrl,
  sourceUrl,
} from "@/lib/studio-api";

describe("studio image URLs and blob downloads", () => {
  afterEach(() => {
    vi.restoreAllMocks();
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

  it("downloads an authenticated blob using Content-Disposition filename", async () => {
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

    await downloadStudioBlob("/api/image-gen/123/result?download=true", "fallback.png");

    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(appendSpy).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(capturedDownload).toBe("studio-123.png");
    expect(revokeObjectURL).not.toHaveBeenCalled();
  });
});
