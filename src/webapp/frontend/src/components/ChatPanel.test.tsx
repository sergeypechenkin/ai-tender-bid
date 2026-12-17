// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Api } from "../api/api";
import type { ChatEvent } from "../api/types";
import { ApiContext } from "../context";
import { ChatPanel } from "./ChatPanel";

afterEach(cleanup);

async function ask(events: ChatEvent[], extra: Partial<Api> = {}) {
  const api = {
    ...extra,
    chat: async (_id: string, _q: string, onEvent: (e: ChatEvent) => void) => {
      events.forEach(onEvent);
    },
  } as unknown as Api;
  render(
    <ApiContext.Provider value={api}>
      <ChatPanel packageId="p1" />
    </ApiContext.Provider>,
  );
  fireEvent.change(screen.getByLabelText("Question"), { target: { value: "Delivery?" } });
  fireEvent.click(screen.getByText("Ask"));
  await screen.findByText("Delivery?");
}

describe("ChatPanel", () => {
  it("shows numbered file and page citations; catalog ones are not openable", async () => {
    await ask([
      { type: "delta", text: "20 weeks [1]." },
      {
        type: "citations",
        citations: [
          { ref: 1, source: "package", file_id: "f1", file_name: "Spec.pdf", page: 7, locator: null },
          { ref: 2, source: "catalog", file_id: "catalog", file_name: "Valves.pdf", page: 2, locator: null },
        ],
      },
    ]);
    expect(await screen.findByText("20 weeks [1].")).toBeTruthy();
    expect(screen.getByRole("button", { name: "[1] Spec.pdf, p. 7" })).toBeTruthy();
    expect(screen.getByText("[2] Valves.pdf, p. 2")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Valves/ })).toBeNull();
  });

  it("opens a package citation through the file content route", async () => {
    const opened: string[] = [];
    await ask(
      [
        {
          type: "citations",
          citations: [
            { ref: 1, source: "package", file_id: "f1", file_name: "Spec.pdf", page: 7, locator: null },
          ],
        },
      ],
      { openSource: async (_id, citation) => void opened.push(citation.file_id) },
    );
    fireEvent.click(await screen.findByRole("button", { name: "[1] Spec.pdf, p. 7" }));
    expect(opened).toEqual(["f1"]);
  });

  it("replaces streamed text and citations when the answer is declined", async () => {
    await ask([
      { type: "delta", text: "Partial answer" },
      { type: "declined", message: "I can only answer questions about this tender package." },
    ]);
    expect(await screen.findByText("I can only answer questions about this tender package.")).toBeTruthy();
    expect(screen.queryByText("Partial answer")).toBeNull();
  });
});
