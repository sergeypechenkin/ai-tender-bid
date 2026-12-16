import { useEffect, useRef, useState } from "react";
import type { Progress } from "../api/api";
import { formatBytes } from "../lib/format";

export interface UploadItem {
  name: string;
  size: number;
  state: "uploading" | "done" | "error";
  percent: number;
  error?: string;
}

interface Props {
  disabled?: boolean;
  /** Called once per file; rejects with a user-readable message. */
  upload(file: File, onProgress: Progress): Promise<unknown>;
  onUploaded?(): void;
  /** Reports whether any upload is still running. Pass a stable callback. */
  onActiveChange?(active: boolean): void;
}

/** Drag-and-drop zone. Files upload one at a time so memory and connections stay flat. */
export function Dropzone({ disabled, upload, onUploaded, onActiveChange }: Props) {
  const [items, setItems] = useState<UploadItem[]>([]);
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);

  async function handle(files: File[]) {
    const start = items.length;
    setItems((prev) => [
      ...prev,
      ...files.map((f) => ({ name: f.name, size: f.size, state: "uploading" as const, percent: 0 })),
    ]);
    const patch = (i: number, change: Partial<UploadItem>) =>
      setItems((prev) => prev.map((it, idx) => (idx === start + i ? { ...it, ...change } : it)));
    for (const [i, file] of files.entries()) {
      try {
        await upload(file, (loaded, total) =>
          patch(i, { percent: total ? Math.round((loaded / total) * 100) : 0 }),
        );
        patch(i, { state: "done", percent: 100 });
        onUploaded?.();
      } catch (e) {
        patch(i, { state: "error", error: e instanceof Error ? e.message : "Upload failed" });
      }
    }
  }

  const uploading = useRef(false);
  const active = items.some((item) => item.state === "uploading");
  useEffect(() => {
    onActiveChange?.(active);
  }, [active, onActiveChange]);
  useEffect(() => () => onActiveChange?.(false), [onActiveChange]);
  disabled = disabled || active;
  const pick = (list: FileList | null) => {
    if (!list?.length || disabled || uploading.current) return;
    uploading.current = true;
    void handle(Array.from(list)).finally(() => { uploading.current = false; });
  };

  return (
    <div>
      <div
        className={`dropzone${over ? " over" : ""}${disabled ? " disabled" : ""}`}
        onDragOver={(e) => {
          e.preventDefault();
          if (!disabled) setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          pick(e.dataTransfer.files);
        }}
      >
        <p>Drag and drop files here (PDF, DOCX, XLSX, images or ZIP)</p>
        <button type="button" disabled={disabled} onClick={() => input.current?.click()}>
          Choose files
        </button>
        <input
          ref={input}
          type="file"
          multiple
          hidden
          aria-label="Choose files to upload"
          onChange={(e) => {
            pick(e.target.files);
            e.target.value = "";
          }}
        />
      </div>
      {items.length > 0 && (
        <ul className="uploads" aria-live="polite">
          {items.map((it, i) => (
            <li key={`${it.name}-${i}`} className={it.state}>
              <span>
                {it.name} <span className="muted">({formatBytes(it.size)})</span>
              </span>
              {it.state === "uploading" && <progress value={it.percent} max={100} aria-label={`Upload progress: ${it.name}`} />}
              {it.state === "done" && <span className="ok">Uploaded</span>}
              {it.state === "error" && <span className="error">{it.error}</span>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
