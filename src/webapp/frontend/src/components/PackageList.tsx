import { useState, type FormEvent } from "react";
import type { PackageDoc } from "../api/types";
import { useApi, messageOf } from "../context";
import { usePolling } from "../hooks";
import { formatDate } from "../lib/format";

export interface Deletion {
  id: string;
  name: string;
  state: "deleting" | "deleted";
}

interface Props {
  deletions: Deletion[];
  onDeletionState(id: string, state: Deletion["state"]): void;
  onOpen(id: string): void;
}

const PREPARATION_TEXT: Record<PackageDoc["preparation_status"], string> = {
  none: "Waiting for uploads",
  requested: "Preparing",
  prepared: "Prepared",
  failed: "Preparation failed",
};

export function PackageList({ deletions, onDeletionState, onOpen }: Props) {
  const api = useApi();
  const list = usePolling<PackageDoc[]>(
    () => api.listPackages(),
    // A deletion requested earlier (before a reload) is still running in the background.
    (packages) => packages?.some((p) => p.deletion_requested_at) ?? false,
    [],
  );
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  async function create(e: FormEvent) {
    e.preventDefault();
    if (!name.trim() || creating) return;
    setCreating(true);
    setError(null);
    try {
      const created = await api.createPackage(name);
      onOpen(created.id);
    } catch (err) {
      setError(messageOf(err));
      setCreating(false);
    }
  }

  return (
    <div>
      <h2>Tender packages</h2>
      <DeletionNotices deletions={deletions} onState={onDeletionState} onDone={() => void list.refresh()} />
      <form onSubmit={(e) => void create(e)} className="inline-form">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="New package name"
          aria-label="New package name"
          maxLength={200}
        />
        <button type="submit" className="primary" disabled={!name.trim() || creating}>
          Create package
        </button>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
      {list.error && <p className="error" role="alert">{list.error}</p>}
      {list.loading && <p>Loading...</p>}
      {list.data && list.data.length === 0 && <p className="muted">No packages yet.</p>}
      {list.data && list.data.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Name</th>
              <th>Created</th>
              <th>Status</th>
              <th>Kept until</th>
            </tr>
          </thead>
          <tbody>
            {list.data.map((p) => (
              <tr key={p.id}>
                <td>
                  <button type="button" className="link" onClick={() => onOpen(p.id)}>
                    {p.name}
                  </button>
                </td>
                <td>{formatDate(p.created_at)}</td>
                <td>
                  {p.deletion_requested_at
                    ? "Deletion in progress"
                    : PREPARATION_TEXT[p.preparation_status]}
                </td>
                <td>{formatDate(p.retention_until)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function DeletionNotices({
  deletions,
  onState,
  onDone,
}: {
  deletions: Deletion[];
  onState(id: string, state: Deletion["state"]): void;
  onDone(): void;
}) {
  const api = useApi();
  const pending = deletions.filter((d) => d.state === "deleting");
  usePolling(
    async () => {
      for (const d of pending) {
        if ((await api.getDeletionState(d.id)) === "deleted") {
          onState(d.id, "deleted");
          onDone();
        }
      }
      return null;
    },
    () => pending.length > 0,
    [pending.length],
  );
  if (!deletions.length) return null;
  return (
    <ul className="notices" aria-live="polite">
      {deletions.map((d) => (
        <li key={d.id}>
          {d.state === "deleting"
            ? `Deletion of "${d.name}" has been requested and runs in the background. Active data is removed first; service backups and soft-delete retention can keep copies for a limited time.`
            : `Deletion of "${d.name}" has completed.`}
        </li>
      ))}
    </ul>
  );
}
