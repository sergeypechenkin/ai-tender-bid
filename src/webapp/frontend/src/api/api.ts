import type {
  CatalogUploadResponse,
  ChatEvent,
  Citation,
  DeletionState,
  FileRole,
  Job,
  OutputFile,
  PackageDoc,
  UploadResponse,
} from "./types";

export type Progress = (loaded: number, total: number) => void;

/** Endpoints served by the existing backend (WEB-01). */
export interface CoreApi {
  listPackages(): Promise<PackageDoc[]>;
  createPackage(name: string): Promise<PackageDoc>;
  getPackage(id: string): Promise<PackageDoc>;
  uploadFile(packageId: string, file: File, onProgress: Progress): Promise<UploadResponse>;
  prepare(packageId: string): Promise<{ package_id: string; job_id: string }>;
  getJob(packageId: string, jobId: string): Promise<Job>;
  setRole(packageId: string, fileId: string, role: FileRole): Promise<PackageDoc>;
  uploadCatalog(file: File, onProgress: Progress): Promise<CatalogUploadResponse>;
}

/** Endpoints owned by WEB-03 (job and output API) and ORC-02 (chat). Not implemented yet. */
export interface PendingApi {
  startProcessing(packageId: string): Promise<{ job_id: string }>;
  /** Latest processing job of the package, or null when none was started. */
  getProcessingJob(packageId: string): Promise<Job | null>;
  retryJob(packageId: string, jobId: string): Promise<Job>;
  cancelJob(packageId: string, jobId: string): Promise<Job>;
  deletePackage(packageId: string): Promise<void>;
  getDeletionState(packageId: string): Promise<DeletionState>;
  listOutputs(packageId: string): Promise<OutputFile[]>;
  downloadOutput(packageId: string, output: OutputFile): Promise<void>;
  openSource(packageId: string, citation: Citation): Promise<void>;
  /** False while the server has no route to open a package file (WEB-03); default true. */
  canOpenSource?: boolean;
  chat(
    packageId: string,
    question: string,
    onEvent: (event: ChatEvent) => void,
    signal: AbortSignal,
  ): Promise<void>;
}

export type Api = CoreApi & PendingApi;

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}
