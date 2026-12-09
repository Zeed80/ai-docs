import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PiiVaultCard } from "@/components/models/assignment/PiiVaultCard";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("PiiVaultCard", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders Russian title, Rust badge, and sends PUT /api/providers/policy/pii-vault with { enabled: false } when toggled", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({
          cloud_pii_vault_enabled: true,
          rust_fastcore_active: true,
          protected_entities: ["inn", "kpp", "account"],
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          cloud_pii_vault_enabled: false,
          rust_fastcore_active: true,
          protected_entities: ["inn", "kpp", "account"],
        }),
      );

    render(<PiiVaultCard />);

    expect(
      await screen.findByText(
        "Защита данных при облачных запросах (PiiTurnVault)",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Rust PiiTurnVault · <0.1 мс")).toBeInTheDocument();

    const checkbox = screen.getByRole("checkbox");
    expect(checkbox).toBeChecked();

    fireEvent.click(checkbox);

    await waitFor(() => expect(checkbox).not.toBeChecked());

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [putUrl, putInit] = fetchMock.mock.calls[1];
    expect(String(putUrl)).toMatch(/\/api\/providers\/policy\/pii-vault$/);
    expect(putInit?.method).toBe("PUT");
    expect(JSON.parse(String(putInit?.body))).toEqual({ enabled: false });
  });
});
