import type { Job, PackageDoc, PackageFile, Stage } from "../api/types";

/** Only XLSX and DOCX forms can be filled in the MVP (webapp instructions). */
export const FILLABLE_EXTENSIONS = [".xlsx", ".docx"];

export function isFillable(filename: string): boolean {
  const lower = filename.toLowerCase();
  return FILLABLE_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i++;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[i]}`;
}

export function formatDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

export function formatCost(value: number | null): string {
  return value === null ? "Not available yet" : `${value.toFixed(2)} USD (estimate)`;
}

export function stepLabel(step: string): string {
  const text = step.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function isJobActive(job: Job | null): boolean {
  return job !== null && (job.status === "queued" || job.status === "running");
}

/** The page's wording for a run the API reports as possibly stuck; null when it is not. */
export function stuckNotice(job: Job | null | undefined): string | null {
  const minutes = job?.no_progress_minutes;
  if (!job || !isJobActive(job) || minutes === undefined || minutes === null) return null;
  return `No progress for ${minutes} minute${minutes === 1 ? "" : "s"}. This may be a stuck run; you can retry.`;
}

/** "45 s", "2 min 05 s", "1 h 02 min 05 s": whole seconds (so a live timer visibly ticks), never negative. */
export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const two = (n: number) => String(n).padStart(2, "0");
  if (h > 0) return `${h} h ${two(m)} min ${two(s)} s`;
  if (m > 0) return `${m} min ${two(s)} s`;
  return `${s} s`;
}

/** Seconds between a recorded start time and `now` (ms); null when there is no valid start. */
export function elapsedSeconds(startedAt: string | null | undefined, now: number): number | null {
  if (!startedAt) return null;
  const start = Date.parse(startedAt);
  return Number.isNaN(start) ? null : Math.max(0, (now - start) / 1000);
}

/** "3 of 6 files", or null when the stage has no countable work. */
export function stageCounter(stage: Stage): string | null {
  if (stage.total === undefined || stage.total === null || !stage.unit) return null;
  return `${Math.min(stage.done ?? 0, stage.total)} of ${stage.total} ${stage.unit}`;
}

export function fileLabel(files: PackageFile[], id: string): string {
  return files.find((f) => f.id === id)?.name ?? id;
}

export type PackageStage = "upload" | "preparing" | "prepare_failed" | "roles" | "processing";

/** Which screen section a package is in; the job (if any) decides between roles and processing. */
export function stageOf(pkg: PackageDoc, processing: Job | null): PackageStage {
  switch (pkg.preparation_status) {
    case "none":
      return "upload";
    case "requested":
      return "preparing";
    case "failed":
      return "prepare_failed";
    case "prepared":
      return processing ? "processing" : "roles";
  }
}

export function daysUntil(iso: string, now: number = Date.now()): number {
  return Math.ceil((new Date(iso).getTime() - now) / 86_400_000);
}
