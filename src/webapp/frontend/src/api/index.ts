import type { Api } from "./api";
import { liveCoreApi } from "./live";
import { mockCoreApi, mockPendingApi } from "./mock";
import { livePendingApi } from "./pending";
import type { AppConfig } from "../config";
import type { Session } from "../auth";

export function createApi(config: AppConfig, session: Session): Api {
  if (config.mode === "mock") {
    // Mock mode replaces the whole backend.
    const core = mockCoreApi(window.localStorage);
    const pending = mockPendingApi(window.localStorage, Date.now, (id) => core.getPackage(id));
    return {
      ...core,
      ...pending,
      listPackages: async () => {
        const deleted = pending.deletedIds();
        return (await core.listPackages()).filter((p) => !deleted.includes(p.id));
      },
    };
  }
  const core = liveCoreApi(session.getToken);
  const real = livePendingApi(session.getToken);
  if (!config.mockPending) return { ...core, ...real };
  // The job, output, deletion and source-content routes are real, but the Durable pipeline
  // (ORC-01) that runs a job and indexes the package is not implemented. While it is missing,
  // the run itself, its outputs and the chat that needs its index (with its citations) are
  // simulated. Everything else, including package deletion, always uses the real backend.
  const simulated = mockPendingApi(window.localStorage, Date.now, (id) => core.getPackage(id));
  return {
    ...core,
    ...real,
    startProcessing: simulated.startProcessing,
    getProcessingJob: simulated.getProcessingJob,
    retryJob: simulated.retryJob,
    cancelJob: simulated.cancelJob,
    listOutputs: simulated.listOutputs,
    downloadOutput: simulated.downloadOutput,
    openSource: simulated.openSource, // simulated citations must not open real package files
    chat: simulated.chat,
  };
}
