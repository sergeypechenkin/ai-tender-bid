import { ApiError, type Progress } from "./api";

export type TokenSource = () => Promise<string>;

function detailOf(body: unknown, fallback: string): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return "The request was not valid";
  return fallback;
}

export async function failure(response: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // Non-JSON error bodies fall back to the status text.
  }
  return new ApiError(response.status, detailOf(body, response.statusText || "Request failed"));
}

export async function authorised(
  getToken: TokenSource,
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${await getToken()}`);
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) throw await failure(response);
  return response;
}

export async function json<T>(
  getToken: TokenSource,
  method: string,
  path: string,
  body?: unknown,
): Promise<T> {
  const response = await authorised(getToken, path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return (response.status === 204 ? undefined : await response.json()) as T;
}

/** Streams the file as the raw request body (the backend never buffers it either). */
export async function putFile<T>(
  getToken: TokenSource,
  path: string,
  file: File,
  onProgress: Progress,
): Promise<T> {
  const token = await getToken();
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", path);
    xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    xhr.upload.onprogress = (e) => onProgress(e.loaded, e.lengthComputable ? e.total : file.size);
    xhr.onerror = () => reject(new ApiError(0, "Network error while uploading"));
    xhr.onload = () => {
      let body: unknown = null;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        // Keep body null; the status decides.
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body as T);
      else reject(new ApiError(xhr.status, detailOf(body, xhr.statusText || "Upload failed")));
    };
    xhr.send(file);
  });
}
