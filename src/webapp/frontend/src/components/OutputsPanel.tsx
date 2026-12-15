import { useState } from "react";
import type { OutputFile, OutputKind } from "../api/types";
import { useApi, messageOf } from "../context";
import { usePolling } from "../hooks";
import { formatBytes } from "../lib/format";
import { StatusLegend } from "./StatusLegend";

const KIND_LABEL: Record<OutputKind, string> = {
  filled_template: "Filled template",
  summary_report: "Tender summary and risk report",
  draft_answers: "Draft answers in the Contractor's forms",
};

export function OutputsPanel({ packageId }: { packageId: string }) {
  const api = useApi();
  const outputs = usePolling<OutputFile[]>(() => api.listOutputs(packageId), () => false, [packageId]);
  const [error, setError] = useState<string | null>(null);

  async function download(output: OutputFile) {
    setError(null);
    try {
      await api.downloadOutput(packageId, output);
    } catch (e) {
      setError(messageOf(e));
    }
  }

  return (
    <section aria-labelledby="outputs-title">
      <h3 id="outputs-title">Outputs</h3>
      <p className="muted">
        Provenance is in cell and paragraph comments and in the <code>Sources &amp; Issues</code>{" "}
        sheet or appendix. Drafts are never commitments: items marked{" "}
        <code>manufacturer_decision</code> need a Manufacturer decision-maker.
      </p>
      {outputs.error && <p className="error" role="alert">{outputs.error}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {outputs.data && (
        <ul className="outputs">
          {outputs.data.map((o) => (
            <li key={o.id}>
              <button type="button" onClick={() => void download(o)}>
                Download
              </button>{" "}
              {o.name} <span className="muted">({KIND_LABEL[o.kind]}, {formatBytes(o.size_bytes)})</span>
            </li>
          ))}
        </ul>
      )}
      <StatusLegend />
    </section>
  );
}
