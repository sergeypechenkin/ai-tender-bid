// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Api } from "./api/api";
import { MOCK_STEPS, PREPARE_SECONDS, STEP_SECONDS, mockCoreApi, mockPendingApi } from "./api/mock";
import { PackageView } from "./components/PackageView";
import { ApiContext } from "./context";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
beforeEach(() => vi.stubGlobal("confirm", () => true));

describe("package journey (mock API)", () => {
  it("upload, prepare, mark template, process, then outputs and chat appear", async () => {
    const map = new Map<string, string>();
    const store = { getItem: (k: string) => map.get(k) ?? null, setItem: (k: string, v: string) => void map.set(k, v) };
    let now = 1_000_000;
    const core = mockCoreApi(store, () => now);
    const api: Api = {
      ...core,
      ...mockPendingApi(store, () => now, (id) => core.getPackage(id)),
    };
    const pkg = await core.createPackage("Synthetic tender");
    await core.uploadFile(pkg.id, new File(["x"], "Quote.xlsx"), () => undefined);
    await core.uploadFile(pkg.id, new File(["y"], "Spec.pdf"), () => undefined);

    vi.useFakeTimers({ shouldAdvanceTime: true });
    const tick = async (seconds: number) => {
      now += seconds * 1000;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
    };

    render(
      <ApiContext.Provider value={api}>
        <PackageView id={pkg.id} onBack={() => undefined} onDeleteRequested={() => undefined} />
      </ApiContext.Provider>,
    );

    fireEvent.click(await screen.findByText("Prepare package"));
    await screen.findByText(/Preparing the package/);
    await tick(PREPARE_SECONDS + 1);

    const toggle = await screen.findByLabelText("Template to fill: Quote.xlsx");
    expect((screen.getByLabelText("Template to fill: Spec.pdf") as HTMLInputElement).disabled).toBe(true);
    fireEvent.click(toggle);
    await waitFor(() => expect((toggle as HTMLInputElement).checked).toBe(true));
    expect(screen.getByText("1 template marked.")).toBeTruthy();

    fireEvent.click(screen.getByText("Start processing"));
    await screen.findByText("Processing");
    expect(screen.queryByText("Download")).toBeNull();
    await tick(MOCK_STEPS.length * STEP_SECONDS + 1);

    await screen.findByText("Finished");
    expect(await screen.findAllByText("Download")).toHaveLength(3);
    expect((toggle as HTMLInputElement).disabled).toBe(true);

    fireEvent.change(screen.getByLabelText("Question"), { target: { value: "When is delivery?" } });
    fireEvent.click(screen.getByText("Ask"));
    expect(await screen.findByText(/Quote\.xlsx, p\. 3/)).toBeTruthy();
  });
});
