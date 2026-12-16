import { ApiError, type PendingApi } from "./api";
import { authorised, json, type TokenSource } from "./http";
import type { ChatEvent, Job, OutputFile } from "./types";
import { saveBlob } from "../lib/download";

const enc = encodeURIComponent;

/**
 * Client for endpoints that WEB-03 (#42) will provide, plus the chat route, which ORC-02 (#31)
 * implements (`POST /api/packages/{id}/chat`, NDJSON of ChatEvent). The WEB-03 routes below are
 * ASSUMED, not implemented anywhere yet; align them with that issue when it lands.
 *
 *   POST   /api/packages/{id}/start                  -> 202 {job_id}
 *   GET    /api/packages/{id}/processing             -> latest Job, 404 if none started
 *   POST   /api/packages/{id}/jobs/{job}/retry       -> 202 Job
 *   POST   /api/packages/{id}/jobs/{job}/cancel      -> 202 Job
 *   DELETE /api/packages/{id}                        -> 202 (asynchronous); GET package is 404 when done
 *   GET    /api/packages/{id}/outputs                -> OutputFile[]
 *   GET    /api/packages/{id}/outputs/{output}       -> file download
 *   GET    /api/packages/{id}/files/{file}/content   -> source file (citations open it)
 *   POST   /api/packages/{id}/chat {question}        -> NDJSON stream of ChatEvent
 */
export function livePendingApi(getToken: TokenSource): PendingApi {
  const pkg = (id: string) => `/api/packages/${enc(id)}`;
  return {
    canOpenSource: false,
    startProcessing: (id) => json(getToken, "POST", `${pkg(id)}/start`),
    async getProcessingJob(id) {
      try {
        return await json<Job>(getToken, "GET", `${pkg(id)}/processing`);
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return null;
        throw e;
      }
    },
    retryJob: (id, job) => json<Job>(getToken, "POST", `${pkg(id)}/jobs/${enc(job)}/retry`),
    cancelJob: (id, job) => json<Job>(getToken, "POST", `${pkg(id)}/jobs/${enc(job)}/cancel`),
    async deletePackage(id) {
      await authorised(getToken, pkg(id), { method: "DELETE" });
    },
    async getDeletionState(id) {
      try {
        await json(getToken, "GET", pkg(id));
        return "deleting";
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return "deleted";
        throw e;
      }
    },
    listOutputs: (id) => json<OutputFile[]>(getToken, "GET", `${pkg(id)}/outputs`),
    async downloadOutput(id, output) {
      const response = await authorised(getToken, `${pkg(id)}/outputs/${enc(output.id)}`);
      saveBlob(await response.blob(), output.name);
    },
    async openSource(id, citation) {
      const tab = window.open("about:blank", "_blank");
      if (!tab) throw new ApiError(0, "Allow pop-ups to open source files");
      tab.opener = null;
      try {
        const response = await authorised(
          getToken,
          `${pkg(id)}/files/${enc(citation.file_id)}/content`,
        );
        const blob = await response.blob();
        // Never render package-supplied HTML/SVG in the app origin: only a PDF is shown inline,
        // re-typed so the server's content type cannot choose the renderer; all else downloads.
        if (blob.type.split(";")[0].trim().toLowerCase() !== "application/pdf") {
          tab.close();
          saveBlob(blob, citation.file_name);
          return;
        }
        const url = URL.createObjectURL(new Blob([blob], { type: "application/pdf" }));
        const anchor = citation.page !== null ? `#page=${citation.page}` : "";
        try {
          tab.location.href = url + anchor;
        } finally {
          setTimeout(() => URL.revokeObjectURL(url), 10_000);
        }
      } catch (e) {
        tab.close();
        throw e;
      }
    },
    async chat(id, question, onEvent, signal) {
      const response = await authorised(getToken, `${pkg(id)}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question }),
        signal,
      });
      if (!response.body) throw new ApiError(502, "The chat response had no body");
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += value;
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        for (const line of lines) if (line.trim()) onEvent(JSON.parse(line) as ChatEvent);
      }
      if (buffer.trim()) onEvent(JSON.parse(buffer) as ChatEvent);
    },
  };
}
