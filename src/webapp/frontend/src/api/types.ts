// Mirrors src/shared/schemas.py and src/webapp/models.py. Keep field names identical.

export type FileRole = "source" | "template_to_fill";
export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";
export type PreparationStatus = "none" | "requested" | "prepared" | "failed";

export interface PackageFile {
  id: string;
  name: string;
  sha256: string;
  mime_type: string;
  role: FileRole;
  doc_type: string | null;
  document_number: string | null;
  revision: string | null;
  revision_status: string | null;
  revision_flags: ("superseded" | "conflicting")[];
  duplicate_of: string | null;
}

export interface UploadRecord {
  upload_id: string;
  filename: string;
  size_bytes: number;
  content_type: string | null;
  blob_name: string;
  uploaded_at: string;
}

export interface PreparationIssue {
  code: string;
  message: string;
  path: string | null;
  file_id: string | null;
}

export interface PackageDoc {
  id: string;
  name: string;
  uploaded_by: string;
  created_at: string;
  retention_until: string;
  files: PackageFile[];
  uploads: UploadRecord[];
  preparation_status: PreparationStatus;
  preparation_job_id: string | null;
  preparation_issues: PreparationIssue[];
  /** Set by a delete request; the background cleanup removes the package later. */
  deletion_requested_at?: string | null;
}

export interface JobError {
  step: string;
  message: string;
}

export type StageStatus = "pending" | "running" | "done" | "failed" | "skipped";

/** One visible stage of a preparation or processing run: fixed label, counts and timing only. */
export interface Stage {
  key: string;
  label: string;
  status: StageStatus;
  /** What `done` and `total` count, for example "files". */
  unit?: string | null;
  done?: number;
  total?: number | null;
  started_at?: string | null;
  /** Set once the stage has ended. */
  duration_seconds?: number | null;
}

export interface Job {
  job_id: string;
  package_id: string;
  status: JobStatus;
  current_step: string | null;
  completed_steps: string[];
  progress_percent: number;
  attempt: number;
  cancel_requested: boolean;
  timings: Record<string, number>;
  cost_estimate: number | null;
  errors: JobError[];
  /** Absent from jobs written before live progress existed; the page then shows the step list. */
  stages?: Stage[];
  started_at?: string | null;
  finished_at?: string | null;
  /** Set by the API when a queued or running job has not been written for the stuck threshold. */
  no_progress_minutes?: number | null;
}

export interface UploadResponse {
  upload_id: string;
  filename: string;
  size_bytes: number;
  content_type: string | null;
}

export interface CatalogUploadResponse {
  blob_name: string;
  filename: string;
  size_bytes: number;
}

// --- Contracts of the job and output API (WEB-03) and chat (ORC-02). ---------------------------

export type OutputKind = "filled_template" | "summary_report" | "draft_answers";

export interface OutputFile {
  id: string;
  name: string;
  kind: OutputKind;
  size_bytes: number;
}

export interface Citation {
  file_id: string;
  file_name: string;
  page: number | null;
  locator: string | null;
  /** Passage number the answer text refers to as [n]. */
  ref?: number;
  /** Catalog citations name a catalog document; there is no package file to open. */
  source?: "package" | "catalog";
}

export type ChatEvent =
  | { type: "delta"; text: string }
  | { type: "citations"; citations: Citation[] }
  /** Final: replaces any text streamed before it. */
  | { type: "declined"; message: string }
  | { type: "error"; message: string };

export type DeletionState = "deleting" | "deleted";
