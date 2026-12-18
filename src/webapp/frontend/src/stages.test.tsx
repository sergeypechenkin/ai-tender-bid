// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderToString } from "react-dom/server";
import type { Job, Stage } from "./api/types";
import { ProcessingPanel } from "./components/ProcessingPanel";
import { StageList } from "./components/StageList";
import { elapsedSeconds, formatDuration, stageCounter } from "./lib/format";

const START = Date.parse("2026-03-01T10:00:00Z");

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(START + 65_000);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const stage = (over: Partial<Stage>): Stage => ({
  key: "indexing",
  label: "Indexing source files",
  status: "pending",
  ...over,
});

const iso = (offsetSeconds: number) => new Date(START + offsetSeconds * 1000).toISOString();

const stages: Stage[] = [
  stage({ key: "template_parsing", label: "Reading the marked templates", status: "done", started_at: iso(0), duration_seconds: 3 }),
  stage({ key: "indexing", label: "Indexing source files", status: "running", unit: "files", done: 3, total: 6, started_at: iso(5) }),
  stage({ key: "summary", label: "Analysing the tender summary and risks", unit: "summary groups", total: 12 }),
  stage({ key: "field_extraction", label: "Extracting values for the template fields", status: "skipped", unit: "field groups", done: 0, total: 0 }),
  stage({ key: "writing", label: "Writing the output files", status: "failed", unit: "files", done: 1, total: 2, started_at: iso(30), duration_seconds: 4 }),
];

describe("StageList", () => {
  it("renders pending, running, done, skipped and failed stages with label, counter and time", () => {
    render(
      <StageList
        stages={stages}
        active
        startedAt={iso(0)}
        errors={[{ step: "writing", message: "Processing could not complete at the output writing step." }]}
      />,
    );
    const items = screen.getAllByRole("listitem");
    expect(items.map((li) => li.getAttribute("data-status"))).toEqual(["done", "running", "pending", "skipped", "failed"]);
    expect(items[0].textContent).toContain("Done: Reading the marked templates (3 s)");
    expect(items[1].textContent).toContain("Running: Indexing source files - 3 of 6 files (1 min 00 s elapsed)");
    expect(items[2].textContent).toContain("Pending: Analysing the tender summary and risks");
    expect(items[2].textContent).not.toContain("of 12");
    expect(items[3].textContent).toContain("nothing to do");
    expect(items[4].textContent).toContain("Failed: Writing the output files - 1 of 2 files (4 s)");
    expect(items[4].textContent).toContain("Processing could not complete at the output writing step.");
    expect(screen.getByText("1 min 05 s")).toBeTruthy(); // total time since the job started
  });

  it("ticks the running stage's elapsed time in the browser from its recorded start", () => {
    render(<StageList stages={stages} active startedAt={iso(0)} />);
    expect(screen.getByText(/1 min 00 s elapsed/)).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(screen.getByText(/1 min 03 s elapsed/)).toBeTruthy();
    expect(screen.getByText("1 min 08 s")).toBeTruthy();
  });

  it("does not tick when the run is not active", () => {
    render(<StageList stages={stages.slice(0, 1)} active={false} startedAt={iso(0)} finishedAt={iso(42)} />);
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(screen.getByText("42 s")).toBeTruthy(); // total time is fixed once finished
    expect(vi.getTimerCount()).toBe(0);
  });

  it("renders the live region empty first and fills it once mounted, so the first stage is announced", () => {
    const first = renderToString(<StageList stages={stages} active startedAt={iso(0)} />);
    expect(first).toContain('aria-live="polite"');
    expect(first).not.toContain("Indexing source files.");
    const { container } = render(<StageList stages={stages} active startedAt={iso(0)} />);
    expect(container.querySelector("[aria-live]")?.textContent).toBe("Indexing source files.");
  });

  it("announces only the running stage's label, never the timer", () => {
    const { container } = render(<StageList stages={stages} active startedAt={iso(0)} />);
    const live = container.querySelectorAll("[aria-live]");
    expect(live).toHaveLength(1);
    expect(live[0].textContent).toBe("Indexing source files.");
    act(() => {
      vi.advanceTimersByTime(4000);
    });
    expect(container.querySelector("[aria-live]")?.textContent).toBe("Indexing source files.");
    expect(container.querySelector("[aria-live] .stage-time")).toBeNull();
  });
});

describe("ProcessingPanel with stages", () => {
  const job: Job = {
    job_id: "j",
    package_id: "p",
    status: "running",
    current_step: "indexing",
    completed_steps: ["template_parsing"],
    progress_percent: 25,
    attempt: 1,
    cancel_requested: false,
    timings: { template_parsing: 3 },
    cost_estimate: null,
    errors: [],
    stages: stages.slice(0, 2),
    started_at: iso(0),
    finished_at: null,
  };

  it("shows the stage list instead of the plain step list", () => {
    render(<ProcessingPanel job={job} busy={false} onRetry={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByText("Indexing source files")).toBeTruthy();
    expect(screen.queryByText(/In progress:/)).toBeNull();
  });

  it("shows a failed stage's fixed error text once and keeps other errors in the list", () => {
    const failed: Job = {
      ...job,
      status: "failed",
      stages: [stage({ key: "writing", label: "Writing the output files", status: "failed", started_at: iso(1), duration_seconds: 2 })],
      errors: [
        { step: "writing", message: "Processing could not complete at the output writing step." },
        { step: "processing", message: "Something else went wrong." },
      ],
      finished_at: iso(10),
    };
    render(<ProcessingPanel job={failed} busy={false} onRetry={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getAllByText(/output writing step/)).toHaveLength(1);
    expect(screen.getByText(/Something else went wrong/)).toBeTruthy();
    expect(screen.getByText("Retry")).toBeTruthy();
  });

  it("keeps an error visible when its stage is not the failed one (a retry that failed early)", () => {
    const failed: Job = {
      ...job,
      status: "failed",
      stages: [stage({ key: "template_parsing", label: "Reading the marked templates", status: "done", started_at: iso(0), duration_seconds: 3 })],
      errors: [{ step: "template_parsing", message: "Template could not be read." }],
    };
    render(<ProcessingPanel job={failed} busy={false} onRetry={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getAllByText(/Template could not be read\./)).toHaveLength(1);
    expect(screen.getByRole("alert").textContent).toContain("Template could not be read.");
  });

  it("falls back to the step list for a job without stage data", () => {
    const { stages: _omitted, started_at: _s, finished_at: _f, ...older } = job;
    void _omitted; void _s; void _f;
    render(<ProcessingPanel job={older} busy={false} onRetry={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByText(/Done:/)).toBeTruthy();
    expect(screen.getByText(/In progress:/)).toBeTruthy();
  });
});

describe("ProcessingPanel with a possibly stuck run", () => {
  const base: Job = {
    job_id: "j",
    package_id: "p",
    status: "running",
    current_step: "indexing",
    completed_steps: [],
    progress_percent: 10,
    attempt: 1,
    cancel_requested: false,
    timings: {},
    cost_estimate: null,
    errors: [],
  };
  const panel = (job: Job, onRetry = vi.fn()) =>
    render(<ProcessingPanel job={job} busy={false} onRetry={onRetry} onCancel={vi.fn()} />);

  it("explains the lack of progress and enables Retry for a running job", () => {
    const onRetry = vi.fn();
    panel({ ...base, no_progress_minutes: 22 }, onRetry);
    expect(screen.getByRole("alert").textContent).toBe(
      "No progress for 22 minutes. This may be a stuck run; you can retry.",
    );
    const retry = screen.getByText("Retry") as HTMLButtonElement;
    expect(retry.disabled).toBe(false);
    retry.click();
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("offers Retry instead of Re-send for a stuck queued job, and Re-send for a fresh one", () => {
    panel({ ...base, status: "queued", no_progress_minutes: 16 });
    expect(screen.getByText("Retry")).toBeTruthy();
    expect(screen.queryByText("Re-send to queue")).toBeNull();
    cleanup();
    panel({ ...base, status: "queued", no_progress_minutes: null });
    expect(screen.getByText("Re-send to queue")).toBeTruthy();
    expect(screen.queryByText("Retry")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows no notice for a running job without the signal or a finished one that carries it", () => {
    panel({ ...base, no_progress_minutes: null });
    expect(screen.queryByText(/No progress for/)).toBeNull();
    expect(screen.queryByText("Retry")).toBeNull();
    cleanup();
    panel({ ...base, status: "failed", no_progress_minutes: 40 });
    expect(screen.queryByText(/No progress for/)).toBeNull();
  });
});

describe("format helpers", () => {
  it("formats durations and counters, and never goes negative", () => {
    expect(formatDuration(0)).toBe("0 s");
    expect(formatDuration(59.9)).toBe("59 s");
    expect(formatDuration(125)).toBe("2 min 05 s");
    expect(formatDuration(3725)).toBe("1 h 02 min 05 s");
    expect(formatDuration(3720)).toBe("1 h 02 min 00 s");
    expect(formatDuration(-4)).toBe("0 s");
    expect(elapsedSeconds(iso(10), START)).toBe(0); // a start in the future (clock skew)
    expect(elapsedSeconds(null, START)).toBeNull();
    expect(elapsedSeconds("not a date", START)).toBeNull();
    expect(stageCounter(stage({ unit: "files", done: 9, total: 6 }))).toBe("6 of 6 files");
    expect(stageCounter(stage({}))).toBeNull();
  });
});
