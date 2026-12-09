import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useVisibleInterval } from "@/lib/use-visible-interval";

function Harness({
  cb,
  delay,
  immediate = true,
  refreshOnVisible = true,
}: {
  cb: () => void;
  delay: number | null;
  immediate?: boolean;
  refreshOnVisible?: boolean;
}) {
  useVisibleInterval(cb, delay, { immediate, refreshOnVisible });
  return null;
}

describe("useVisibleInterval", () => {
  let visibility: DocumentVisibilityState = "visible";

  beforeEach(() => {
    vi.useFakeTimers();
    visibility = "visible";
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => visibility,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("skips interval ticks while tab is hidden and refreshes when visible again", () => {
    const cb = vi.fn();
    render(<Harness cb={cb} delay={5000} />);

    // Initial immediate call
    expect(cb).toHaveBeenCalledTimes(1);

    // Visible tick fires
    vi.advanceTimersByTime(5000);
    expect(cb).toHaveBeenCalledTimes(2);

    // Hide tab — ticks must be skipped
    visibility = "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
    vi.advanceTimersByTime(15000);
    expect(cb).toHaveBeenCalledTimes(2);

    // Return to tab after >= delayMs — immediate catch-up refresh
    visibility = "visible";
    document.dispatchEvent(new Event("visibilitychange"));
    expect(cb).toHaveBeenCalledTimes(3);
  });

  it("does not run when delay is null", () => {
    const cb = vi.fn();
    render(<Harness cb={cb} delay={null} />);
    vi.advanceTimersByTime(20000);
    expect(cb).not.toHaveBeenCalled();
  });
});
