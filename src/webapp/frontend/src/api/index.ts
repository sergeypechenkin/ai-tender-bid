import type { Api } from "./api";
import { liveCoreApi } from "./live";
import { mockCoreApi, mockPendingApi } from "./mock";
import { livePendingApi } from "./pending";
import type { AppConfig } from "../config";
import type { Session } from "../auth";

export function createApi(config: AppConfig, session: Session): Api {
  if (config.mode === "live" && !config.mockPending) {
    return { ...liveCoreApi(session.getToken), ...livePendingApi(session.getToken) };
  }
  // Mock mode replaces the whole backend; otherwise only the endpoints that do not exist yet.
  const core =
    config.mode === "mock" ? mockCoreApi(window.localStorage) : liveCoreApi(session.getToken);
  const pending = mockPendingApi(window.localStorage, Date.now, (id) => core.getPackage(id));
  return {
    ...core,
    ...pending,
    // Mocked deletions never reach the real backend, so hide them locally once "completed".
    listPackages: async () => {
      const deleted = pending.deletedIds();
      return (await core.listPackages()).filter((p) => !deleted.includes(p.id));
    },
  };
}
