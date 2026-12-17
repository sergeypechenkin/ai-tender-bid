export type ApiMode = "live" | "mock";

export interface AppConfig {
  mode: ApiMode;
  /** In live mode, simulate the pipeline-dependent run, outputs and chat (ORC-01 is not deployed yet). */
  mockPending: boolean;
  tenantId: string;
  clientId: string;
  apiScope: string;
  adminRole: string;
}

export function loadConfig(env: Record<string, string | undefined> = import.meta.env): AppConfig {
  return {
    mode: env.VITE_API_MODE === "mock" ? "mock" : "live",
    mockPending: env.VITE_MOCK_PENDING !== "false",
    tenantId: env.VITE_ENTRA_TENANT_ID ?? "",
    clientId: env.VITE_ENTRA_CLIENT_ID ?? "",
    apiScope: env.VITE_API_SCOPE ?? "",
    adminRole: env.VITE_ADMIN_ROLE || "Catalog.Admin",
  };
}
