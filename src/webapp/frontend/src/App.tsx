import { useEffect, useMemo, useState } from "react";
import { createApi } from "./api";
import { signIn, type Session } from "./auth";
import { CatalogPage } from "./components/CatalogPage";
import { PackageList, type Deletion } from "./components/PackageList";
import { PackageView } from "./components/PackageView";
import { loadConfig } from "./config";
import { ApiContext, messageOf } from "./context";

type Route = { page: "list" } | { page: "package"; id: string } | { page: "catalog" };

export function parseRoute(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/");
  if (parts[0] === "package" && parts[1]) return { page: "package", id: decodeURIComponent(parts[1]) };
  if (parts[0] === "catalog") return { page: "catalog" };
  return { page: "list" };
}

function useRoute(): Route {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const onChange = () => setHash(window.location.hash);
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return parseRoute(hash);
}

let signInOnce: Promise<Session | null> | null = null;

export function App() {
  const config = useMemo(() => loadConfig(), []);
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    signInOnce ??= signIn(config);
    signInOnce.then(
      (next) => { if (current) setSession(next); },
      (e) => { if (current) setError(messageOf(e)); },
    );
    return () => { current = false; };
  }, [config]);

  if (error) return <p className="error" role="alert">{error}</p>;
  if (!session) return <p>Signing in...</p>;
  return <Shell config={config} session={session} />;
}

function Shell({ config, session }: { config: ReturnType<typeof loadConfig>; session: Session }) {
  const api = useMemo(() => createApi(config, session), [config, session]);
  const route = useRoute();
  const [deletions, setDeletions] = useState<Deletion[]>([]);
  const go = (hash: string) => {
    window.location.hash = hash;
  };

  return (
    <ApiContext.Provider value={api}>
      <header className="top">
        <h1>Tender Response Assistant</h1>
        <nav>
          <button type="button" className="link" onClick={() => go("#/")}>
            Packages
          </button>
          {session.isAdmin && (
            <button type="button" className="link" onClick={() => go("#/catalog")}>
              Catalog
            </button>
          )}
        </nav>
        <span className="muted">
          {session.userName}{" "}
          <button type="button" className="link" onClick={session.signOut}>
            Sign out
          </button>
        </span>
      </header>
      {config.mode === "mock" && (
        <p className="banner">Mock mode: synthetic data only, nothing is sent to a backend.</p>
      )}
      {config.mode === "live" && config.mockPending && (
        <p className="banner">
          Processing runs, their outputs and chat are simulated with synthetic data until the
          processing pipeline is available. Package deletion and source files use the real API.
        </p>
      )}
      <main>
        {route.page === "list" && (
          <PackageList
            deletions={deletions}
            onDeletionState={(id, state) =>
              setDeletions((prev) => prev.map((d) => (d.id === id ? { ...d, state } : d)))
            }
            onOpen={(id) => go(`#/package/${encodeURIComponent(id)}`)}
          />
        )}
        {route.page === "package" && (
          <PackageView
            id={route.id}
            onBack={() => go("#/")}
            onDeleteRequested={(pkg) => {
              setDeletions((prev) => [...prev, { id: pkg.id, name: pkg.name, state: "deleting" }]);
              go("#/");
            }}
          />
        )}
        {route.page === "catalog" && session.isAdmin && <CatalogPage />}
        {route.page === "catalog" && !session.isAdmin && (
          <p className="error">The catalog page is for administrators.</p>
        )}
      </main>
    </ApiContext.Provider>
  );
}
