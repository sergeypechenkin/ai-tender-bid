import type { CoreApi } from "./api";
import { json, putFile, type TokenSource } from "./http";
import type {
  CatalogUploadResponse,
  FileRole,
  Job,
  PackageDoc,
  UploadResponse,
} from "./types";

const enc = encodeURIComponent;

/** Client for the endpoints that exist today (src/webapp/README.md). */
export function liveCoreApi(getToken: TokenSource): CoreApi {
  return {
    listPackages: () => json<PackageDoc[]>(getToken, "GET", "/api/packages"),
    createPackage: (name) => json<PackageDoc>(getToken, "POST", "/api/packages", { name }),
    getPackage: (id) => json<PackageDoc>(getToken, "GET", `/api/packages/${enc(id)}`),
    uploadFile: (id, file, onProgress) =>
      putFile<UploadResponse>(
        getToken,
        `/api/packages/${enc(id)}/uploads?filename=${enc(file.name)}`,
        file,
        onProgress,
      ),
    prepare: (id) =>
      json<{ package_id: string; job_id: string }>(
        getToken,
        "POST",
        `/api/packages/${enc(id)}/prepare`,
      ),
    getJob: (id, jobId) =>
      json<Job>(getToken, "GET", `/api/packages/${enc(id)}/jobs/${enc(jobId)}`),
    setRole: (id, fileId, role: FileRole) =>
      json<PackageDoc>(getToken, "PUT", `/api/packages/${enc(id)}/files/${enc(fileId)}/role`, {
        role,
      }),
    uploadCatalog: (file, onProgress) =>
      putFile<CatalogUploadResponse>(
        getToken,
        `/api/catalog/uploads?filename=${enc(file.name)}`,
        file,
        onProgress,
      ),
  };
}
