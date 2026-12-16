import type { PackageFile } from "../api/types";
import { isFillable } from "../lib/format";

interface Props {
  files: PackageFile[];
  /** Roles can only change before a run starts. */
  editable: boolean;
  busyFileId: string | null;
  onToggle(file: PackageFile, template: boolean): void;
}

export function FileTable({ files, editable, busyFileId, onToggle }: Props) {
  const nameOf = (id: string) => files.find((f) => f.id === id)?.name ?? id;
  return (
    <table>
      <thead>
        <tr>
          <th>File</th>
          <th>Type</th>
          <th>Revision</th>
          <th>Notes</th>
          <th>Template to fill</th>
        </tr>
      </thead>
      <tbody>
        {files.map((f) => {
          const fillable = isFillable(f.name);
          const isTemplate = f.role === "template_to_fill";
          return (
            <tr key={f.id}>
              <td>{f.name}</td>
              <td>{f.doc_type ?? "Unknown"}</td>
              <td>
                {f.revision ? `Rev ${f.revision}` : "-"}
                {f.revision_status ? <span className="muted"> ({f.revision_status})</span> : null}
              </td>
              <td>
                {f.duplicate_of && <span className="tag warn">Duplicate of {nameOf(f.duplicate_of)}</span>}
                {f.revision_flags.includes("superseded") && <span className="tag warn">Superseded</span>}
                {f.revision_flags.includes("conflicting") && (
                  <span className="tag error">Conflicting revisions</span>
                )}
              </td>
              <td>
                <label title={fillable ? undefined : "Only XLSX and DOCX forms can be filled"}>
                  <input
                    type="checkbox"
                    checked={isTemplate}
                    disabled={!editable || (!fillable && !isTemplate) || busyFileId === f.id}
                    onChange={(e) => onToggle(f, e.target.checked)}
                    aria-label={`Template to fill: ${f.name}`}
                  />{" "}
                  {fillable ? (isTemplate ? "Template" : "Source") : "Source only"}
                </label>
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
