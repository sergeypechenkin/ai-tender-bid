import { useEffect, useRef, useState, type FormEvent } from "react";
import type { ChatEvent, Citation } from "../api/types";
import { useApi, messageOf } from "../context";

interface Message {
  role: "user" | "assistant";
  text: string;
  citations: Citation[];
  declined?: boolean;
}

function citationLabel(c: Citation): string {
  const where = c.page !== null ? `p. ${c.page}` : (c.locator ?? "");
  const text = where ? `${c.file_name}, ${where}` : c.file_name;
  return c.ref !== undefined ? `[${c.ref}] ${text}` : text;
}

export function ChatPanel({ packageId }: { packageId: string }) {
  const api = useApi();
  const [messages, setMessages] = useState<Message[]>([]);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const abort = useRef<AbortController | null>(null);

  useEffect(() => () => abort.current?.abort(), []);

  function apply(event: ChatEvent) {
    setMessages((prev) => {
      const last = prev[prev.length - 1];
      const rest = prev.slice(0, -1);
      if (event.type === "delta") return [...rest, { ...last, text: last.text + event.text }];
      if (event.type === "citations") return [...rest, { ...last, citations: event.citations }];
      return [...rest, { ...last, text: event.message, citations: [], declined: true }];
    });
  }

  async function ask(e: FormEvent) {
    e.preventDefault();
    const text = question.trim();
    if (!text || busy) return;
    setQuestion("");
    setError(null);
    setBusy(true);
    setMessages((prev) => [
      ...prev,
      { role: "user", text, citations: [] },
      { role: "assistant", text: "", citations: [] },
    ]);
    abort.current = new AbortController();
    try {
      await api.chat(packageId, text, apply, abort.current.signal);
    } catch (err) {
      if ((err as { name?: string }).name !== "AbortError") setError(messageOf(err));
    } finally {
      setBusy(false);
    }
  }

  async function open(c: Citation) {
    try {
      await api.openSource(packageId, c);
    } catch (err) {
      setError(messageOf(err));
    }
  }

  return (
    <section aria-labelledby="chat-title">
      <h3 id="chat-title">Chat</h3>
      <p className="muted">
        Ask about this package and the product catalog. Answers cite files and pages; other
        questions are declined.
      </p>
      <div className="chat-log" aria-live="polite">
        {messages.map((m, i) => (
          <div key={i} className={`msg ${m.role}${m.declined ? " declined" : ""}`}>
            <strong>{m.role === "user" ? "You" : "Assistant"}</strong>
            <p>{m.text || (busy ? "..." : "")}</p>
            {m.citations.length > 0 && (
              <p className="citations">
                Sources:{" "}
                {m.citations.map((c, j) =>
                  c.source === "catalog" ? (
                    <span key={j} className="muted">
                      {citationLabel(c)}{" "}
                    </span>
                  ) : (
                    <button
                      key={j}
                      type="button"
                      className="link"
                      disabled={api.canOpenSource === false}
                      title={
                        api.canOpenSource === false
                          ? "Opening source files is not available yet"
                          : undefined
                      }
                      onClick={() => void open(c)}
                    >
                      {citationLabel(c)}
                    </button>
                  ),
                )}
              </p>
            )}
          </div>
        ))}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      <form onSubmit={(e) => void ask(e)} className="chat-form">
        <input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder="Ask a question about the tender"
          aria-label="Question"
          maxLength={2000}
        />
        <button type="submit" className="primary" disabled={busy || !question.trim()}>
          Ask
        </button>
      </form>
    </section>
  );
}
