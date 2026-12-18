import { useState } from "react";
import type { Job, PackageDoc, PackageFile } from "../api/types";
import { useApi, messageOf } from "../context";
import { usePolling } from "../hooks";
import { daysUntil, formatBytes, formatDate, isJobActive, stageOf, stuckNotice } from "../lib/format";
import { ChatPanel } from "./ChatPanel";
import { Dropzone } from "./Dropzone";
import { FileTable } from "./FileTable";
import { OutputsPanel } from "./OutputsPanel";
import { ProcessingPanel } from "./ProcessingPanel";
import { StageList, undisplayedErrors } from "./StageList";

interface Props {
  id: string;
  onBack(): void;
  onDeleteRequested(pkg: PackageDoc): void;
}

export function PackageView({ id, onBack, onDeleteRequested }: Props) {
  const api = useApi();
  const pkgPoll = usePolling(() => api.getPackage(id), (p) => p?.preparation_status === "requested", [id]);
  const pkg = pkgPoll.data;
  const [error, setError] = useState<string | null>(null);

  async function remove() {
    if (!pkg) return;
    if (!window.confirm(`Delete package "${pkg.name}"? Deletion runs in the background.`)) return;
    try {
      await api.deletePackage(pkg.id);
      onDeleteRequested(pkg);
    } catch (e) {
      setError(messageOf(e));
    }
  }

  return (
    <div>
      <p>
        <button type="button" className="link" onClick={onBack}>
          Back to packages
        </button>
      </p>
      {pkgPoll.error && !pkg && <p className="error" role="alert">{pkgPoll.error}</p>}
      {pkgPoll.loading && !pkg && <p>Loading...</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {pkgPoll.error && pkg && (
        <p className="error" role="alert">
          Could not refresh this package ({pkgPoll.error}); the information below may be out of date.
        </p>
      )}
      {pkg && (
        <>
          <header className="package-head">
            <h2>{pkg.name}</h2>
            <p className="muted">
              Retention target: {formatDate(pkg.retention_until)} (
              {Math.max(0, daysUntil(pkg.retention_until))} days left). Cleanup may take longer, and service copies may be retained.{" "}
              <button type="button" className="link danger" onClick={() => void remove()}>
                Delete package
              </button>
            </p>
          </header>
          {pkg.deletion_requested_at ? (
            <p role="status">
              Deletion of this package has been requested and runs in the background. It can no
              longer be changed; active data is removed first, and service backups and soft-delete
              retention can keep copies for a limited time.
            </p>
          ) : (
            <Stage pkg={pkg} refresh={pkgPoll.refresh} stale={pkgPoll.error !== null} />
          )}
        </>
      )}
    </div>
  );
}

function Stage({
  pkg,
  refresh,
  stale,
}: {
  pkg: PackageDoc;
  refresh(): Promise<void>;
  stale: boolean;
}) {
  if (pkg.preparation_status === "prepared") {
    return <Prepared pkg={pkg} refresh={refresh} stale={stale} />;
  }
  return <Upload pkg={pkg} refresh={refresh} />;
}

function Issues({ pkg }: { pkg: PackageDoc }) {
  if (!pkg.preparation_issues.length) return null;
  return (
    <section aria-labelledby="issues-title">
      <h3 id="issues-title">Preparation issues</h3>
      <ul className="errors" role="alert">
        {pkg.preparation_issues.map((i, n) => (
          <li key={n}>
            {i.message}
            {i.path && <span className="muted"> ({i.path})</span>}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Upload({ pkg, refresh }: { pkg: PackageDoc; refresh(): Promise<void> }) {
  const api = useApi();
  const stage = stageOf(pkg, null);
  const preparing = stage === "preparing";
  const [busy, setBusy] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function prepare() {
    setBusy(true);
    setError(null);
    try {
      await api.prepare(pkg.id);
    } catch (e) {
      setError(messageOf(e));
    } finally {
      await refresh();
      setBusy(false);
    }
  }

  return (
    <>
      <section aria-labelledby="upload-title">
        <h3 id="upload-title">1. Upload the tender package</h3>
        {!preparing && (
          <Dropzone
            disabled={busy}
            upload={(file, p) => api.uploadFile(pkg.id, file, p)}
            onUploaded={() => void refresh()}
            onActiveChange={setUploading}
          />
        )}
        {pkg.uploads.length > 0 && (
          <ul className="uploads">
            {pkg.uploads.map((u) => (
              <li key={u.upload_id}>
                {u.filename} <span className="muted">({formatBytes(u.size_bytes)})</span>
              </li>
            ))}
          </ul>
        )}
        {stage === "prepare_failed" && <PreparationJobStatus pkg={pkg} />}
        {preparing ? (
          <>
            <PreparationJobStatus pkg={pkg} />
            <p className="actions">
              <button type="button" disabled={busy} onClick={() => void prepare()}>
                Retry preparation request
              </button>
              <span className="muted">If preparation could not be queued, retry the recorded request.</span>
            </p>
          </>
        ) : (
          <p className="actions">
            <button
              type="button"
              className="primary"
              disabled={busy || uploading || pkg.uploads.length === 0}
              onClick={() => void prepare()}
            >
              {stage === "prepare_failed" ? "Retry preparation" : "Prepare package"}
            </button>
            <span className="muted">
              ZIP files are expanded and classified in the background. No more uploads are accepted
              once preparation starts.
            </span>
          </p>
        )}
        {error && <p className="error" role="alert">{error}</p>}
      </section>
      <Issues pkg={pkg} />
    </>
  );
}

/** The preparation Job is the only source of the failure message when no issues were recorded. */
function PreparationJobStatus({ pkg }: { pkg: PackageDoc }) {
  const api = useApi();
  const requested = pkg.preparation_status === "requested";
  const job = usePolling<Job | null>(
    () => (pkg.preparation_job_id ? api.getJob(pkg.id, pkg.preparation_job_id) : Promise.resolve(null)),
    () => requested,
    [pkg.id, pkg.preparation_job_id, pkg.preparation_status],
  );
  const stages = job.data?.stages ?? [];
  const errors = job.data?.errors ?? [];
  return (
    <div>
      {requested && (
        <>
          <p role="status">
            <strong>Preparing the package.</strong> You can close the browser and come back; the file
            list appears here when preparation has finished.
          </p>
          <progress value={job.data?.progress_percent ?? 0} max={100} aria-label="Preparation progress" />
          {stuckNotice(job.data) && (
            <p className="error" role="alert">
              {stuckNotice(job.data)}
            </p>
          )}
        </>
      )}
      {stages.length > 0 && (
        <StageList
          stages={stages}
          active={requested}
          startedAt={job.data?.started_at}
          finishedAt={job.data?.finished_at}
          errors={errors}
        />
      )}
      {job.error && (
        <p className="error" role="alert">
          Could not load the preparation job: {job.error}
        </p>
      )}
      {undisplayedErrors(stages, errors).map((e, i) => (
        <p key={i} className="error" role="alert">{e.message}</p>
      ))}
    </div>
  );
}

/** What preparation did and how long each stage took; it stays available once the package is prepared. */
function PreparationSummary({ pkg }: { pkg: PackageDoc }) {
  const api = useApi();
  // The package is published before the worker's final Job save, so poll until the Job has ended.
  const job = usePolling<Job | null>(
    () => (pkg.preparation_job_id ? api.getJob(pkg.id, pkg.preparation_job_id) : Promise.resolve(null)),
    (current) => current !== null && isJobActive(current),
    [pkg.id, pkg.preparation_job_id],
  );
  const stages = job.data?.stages ?? [];
  if (stages.length === 0) return null;
  return (
    <details>
      <summary>Preparation details</summary>
      <StageList
        stages={stages}
        active={isJobActive(job.data)}
        startedAt={job.data?.started_at}
        finishedAt={job.data?.finished_at}
      />
    </details>
  );
}

function Prepared({
  pkg,
  refresh,
  stale,
}: {
  pkg: PackageDoc;
  refresh(): Promise<void>;
  stale: boolean;
}) {
  const api = useApi();
  const job = usePolling<Job | null>(() => api.getProcessingJob(pkg.id), (current) => current === null || isJobActive(current), [pkg.id]);
  const [busyFile, setBusyFile] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const processing = job.data;
  const templates = pkg.files.filter((f) => f.role === "template_to_fill").length;

  async function toggle(file: PackageFile, template: boolean) {
    setBusyFile(file.id);
    setError(null);
    try {
      await api.setRole(pkg.id, file.id, template ? "template_to_fill" : "source");
      await refresh();
    } catch (e) {
      setError(messageOf(e));
    } finally {
      setBusyFile(null);
    }
  }

  async function act(action: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (e) {
      setError(messageOf(e));
    } finally {
      // Also after a failure: a retry whose enqueue failed has already moved the package to a
      // new queued job, and the panel must show it (and its re-send button).
      await job.refresh();
      setBusy(false);
    }
  }

  return (
    <>
      <section aria-labelledby="roles-title">
        <h3 id="roles-title">2. Choose templates</h3>
        <PreparationSummary pkg={pkg} />
        <p className="muted">
          Mark the forms the Manufacturer should fill. Only XLSX and DOCX forms are supported; all
          other files are read as sources.
        </p>
        <FileTable files={pkg.files} editable={!processing && !job.loading && !job.error && !busy && busyFile === null && !stale} busyFileId={busyFile} onToggle={(f, t) => void toggle(f, t)} />
        {error && <p className="error" role="alert">{error}</p>}
        <Issues pkg={pkg} />
      </section>
      <section aria-labelledby="start-title">
        <h3 id="start-title">3. Process</h3>
        {job.loading && !processing && <p>Loading...</p>}
        {job.error && (
          <p className="error" role="alert">
            Could not refresh the processing status ({job.error});{" "}
            {processing ? "the status below may be out of date." : "starting is disabled until it loads."}
          </p>
        )}
        {!job.loading && !processing && !job.error && (
          <p className="actions">
            <button
              type="button"
              className="primary"
              disabled={busy || busyFile !== null || stale}
              onClick={() => void act(() => api.startProcessing(pkg.id))}
            >
              Start processing
            </button>
            <span className="muted">
              {templates} template{templates === 1 ? "" : "s"} marked.
            </span>
          </p>
        )}
        {processing && (
          <ProcessingPanel
            job={processing}
            busy={busy}
            onRetry={() => void act(() => api.retryJob(pkg.id, processing.job_id))}
            onCancel={() => void act(() => api.cancelJob(pkg.id, processing.job_id))}
          />
        )}
      </section>
      {processing?.status === "succeeded" && (
        <>
          <OutputsPanel packageId={pkg.id} />
          <ChatPanel packageId={pkg.id} />
        </>
      )}
    </>
  );
}
