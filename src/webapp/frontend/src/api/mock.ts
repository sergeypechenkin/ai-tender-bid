// Synthetic stand-in for the pipeline-dependent behaviour (job run, outputs, chat) while the
// Durable pipeline (ORC-01) is not deployed yet, and for the whole backend in `VITE_API_MODE=mock`.
// State is kept in localStorage so a reload or a closed
// browser behaves like the real, server-side state. No document content is ever involved.

import type { CoreApi, PendingApi } from "./api";
import { ApiError } from "./api";
import type {
  ChatEvent,
  FileRole,
  Job,
  OutputFile,
  PackageDoc,
  PackageFile,
  Stage,
  UploadRecord,
} from "./types";
import { isFillable, stepLabel } from "../lib/format";
import { saveBlob } from "../lib/download";

export const MOCK_STEPS = [
  "classify",
  "extract",
  "index",
  "parse_templates",
  "extract_values",
  "suggest",
  "summarise",
  "answer_forms",
  "write_outputs",
] as const;
export const STEP_SECONDS = 2;
export const PREPARE_SECONDS = 3;
const DELETE_SECONDS = 5;
const COST_PER_STEP = 0.18;

export interface KeyValueStore {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

export interface MockRun {
  jobId: string;
  startedAt: number;
  attempt: number;
  cancelledAt: number | null;
  // Packages named with "[fail]" fail once at this step so Retry can be tried in mock mode.
  failAt: string | null;
  packageName: string;
}

/** Pure: derives the job a worker would have written, from the recorded run and the clock. */
export function mockJob(packageId: string, run: MockRun, now: number): Job {
  const elapsed = Math.max(0, (now - run.startedAt) / 1000);
  const done = Math.min(MOCK_STEPS.length, Math.floor(elapsed / STEP_SECONDS));
  const failIndex = run.failAt ? MOCK_STEPS.indexOf(run.failAt as (typeof MOCK_STEPS)[number]) : -1;
  const base = { job_id: run.jobId, package_id: packageId, attempt: run.attempt, timings: {} };
  const steps = (n: number) => MOCK_STEPS.slice(0, n) as string[];
  const cost = (n: number) => Math.round(n * COST_PER_STEP * 100) / 100;
  // `open` is the stage that is running (or failed) after `n` finished ones; null when none is.
  const stagesAt = (n: number, open: Stage["status"] | null): Stage[] =>
    MOCK_STEPS.map((key, i) => {
      const startedAt = run.startedAt + i * STEP_SECONDS * 1000;
      const stage: Stage = { key, label: stepLabel(key), status: "pending" };
      if (i < n) return { ...stage, status: "done", started_at: new Date(startedAt).toISOString(), duration_seconds: STEP_SECONDS };
      if (i === n && open) return { ...stage, status: open, started_at: new Date(startedAt).toISOString(), duration_seconds: open === "failed" ? 1 : null };
      return stage;
    });
  const startedIso = new Date(run.startedAt).toISOString();

  if (run.cancelledAt !== null) {
    const n = Math.min(done, Math.floor((run.cancelledAt - run.startedAt) / 1000 / STEP_SECONDS));
    return {
      ...base,
      status: "cancelled",
      current_step: null,
      completed_steps: steps(n),
      progress_percent: Math.round((n / MOCK_STEPS.length) * 100),
      cancel_requested: true,
      cost_estimate: cost(n),
      errors: [],
      stages: stagesAt(n, null),
      started_at: startedIso,
      finished_at: new Date(run.cancelledAt).toISOString(),
    };
  }
  if (failIndex >= 0 && done >= failIndex) {
    return {
      ...base,
      status: "failed",
      current_step: null,
      completed_steps: steps(failIndex),
      progress_percent: Math.round((failIndex / MOCK_STEPS.length) * 100),
      cancel_requested: false,
      cost_estimate: cost(failIndex),
      errors: [{ step: MOCK_STEPS[failIndex], message: "Synthetic failure for the mock run." }],
      stages: stagesAt(failIndex, "failed"),
      started_at: startedIso,
      finished_at: new Date(run.startedAt + failIndex * STEP_SECONDS * 1000 + 1000).toISOString(),
    };
  }
  const finished = done >= MOCK_STEPS.length;
  const status = finished ? "succeeded" : elapsed < 0.5 ? "queued" : "running";
  return {
    ...base,
    status,
    current_step: finished ? null : MOCK_STEPS[done],
    completed_steps: steps(done),
    progress_percent: Math.round((done / MOCK_STEPS.length) * 100),
    cancel_requested: false,
    cost_estimate: cost(done),
    errors: [],
    stages: stagesAt(done, finished || status === "queued" ? null : "running"),
    started_at: status === "queued" ? null : startedIso,
    finished_at: finished ? new Date(run.startedAt + MOCK_STEPS.length * STEP_SECONDS * 1000).toISOString() : null,
  };
}

function read<T>(store: KeyValueStore, key: string, fallback: T): T {
  const raw = store.getItem(key);
  return raw ? (JSON.parse(raw) as T) : fallback;
}

function write(store: KeyValueStore, key: string, value: unknown): void {
  store.setItem(key, JSON.stringify(value));
}

const RUNS = "tra.mock.runs";
const DELETIONS = "tra.mock.deletions";

export function mockPendingApi(
  store: KeyValueStore,
  now: () => number = Date.now,
  /** Used for output and citation names; the real API derives them from the package. */
  lookupPackage: (packageId: string) => Promise<Pick<PackageDoc, "name" | "files">> = async (
    id,
  ) => ({ name: id, files: [] }),
): PendingApi & { deletedIds(): string[] } {
  const runs = () => read<Record<string, MockRun>>(store, RUNS, {});
  const saveRun = (id: string, run: MockRun) => write(store, RUNS, { ...runs(), [id]: run });
  const newRun = (name: string, attempt: number): MockRun => ({
    jobId: crypto.randomUUID().replaceAll("-", ""),
    startedAt: now(),
    attempt,
    cancelledAt: null,
    failAt: attempt === 1 && name.includes("[fail]") ? "extract_values" : null,
    packageName: "Synthetic mock package",
  });
  const jobOf = (id: string): Job | null => {
    const run = runs()[id];
    return run ? mockJob(id, run, now()) : null;
  };
  const deletions = () => read<Record<string, number>>(store, DELETIONS, {});

  return {
    deletedIds: () =>
      Object.entries(deletions())
        .filter(([, at]) => now() - at > DELETE_SECONDS * 1000)
        .map(([id]) => id),
    async startProcessing(id) {
      const existing = runs()[id];
      if (existing && ["queued", "running"].includes(mockJob(id, existing, now()).status)) {
        return { job_id: existing.jobId };
      }
      const run = newRun((await lookupPackage(id)).name, 1);
      saveRun(id, run);
      return { job_id: run.jobId };
    },
    async getProcessingJob(id) {
      return jobOf(id);
    },
    async retryJob(id, jobId) {
      const run = runs()[id];
      if (!run || run.jobId !== jobId) throw new ApiError(404, "Job not found");
      // Like the real API: a job that is still active is not restarted.
      if (["queued", "running"].includes(mockJob(id, run, now()).status)) return jobOf(id) as Job;
      saveRun(id, newRun(run.packageName, run.attempt + 1));
      return jobOf(id) as Job;
    },
    async cancelJob(id, jobId) {
      const run = runs()[id];
      if (!run || run.jobId !== jobId) throw new ApiError(404, "Job not found");
      if (run.cancelledAt === null) saveRun(id, { ...run, cancelledAt: now() });
      return jobOf(id) as Job;
    },
    async deletePackage(id) {
      write(store, DELETIONS, { ...deletions(), [id]: now() });
    },
    async getDeletionState(id) {
      const at = deletions()[id];
      return at !== undefined && now() - at > DELETE_SECONDS * 1000 ? "deleted" : "deleting";
    },
    async listOutputs(id) {
      if (jobOf(id)?.status !== "succeeded") return [];
      const templates = (await lookupPackage(id)).files.filter((f) => f.role === "template_to_fill");
      const outputs: OutputFile[] = templates.map((f) => ({
        id: `filled-${f.id}`,
        name: f.name,
        kind: "filled_template",
        size_bytes: 20_480,
      }));
      outputs.push(
        { id: "summary", name: "Tender summary and risk report.docx", kind: "summary_report", size_bytes: 40_960 },
        { id: "answers", name: "Draft answers.docx", kind: "draft_answers", size_bytes: 30_720 },
      );
      return outputs;
    },
    async downloadOutput(_id, output) {
      saveBlob(
        new Blob([`Synthetic mock output for "${output.name}". No real content.\n`], {
          type: "text/plain",
        }),
        `${output.name}.mock.txt`,
      );
    },
    async openSource(_id, citation) {
      const where = citation.page !== null ? `page ${citation.page}` : (citation.locator ?? "");
      const blob = new Blob([`Synthetic mock source: ${citation.file_name}, ${where}.\n`], {
        type: "text/plain",
      });
      window.open(URL.createObjectURL(blob), "_blank", "noopener");
    },
    async chat(id, question, onEvent, signal) {
      const emit = async (event: ChatEvent) => {
        if (signal.aborted) throw new DOMException("Aborted", "AbortError");
        onEvent(event);
        await new Promise((r) => setTimeout(r, 60));
      };
      if (/weather|joke|recipe|football/i.test(question)) {
        await emit({
          type: "declined",
          message: "I can only answer questions about this tender package and the product catalog.",
        });
        return;
      }
      for (const word of "The synthetic mock answer says the delivery date is stated in the main schedule. ".split(" ")) {
        await emit({ type: "delta", text: `${word} ` });
      }
      const first = (await lookupPackage(id)).files[0];
      await emit({
        type: "citations",
        citations: [
          { file_id: first?.id ?? "mock-file", file_name: first?.name ?? "Mock source.pdf", page: 3, locator: null },
          { file_id: first?.id ?? "mock-file", file_name: first?.name ?? "Mock source.pdf", page: null, locator: "Schedule!B4" },
        ],
      });
    },
  };
}

// --- Full mock backend (VITE_API_MODE=mock) ----------------------------------------------------

const PACKAGES = "tra.mock.packages";

function classify(name: string): Pick<PackageFile, "doc_type" | "mime_type"> {
  const lower = name.toLowerCase();
  const type = lower.endsWith(".xlsx") ? "Pricing form" : lower.endsWith(".docx") ? "Questionnaire" : "Specification";
  return { doc_type: type, mime_type: "application/octet-stream" };
}

/** What the preparation worker would publish: one file per upload, duplicates and revisions flagged. */
function prepared(pkg: PackageDoc): PackageDoc {
  const seen = new Map<string, string>();
  const files: PackageFile[] = pkg.uploads.map((u, i): PackageFile => {
    const id = `file-${i + 1}`;
    const key = `${u.filename}:${u.size_bytes}`;
    const duplicate = seen.get(key) ?? null;
    seen.set(key, duplicate ?? id);
    const revision = /rev[_ -]?([a-z0-9]+)/i.exec(u.filename)?.[1]?.toUpperCase() ?? null;
    return {
      id,
      name: u.filename,
      sha256: "0".repeat(64),
      role: "source",
      document_number: null,
      revision,
      revision_status: revision ? "issued" : null,
      revision_flags: [],
      duplicate_of: duplicate,
      ...classify(u.filename),
    };
  });
  return { ...pkg, files, preparation_status: "prepared" };
}

export function mockCoreApi(store: KeyValueStore, now: () => number = Date.now): CoreApi & {
  files(id: string): Promise<PackageFile[]>;
} {
  const all = () => read<Record<string, PackageDoc & { _requestedAt?: number }>>(store, PACKAGES, {});
  const save = (pkg: PackageDoc & { _requestedAt?: number }) => write(store, PACKAGES, { ...all(), [pkg.id]: pkg });
  const get = (id: string): PackageDoc & { _requestedAt?: number } => {
    let pkg = all()[id];
    if (!pkg) throw new ApiError(404, "Package not found");
    if (pkg.preparation_status === "requested" && now() - (pkg._requestedAt ?? 0) > PREPARE_SECONDS * 1000) {
      pkg = prepared(pkg);
      save(pkg);
    }
    return pkg;
  };
  const strip = ({ _requestedAt, ...pkg }: PackageDoc & { _requestedAt?: number }): PackageDoc => {
    void _requestedAt;
    return pkg;
  };
  const upload = async (file: File, onProgress: (l: number, t: number) => void) => {
    for (let i = 1; i <= 4; i++) {
      onProgress((file.size * i) / 4, file.size);
      await new Promise((r) => setTimeout(r, 40));
    }
  };

  return {
    files: async (id) => get(id).files,
    async listPackages() {
      return Object.keys(all()).map((id) => strip(get(id))).sort((a, b) => b.created_at.localeCompare(a.created_at));
    },
    async createPackage(name) {
      const created = new Date(now());
      const pkg: PackageDoc = {
        id: crypto.randomUUID().replaceAll("-", ""),
        name: name.trim(),
        uploaded_by: "demo-user",
        created_at: created.toISOString(),
        retention_until: new Date(now() + 30 * 86_400_000).toISOString(),
        files: [],
        uploads: [],
        preparation_status: "none",
        preparation_job_id: null,
        preparation_issues: [],
      };
      save(pkg);
      return pkg;
    },
    async getPackage(id) {
      return strip(get(id));
    },
    async uploadFile(id, file, onProgress) {
      const pkg = get(id);
      if (pkg.preparation_status === "requested" || pkg.preparation_status === "prepared") {
        throw new ApiError(409, "Uploads are closed once preparation has been requested");
      }
      await upload(file, onProgress);
      const record: UploadRecord = {
        upload_id: crypto.randomUUID().replaceAll("-", ""),
        filename: file.name,
        size_bytes: file.size,
        content_type: file.type || null,
        blob_name: `${id}/uploads/mock`,
        uploaded_at: new Date(now()).toISOString(),
      };
      const latest = get(id);
      if (latest.preparation_status === "requested" || latest.preparation_status === "prepared") {
        throw new ApiError(409, "Uploads are closed once preparation has been requested");
      }
      save({ ...latest, uploads: [...latest.uploads, record] });
      return { upload_id: record.upload_id, filename: file.name, size_bytes: file.size, content_type: record.content_type };
    },
    async prepare(id) {
      const pkg = get(id);
      if (!pkg.uploads.length) throw new ApiError(409, "Upload at least one file first");
      if (pkg.preparation_status === "prepared") throw new ApiError(409, "Package is already prepared");
      if (pkg.preparation_status === "requested" && pkg.preparation_job_id) {
        return { package_id: id, job_id: pkg.preparation_job_id };
      }
      const jobId = crypto.randomUUID().replaceAll("-", "");
      save({ ...pkg, preparation_status: "requested", preparation_job_id: jobId, _requestedAt: now() });
      return { package_id: id, job_id: jobId };
    },
    async getJob(id, jobId) {
      const pkg = get(id);
      const requestedFor = (now() - (pkg._requestedAt ?? 0)) / 1000;
      const finished = pkg.preparation_status === "prepared";
      const startedAt = new Date(pkg._requestedAt ?? now()).toISOString();
      const stage: Stage = {
        key: "extraction",
        label: "Reading files (text and OCR)",
        status: finished ? "done" : "running",
        started_at: startedAt,
        duration_seconds: finished ? PREPARE_SECONDS : null,
      };
      return {
        job_id: jobId,
        package_id: id,
        status: finished ? "succeeded" : "running",
        current_step: finished ? null : "classify",
        completed_steps: finished ? ["classify"] : [],
        progress_percent: finished ? 100 : Math.min(90, Math.round((requestedFor / PREPARE_SECONDS) * 100)),
        attempt: 1,
        cancel_requested: false,
        timings: {},
        cost_estimate: null,
        errors: [],
        stages: [stage],
        started_at: startedAt,
        finished_at: finished ? new Date((pkg._requestedAt ?? now()) + PREPARE_SECONDS * 1000).toISOString() : null,
      };
    },
    async setRole(id, fileId, role: FileRole) {
      const pkg = get(id);
      if (pkg.preparation_status !== "prepared") {
        throw new ApiError(409, "Roles can only be set after preparation has finished");
      }
      const target = pkg.files.find((f) => f.id === fileId);
      if (!target) throw new ApiError(404, "File not found in the prepared package");
      if (role === "template_to_fill" && !isFillable(target.name)) {
        throw new ApiError(422, "Only XLSX and DOCX forms can be filled; other formats can be used as sources");
      }
      const updated = { ...pkg, files: pkg.files.map((f) => (f.id === fileId ? { ...f, role } : f)) };
      save(updated);
      return strip(updated);
    },
    async uploadCatalog(file, onProgress) {
      await upload(file, onProgress);
      return { blob_name: `mock/${file.name}`, filename: file.name, size_bytes: file.size };
    },
  };
}
