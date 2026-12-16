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
    async deletePackage(id) {
      if (config.mode === "live") {
        throw new Error("Package deletion is unavailable while the delete API is mocked. No deletion was requested.");
      }
      await pending.deletePackage(id);
    },
    listPackages: async () => {
      const packages = await core.listPackages();
      if (config.mode === "live") return packages;
      const deleted = pending.deletedIds();
      return packages.filter((p) => !deleted.includes(p.id));
    },
  };
}
