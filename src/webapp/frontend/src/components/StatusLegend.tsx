import { STATUS_COLOURS, STATUS_MEANINGS, type Status } from "../status";

export function StatusLegend() {
  return (
    <section aria-labelledby="legend-title">
      <h3 id="legend-title">Status colours</h3>
      <p className="muted">
        Every value in the outputs carries one status; the colours below are used in the filled
        templates and the report.
      </p>
      <ul className="legend">
        {(Object.keys(STATUS_COLOURS) as Status[]).map((status) => (
          <li key={status}>
            <span
              className="swatch"
              style={{ backgroundColor: `#${STATUS_COLOURS[status]}` }}
              aria-hidden="true"
            />
            <code>{status}</code> <span className="muted">{STATUS_MEANINGS[status]}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
