import type { Job, JobStatus } from "../api/types";
import { formatCost, isJobActive, stepLabel, stuckNotice } from "../lib/format";
import { StageList, undisplayedErrors } from "./StageList";

const STATUS_TEXT: Record<JobStatus, string> = {
  queued: "Queued",
  running: "Running",
  succeeded: "Finished",
  failed: "Failed",
  cancelled: "Cancelled",
};

interface Props {
  job: Job;
  busy: boolean;
  onRetry(): void;
  onCancel(): void;
}

export function ProcessingPanel({ job, busy, onRetry, onCancel }: Props) {
  const active = isJobActive(job);
  const stuck = stuckNotice(job);
  const failedSteps = new Set(job.errors.map((e) => e.step));
  const steps = [...job.completed_steps];
  for (const s of [job.current_step, ...failedSteps]) if (s && !steps.includes(s)) steps.push(s);
  const stages = job.stages ?? [];
  // With a stage list, an error is shown on its failed stage; any other error stays in the list.
  const otherErrors = stages.length ? undisplayedErrors(stages, job.errors) : job.errors;

  return (
    <section aria-labelledby="progress-title">
      <h3 id="progress-title">Processing</h3>
      <p>
        <span className={`badge ${job.status}`}>{STATUS_TEXT[job.status]}</span>
        {job.attempt > 1 && <span className="muted"> attempt {job.attempt}</span>}
        {job.cancel_requested && active && <span className="muted"> (cancel requested)</span>}
      </p>
      <progress value={job.progress_percent} max={100} aria-label="Overall progress" />{" "}
      <span>{job.progress_percent}%</span>
      {stages.length > 0 ? (
        <StageList
          stages={stages}
          active={active}
          startedAt={job.started_at}
          finishedAt={job.finished_at}
          errors={job.errors}
        />
      ) : (
        <ol className="steps">
          {steps.map((step) => {
            const state = failedSteps.has(step)
              ? "failed"
              : job.completed_steps.includes(step)
                ? "done"
                : "current";
            return (
              <li key={step} className={state}>
                {state === "done" ? "Done" : state === "failed" ? "Failed" : "In progress"}:{" "}
                {stepLabel(step)}
                {job.timings[step] !== undefined && (
                  <span className="muted"> ({job.timings[step].toFixed(0)} s)</span>
                )}
              </li>
            );
          })}
        </ol>
      )}
      {otherErrors.length > 0 && (
        <ul className="errors" role="alert">
          {otherErrors.map((e, i) => (
            <li key={i}>
              <strong>{stepLabel(e.step)}:</strong> {e.message}
            </li>
          ))}
        </ul>
      )}
      <p>
        Cost estimate for this package: <strong>{formatCost(job.cost_estimate)}</strong>
      </p>
      <p className="actions">
        {active && (
          <button type="button" disabled={busy || job.cancel_requested} onClick={onCancel}>
            Cancel
          </button>
        )}
        {job.status === "queued" && !stuck && (
          <button type="button" disabled={busy} onClick={onRetry}>
            Re-send to queue
          </button>
        )}
        {(job.status === "failed" || job.status === "cancelled" || stuck) && (
          <button type="button" className="primary" disabled={busy} onClick={onRetry}>
            Retry
          </button>
        )}
      </p>
      {stuck && (
        <p className="error" role="alert">
          {stuck}
        </p>
      )}
      {job.status === "queued" && !stuck && (
        <p className="muted">
          If this stays queued, the request may not have reached the queue; re-sending is safe and
          never starts a second run.
        </p>
      )}
      <p className="muted">
        You can close the browser; processing continues and this page shows the latest state when you
        return.
      </p>
    </section>
  );
}
