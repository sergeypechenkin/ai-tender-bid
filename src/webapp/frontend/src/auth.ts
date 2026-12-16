import { PublicClientApplication } from "@azure/msal-browser";
import type { AppConfig } from "./config";

export interface Session {
  userName: string;
  isAdmin: boolean;
  getToken(): Promise<string>;
  signOut(): void;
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
  const roles = (account.idTokenClaims?.roles as string[] | undefined) ?? [];
  return {
    userName: account.name ?? account.username,
    isAdmin: roles.includes(config.adminRole),
    async getToken() {
      try {
        return (await msal.acquireTokenSilent({ scopes: [config.apiScope], account })).accessToken;
      } catch (e) {
        if (!(e instanceof Error) || e.name !== "InteractionRequiredAuthError") throw e;
        await msal.acquireTokenRedirect({ scopes: [config.apiScope], account });
        return new Promise<string>(() => undefined);
      }
    },
    signOut() {
      void msal.logoutRedirect({ account });
    },
  };
}
