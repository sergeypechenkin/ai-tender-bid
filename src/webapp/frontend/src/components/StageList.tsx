import { useEffect, useState } from "react";
import type { JobError, Stage, StageStatus } from "../api/types";
import { useNow } from "../hooks";
import { elapsedSeconds, formatDuration, stageCounter } from "../lib/format";

const STATE_TEXT: Record<StageStatus, string> = {
  pending: "Pending",
  running: "Running",
  done: "Done",
  failed: "Failed",
  skipped: "Skipped",
};

interface Props {
  stages: Stage[];
  /** True while the run is queued or running: the timers tick only then. */
  active: boolean;
  startedAt?: string | null;
  finishedAt?: string | null;
  /** When given, a failed stage shows the fixed error text recorded for its step. */
  errors?: JobError[];
}

function timeText(stage: Stage, now: number): string | null {
  if (stage.status === "running") {
    const elapsed = elapsedSeconds(stage.started_at, now);
    return elapsed === null ? null : `${formatDuration(elapsed)} elapsed`;
  }
  if (stage.status === "done" || stage.status === "failed") {
    return stage.duration_seconds === undefined || stage.duration_seconds === null
      ? null
      : formatDuration(stage.duration_seconds);
  }
  return null;
}

/** Errors the stage list does not show: a failed stage shows the first error recorded for its step. */
export function undisplayedErrors(stages: Stage[], errors: JobError[]): JobError[] {
  const shown = new Set<JobError>();
  for (const stage of stages) {
    const error = stage.status === "failed" ? errors.find((e) => e.step === stage.key) : undefined;
    if (error) shown.add(error);
  }
  return errors.filter((e) => !shown.has(e));
}

/** Compact stage list: label, counter and time per stage; the running one ticks live. */
export function StageList({ stages, active, startedAt, finishedAt, errors }: Props) {
  const running = stages.find((s) => s.status === "running");
  const now = useNow(active);
  // The live region is rendered empty first and filled after it is mounted, so even the first
  // running stage is announced (a region inserted already populated is usually not read out).
  const label = running ? `${running.label}.` : "";
  const [announced, setAnnounced] = useState("");
  useEffect(() => setAnnounced(label), [label]);
  const total = finishedAt
    ? elapsedSeconds(startedAt, Date.parse(finishedAt))
    : active
      ? elapsedSeconds(startedAt, now)
      : null;

  return (
    <div className="stage-list">
      {/* Only a change of the running stage is announced; the timers are not live regions. */}
      <p className="sr-only" aria-live="polite" aria-atomic="true">
        {announced}
      </p>
      {total !== null && (
        <p>
          Total time: <strong>{formatDuration(total)}</strong>
        </p>
      )}
      <ol className="stages">
        {stages.map((stage) => {
          const counter = stage.status === "pending" ? null : stageCounter(stage);
          const time = timeText(stage, now);
          const error = stage.status === "failed" ? errors?.find((e) => e.step === stage.key) : undefined;
          return (
            <li key={stage.key} className={`stage ${stage.status}`} data-status={stage.status}>
              <span className="stage-state">{STATE_TEXT[stage.status]}</span>:{" "}
              <span className="stage-label">{stage.label}</span>
              {counter && <span className="stage-counter"> - {counter}</span>}
              {time && <span className="muted stage-time"> ({time})</span>}
              {stage.status === "skipped" && <span className="muted"> (nothing to do)</span>}
              {error && (
                <span className="error stage-error" role="alert">
                  {" "}
                  {error.message}
                </span>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}
