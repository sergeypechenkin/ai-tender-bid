// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseRoute } from "./App";
import { rolesOf } from "./auth";
import { ApiContext } from "./context";
import { PackageList } from "./components/PackageList";
import type { PackageFile } from "./api/types";
import { Dropzone } from "./components/Dropzone";
import { FileTable } from "./components/FileTable";
import { ProcessingPanel } from "./components/ProcessingPanel";
import { StatusLegend } from "./components/StatusLegend";
import { STATUS_COLOURS } from "./status";
import { isFillable, stageOf } from "./lib/format";

afterEach(cleanup);

const file = (over: Partial<PackageFile>): PackageFile => ({
  id: "f1",
  name: "Quote.xlsx",
  sha256: "0".repeat(64),
  mime_type: "x",
  role: "source",
  doc_type: "Pricing form",
  document_number: null,
  revision: null,
  revision_status: null,
  revision_flags: [],
  duplicate_of: null,
  ...over,
});

describe("FileTable", () => {
  it("lets supported forms be toggled and blocks unsupported ones", () => {
    const onToggle = vi.fn();
    render(
      <FileTable
        files={[file({}), file({ id: "f2", name: "Spec.pdf", duplicate_of: "f1" })]}
        editable
        busyFileId={null}
        onToggle={onToggle}
      />,
    );
    fireEvent.click(screen.getByLabelText("Template to fill: Quote.xlsx"));
    expect(onToggle).toHaveBeenCalledWith(expect.objectContaining({ id: "f1" }), true);
    expect((screen.getByLabelText("Template to fill: Spec.pdf") as HTMLInputElement).disabled).toBe(true);
    expect(screen.getByText("Duplicate of Quote.xlsx")).toBeTruthy();
  });

  it("is read-only once a run has started", () => {
    render(<FileTable files={[file({})]} editable={false} busyFileId={null} onToggle={vi.fn()} />);
    expect((screen.getByLabelText("Template to fill: Quote.xlsx") as HTMLInputElement).disabled).toBe(true);
  });
});

describe("ProcessingPanel", () => {
  const job = {
    job_id: "j",
    package_id: "p",
    status: "failed" as const,
    current_step: null,
    completed_steps: ["classify"],
    progress_percent: 20,
    attempt: 1,
    cancel_requested: false,
    timings: {},
    cost_estimate: 0.36,
    errors: [{ step: "extract_values", message: "Synthetic failure" }],
  };

  it("shows errors and cost and offers Retry for a failed job", () => {
    const onRetry = vi.fn();
    render(<ProcessingPanel job={job} busy={false} onRetry={onRetry} onCancel={vi.fn()} />);
    expect(screen.getByText("Synthetic failure")).toBeTruthy();
    expect(screen.getByText(/0\.36 USD/)).toBeTruthy();
    expect(screen.queryByText("Cancel")).toBeNull();
    fireEvent.click(screen.getByText("Retry"));
    expect(onRetry).toHaveBeenCalled();
  });

  it("offers Cancel only while active", () => {
    render(
      <ProcessingPanel
        job={{ ...job, status: "running", errors: [], current_step: "extract" }}
        busy={false}
        onRetry={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    expect(screen.getByText("Cancel")).toBeTruthy();
    expect(screen.queryByText("Retry")).toBeNull();
  });
});

describe("StatusLegend", () => {
  it("lists every status with its colour", () => {
    render(<StatusLegend />);
    for (const status of Object.keys(STATUS_COLOURS)) expect(screen.getByText(status)).toBeTruthy();
  });
});

describe("Dropzone", () => {
  it("blocks another selection until the current batch finishes", async () => {
    let finish!: () => void;
    const upload = vi.fn(() => new Promise<void>((resolve) => { finish = resolve; }));
    render(<Dropzone upload={upload} />);
    const input = screen.getByLabelText("Choose files to upload");
    fireEvent.change(input, { target: { files: [new File(["a"], "a.pdf")] } });
    expect((screen.getByText("Choose files") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(input, { target: { files: [new File(["b"], "b.pdf")] } });
    expect(upload).toHaveBeenCalledTimes(1);
    finish();
    await screen.findByText("Uploaded");
    expect((screen.getByText("Choose files") as HTMLButtonElement).disabled).toBe(false);
  });

  it("uploads picked files one by one and reports errors", async () => {
    const upload = vi
      .fn()
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("File is too large"));
    render(<Dropzone upload={upload} />);
    const input = screen.getByLabelText("Choose files to upload");
    fireEvent.change(input, {
      target: { files: [new File(["a"], "a.pdf"), new File(["b"], "b.zip")] },
    });
    await waitFor(() => expect(screen.getByText("File is too large")).toBeTruthy());
    expect(screen.getByText("Uploaded")).toBeTruthy();
    expect(upload).toHaveBeenCalledTimes(2);
  });
});

describe("PackageList", () => {
  it("creates only one package for repeated submits while a request is pending", async () => {
    let release: (p: { id: string }) => void = () => undefined;
    const createPackage = vi.fn(() => new Promise<{ id: string }>((r) => (release = r)));
    const api = { listPackages: async () => [], createPackage } as never;
    const onOpen = vi.fn();
    render(
      <ApiContext.Provider value={api}>
        <PackageList deletions={[]} onDeletionState={vi.fn()} onOpen={onOpen} />
      </ApiContext.Provider>,
    );
    fireEvent.change(screen.getByLabelText("New package name"), { target: { value: "Tender" } });
    const form = screen.getByLabelText("New package name").closest("form") as HTMLFormElement;
    fireEvent.submit(form);
    fireEvent.submit(form);
    expect(createPackage).toHaveBeenCalledTimes(1);
    release({ id: "p1" });
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("p1"));
  });

  it("shows a deletion requested before a reload as in progress", async () => {
    const pending = { id: "p9", name: "Old tender", created_at: "2026-01-01T00:00:00Z", retention_until: "2026-02-01T00:00:00Z", preparation_status: "prepared", deletion_requested_at: "2026-01-02T00:00:00Z" };
    const api = { listPackages: async () => [pending] } as never;
    render(
      <ApiContext.Provider value={api}>
        <PackageList deletions={[]} onDeletionState={vi.fn()} onOpen={vi.fn()} />
      </ApiContext.Provider>,
    );
    expect(await screen.findByText("Deletion in progress")).toBeTruthy();
  });
});

describe("helpers", () => {
  it("reads roles from an access token payload and tolerates garbage", () => {
    const payload = btoa(JSON.stringify({ roles: ["Catalog.Admin", 1] })).replace(/=+$/, "");
    expect(rolesOf(`h.${payload}.s`)).toEqual(["Catalog.Admin"]);
    expect(rolesOf("not-a-jwt")).toEqual([]);
  });

  it("only XLSX and DOCX are fillable", () => {
    expect(isFillable("a.XLSX")).toBe(true);
    expect(isFillable("a.docx")).toBe(true);
    expect(isFillable("a.pdf")).toBe(false);
  });

  it("maps package state to stages", () => {
    const base = { preparation_status: "none" } as never;
    expect(stageOf({ ...(base as object), preparation_status: "requested" } as never, null)).toBe("preparing");
    expect(stageOf({ ...(base as object), preparation_status: "prepared" } as never, null)).toBe("roles");
  });

  it("parses hash routes", () => {
    expect(parseRoute("#/package/abc")).toEqual({ page: "package", id: "abc" });
    expect(parseRoute("#/catalog")).toEqual({ page: "catalog" });
    expect(parseRoute("")).toEqual({ page: "list" });
  });
});
