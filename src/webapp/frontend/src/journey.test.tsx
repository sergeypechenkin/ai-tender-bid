// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Api } from "./api/api";
import type { Job } from "./api/types";
import { MOCK_STEPS, PREPARE_SECONDS, STEP_SECONDS, mockCoreApi, mockPendingApi } from "./api/mock";
import { PackageView } from "./components/PackageView";
import { ApiContext } from "./context";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
beforeEach(() => vi.stubGlobal("confirm", () => true));

describe("package journey (mock API)", () => {
  it("offers a retry for an already requested preparation", async () => {
    const map = new Map<string, string>();
    const store = { getItem: (k: string) => map.get(k) ?? null, setItem: (k: string, v: string) => void map.set(k, v) };
    const core = mockCoreApi(store, () => 0);
    const pkg = await core.createPackage("Synthetic");
    await core.uploadFile(pkg.id, new File(["x"], "source.pdf"), () => undefined);
    const requested = await core.prepare(pkg.id);
    const prepare = vi.fn(core.prepare);
    const api: Api = { ...core, ...mockPendingApi(store), prepare };
    render(
      <ApiContext.Provider value={api}>
        <PackageView id={pkg.id} onBack={() => undefined} onDeleteRequested={() => undefined} />
      </ApiContext.Provider>,
    );
    fireEvent.click(await screen.findByText("Retry preparation request"));
    await waitFor(() => expect(prepare).toHaveBeenCalledWith(pkg.id));
    expect((await core.getPackage(pkg.id)).preparation_job_id).toBe(requested.job_id);
  });

  it("shows a stuck notice for a requested preparation and keeps the retry enabled", async () => {
    const map = new Map<string, string>();
    const store = { getItem: (k: string) => map.get(k) ?? null, setItem: (k: string, v: string) => void map.set(k, v) };
    const core = mockCoreApi(store, () => 0);
    const pkg = await core.createPackage("Synthetic");
    await core.uploadFile(pkg.id, new File(["x"], "source.pdf"), () => undefined);
    const requested = await core.prepare(pkg.id);
    const stuck: Job = {
      job_id: requested.job_id,
      package_id: pkg.id,
      status: "running",
      current_step: "extraction",
      completed_steps: [],
      progress_percent: 30,
      attempt: 1,
      cancel_requested: false,
      timings: {},
      cost_estimate: null,
      errors: [],
      no_progress_minutes: 21,
    };
    const api: Api = { ...core, ...mockPendingApi(store), getJob: async () => stuck };
    render(
      <ApiContext.Provider value={api}>
        <PackageView id={pkg.id} onBack={() => undefined} onDeleteRequested={() => undefined} />
      </ApiContext.Provider>,
    );
    expect((await screen.findByRole("alert")).textContent).toBe(
      "No progress for 21 minutes. This may be a stuck run; you can retry.",
    );
    expect((screen.getByText("Retry preparation request") as HTMLButtonElement).disabled).toBe(false);
  });

  it("blocks starting during a role save and role edits during start", async () => {
    const map = new Map<string, string>();
    const store = { getItem: (k: string) => map.get(k) ?? null, setItem: (k: string, v: string) => void map.set(k, v) };
    let now = 0;
    const core = mockCoreApi(store, () => now);
    const pending = mockPendingApi(store, () => now);
    const pkg = await core.createPackage("Synthetic");
    await core.uploadFile(pkg.id, new File(["x"], "form.xlsx"), () => undefined);
    await core.prepare(pkg.id);
    now += PREPARE_SECONDS * 1000 + 1;
    let finishRole!: () => void;
    let finishStart!: () => void;
    const api: Api = {
      ...core,
      ...pending,
      setRole: async (...args) => {
        await new Promise<void>((resolve) => { finishRole = resolve; });
        return core.setRole(...args);
      },
      startProcessing: async (...args) => {
        await new Promise<void>((resolve) => { finishStart = resolve; });
        return pending.startProcessing(...args);
      },
    };
    render(
      <ApiContext.Provider value={api}>
        <PackageView id={pkg.id} onBack={() => undefined} onDeleteRequested={() => undefined} />
      </ApiContext.Provider>,
    );
    const toggle = await screen.findByLabelText("Template to fill: form.xlsx") as HTMLInputElement;
    const start = await screen.findByText("Start processing") as HTMLButtonElement;
    fireEvent.click(toggle);
    expect(start.disabled).toBe(true);
    expect(toggle.disabled).toBe(true);
    await act(async () => { finishRole(); });
    await waitFor(() => expect(start.disabled).toBe(false));
    expect(toggle.checked).toBe(true);
    fireEvent.click(start);
    expect(toggle.disabled).toBe(true);
    await act(async () => { finishStart(); });
    await screen.findByText("Processing");
  });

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
