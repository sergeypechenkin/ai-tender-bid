import { describe, expect, it } from "vitest";
import {
  MOCK_STEPS,
  STEP_SECONDS,
  mockCoreApi,
  mockJob,
  mockPendingApi,
  PREPARE_SECONDS,
  type KeyValueStore,
  type MockRun,
} from "./mock";

const run = (over: Partial<MockRun> = {}): MockRun => ({
  jobId: "j1",
  startedAt: 0,
  attempt: 1,
  cancelledAt: null,
  failAt: null,
  packageName: "Synthetic tender",
  ...over,
});

function memoryStore(): KeyValueStore {
  const m = new Map<string, string>();
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, v) };
}

describe("mockJob", () => {
  it("progresses step by step and finishes", () => {
    expect(mockJob("p", run(), 0).status).toBe("queued");
    const mid = mockJob("p", run(), 3 * STEP_SECONDS * 1000 + 100);
    expect(mid.status).toBe("running");
    expect(mid.completed_steps).toEqual(MOCK_STEPS.slice(0, 3));
    expect(mid.current_step).toBe(MOCK_STEPS[3]);
    const end = mockJob("p", run(), MOCK_STEPS.length * STEP_SECONDS * 1000);
    expect(end).toMatchObject({ status: "succeeded", progress_percent: 100, current_step: null });
    expect(end.cost_estimate).toBeGreaterThan(0);
  });

  it("reports a readable failure at the configured step", () => {
    const job = mockJob("p", run({ failAt: "extract_values" }), 60_000);
    expect(job.status).toBe("failed");
    expect(job.errors[0].step).toBe("extract_values");
    expect(job.completed_steps).toEqual(MOCK_STEPS.slice(0, MOCK_STEPS.indexOf("extract_values")));
  });

  it("keeps the steps completed before a cancel", () => {
    const job = mockJob("p", run({ cancelledAt: 2 * STEP_SECONDS * 1000 + 1 }), 60_000);
    expect(job).toMatchObject({ status: "cancelled", cancel_requested: true });
    expect(job.completed_steps).toEqual(MOCK_STEPS.slice(0, 2));
  });
});

describe("mock pending API", () => {
  it("survives a reload: a new instance over the same store sees the run", async () => {
    const store = memoryStore();
    let now = 1_000;
    const first = mockPendingApi(store, () => now);
    const { job_id } = await first.startProcessing("p1");
    now += 30_000;
    const second = mockPendingApi(store, () => now);
    expect((await second.getProcessingJob("p1"))?.job_id).toBe(job_id);
    expect((await second.getProcessingJob("p2"))).toBeNull();
  });

  it("fails a [fail] package once, then retry succeeds", async () => {
    const store = memoryStore();
    let now = 0;
    const api = mockPendingApi(store, () => now, async () => ({ name: "Pack [fail]", files: [] }));
    const { job_id } = await api.startProcessing("p");
    now += 60_000;
    expect((await api.getProcessingJob("p"))?.status).toBe("failed");
    await api.retryJob("p", job_id);
    now += 60_000;
    const job = await api.getProcessingJob("p");
    expect(job).toMatchObject({ status: "succeeded", attempt: 2 });
  });

  it("completes deletion asynchronously", async () => {
    const store = memoryStore();
    let now = 0;
    const api = mockPendingApi(store, () => now);
    await api.deletePackage("p");
    expect(await api.getDeletionState("p")).toBe("deleting");
    now += 10_000;
    expect(await api.getDeletionState("p")).toBe("deleted");
    expect(api.deletedIds()).toEqual(["p"]);
  });
});

describe("mock core API", () => {
  it("prepares uploads, flags duplicates and rejects unsupported templates", async () => {
    const store = memoryStore();
    let now = 0;
    const api = mockCoreApi(store, () => now);
    const pkg = await api.createPackage("Synthetic");
    const xlsx = new File(["a"], "Quote_RevB.xlsx");
    await api.uploadFile(pkg.id, xlsx, () => undefined);
    await api.uploadFile(pkg.id, xlsx, () => undefined);
    await api.uploadFile(pkg.id, new File(["b"], "Spec.pdf"), () => undefined);
    await api.prepare(pkg.id);
    await expect(api.uploadFile(pkg.id, xlsx, () => undefined)).rejects.toMatchObject({ status: 409 });
    now += PREPARE_SECONDS * 1000 + 1;
    const prepared = await api.getPackage(pkg.id);
    expect(prepared.preparation_status).toBe("prepared");
    expect(prepared.files.map((f) => f.duplicate_of)).toEqual([null, "file-1", null]);
    expect(prepared.files[0].revision).toBe("B");
    await expect(api.setRole(pkg.id, "file-3", "template_to_fill")).rejects.toMatchObject({ status: 422 });
    const updated = await api.setRole(pkg.id, "file-1", "template_to_fill");
    expect(updated.files[0].role).toBe("template_to_fill");
  });
});
