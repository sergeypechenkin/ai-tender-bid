import { PublicClientApplication } from "@azure/msal-browser";
import type { AppConfig } from "./config";

export interface Session {
  userName: string;
  isAdmin: boolean;
  getToken(): Promise<string>;
  signOut(): void;
}

/** Reads the `roles` claim without verifying the signature; the backend enforces access. */
export function rolesOf(accessToken: string): string[] {
  try {
    const payload = accessToken.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const roles = (JSON.parse(atob(payload)) as { roles?: unknown }).roles;
    return Array.isArray(roles) ? roles.filter((r): r is string => typeof r === "string") : [];
  } catch {
    return [];
  }
}

const SILENT_FALLBACK_CODES = new Set(["timed_out", "monitor_window_timeout", "empty_window_error"]);

/**
 * True when a silent token request cannot succeed and a visible redirect is needed. A blocked
 * hidden iframe (third-party cookies) times out instead of reporting interaction required.
 */
export function needsInteraction(e: unknown): boolean {
  if (!(e instanceof Error)) return false;
  const code = (e as { errorCode?: unknown }).errorCode;
  return (
    e.name === "InteractionRequiredAuthError" ||
    (typeof code === "string" && SILENT_FALLBACK_CODES.has(code))
  );
}

/** Entra ID sign-in (authorisation-code flow with PKCE; no client secret exists or is needed). */
export async function signIn(config: AppConfig): Promise<Session | null> {
  if (config.mode === "mock") {
    return {
      userName: "Demo user (mock mode)",
      isAdmin: true,
      getToken: async () => "mock",
      signOut: () => undefined,
    };
  }
  if (!config.tenantId || !config.clientId || !config.apiScope) {
    throw new Error(
      "Sign-in is not configured: set VITE_ENTRA_TENANT_ID, VITE_ENTRA_CLIENT_ID and VITE_API_SCOPE.",
    );
  }
  const msal = new PublicClientApplication({
    auth: {
      clientId: config.clientId,
      authority: `https://login.microsoftonline.com/${config.tenantId}`,
      redirectUri: window.location.origin,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
  await msal.initialize();
  const redirected = await msal.handleRedirectPromise();
  const account = redirected?.account ?? msal.getAllAccounts()[0];
  if (!account) {
    await msal.loginRedirect({ scopes: [config.apiScope] });
    return null;
  }
  const getToken = async (): Promise<string> => {
    try {
      return (await msal.acquireTokenSilent({ scopes: [config.apiScope], account })).accessToken;
    } catch (e) {
      if (!needsInteraction(e)) throw e;
      await msal.acquireTokenRedirect({ scopes: [config.apiScope], account });
      return new Promise<string>(() => undefined);
    }
  };
  // The backend checks the role in the API access token, so read it from there (UI hint only).
  const isAdmin = rolesOf(await getToken()).includes(config.adminRole);
  return {
    userName: account.name ?? account.username,
    isAdmin,
    getToken,
    signOut() {
      void msal.logoutRedirect({ account });
    },
  };
}
