// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import { createApi } from "./index";
import { livePendingApi } from "./pending";
import type { AppConfig } from "../config";
import type { Session } from "../auth";

const session: Session = {
  userName: "Test",
  isAdmin: false,
  getToken: async () => "token",
  signOut: () => undefined,
};
const config = (over: Partial<AppConfig>): AppConfig => ({
  mode: "live",
  mockPending: true,
  tenantId: "",
  clientId: "",
  apiScope: "",
  adminRole: "Catalog.Admin",
  ...over,
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

function stubFetch(body: unknown = {}, status = 200) {
  const calls: { url: string; method: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, method: init?.method ?? "GET" });
      return new Response(JSON.stringify(body), { status });
    }),
  );
  return calls;
}

describe("createApi in live mode", () => {
  it("simulates only the pipeline-dependent run while VITE_MOCK_PENDING is true", async () => {
    const calls = stubFetch({ name: "Synthetic", files: [] });
    const api = createApi(config({ mockPending: true }), session);

    const started = await api.startProcessing("p1");
    expect(started.job_id).toBeTruthy();
    expect(calls).toEqual([{ url: "/api/packages/p1", method: "GET" }]); // package name lookup only

    calls.length = 0;
    await api.deletePackage("p1");
    expect(calls).toEqual([{ url: "/api/packages/p1", method: "DELETE" }]);
  });

  it("uses the real job, output and source routes when VITE_MOCK_PENDING is false", async () => {
    const calls = stubFetch();
    const api = createApi(config({ mockPending: false }), session);

    await api.startProcessing("p1");
    await api.cancelJob("p1", "j1");
    await api.retryJob("p1", "j1");
    expect(calls).toEqual([
      { url: "/api/packages/p1/start", method: "POST" },
      { url: "/api/packages/p1/jobs/j1/cancel", method: "POST" },
      { url: "/api/packages/p1/jobs/j1/retry", method: "POST" },
    ]);
  });

  it("treats a package without a processing job as not started", async () => {
    stubFetch({ detail: "Processing has not been started" }, 404);
    expect(await livePendingApi(session.getToken).getProcessingJob("p1")).toBeNull();
  });

  it("downloads an output by kind and name", async () => {
    const calls = stubFetch();
    URL.createObjectURL = () => "blob:x";
    URL.revokeObjectURL = () => undefined;
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    await livePendingApi(session.getToken).downloadOutput("p1", {
      id: "summary_report/Tender summary.docx",
      name: "Tender summary.docx",
      kind: "summary_report",
      size_bytes: 1,
    });
    expect(calls[0].url).toBe("/api/packages/p1/outputs/summary_report/Tender%20summary.docx");
  });
});
