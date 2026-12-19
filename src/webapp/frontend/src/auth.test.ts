import { describe, expect, it } from "vitest";
import { needsInteraction } from "./auth";

function error(name: string, errorCode?: string): Error {
  return Object.assign(new Error(name), { name, errorCode });
}

describe("needsInteraction", () => {
  it("falls back to a visible redirect when the hidden iframe times out", () => {
    expect(needsInteraction(error("BrowserAuthError", "timed_out"))).toBe(true);
    expect(needsInteraction(error("BrowserAuthError", "monitor_window_timeout"))).toBe(true);
  });

  it("falls back when interaction is required", () => {
    expect(needsInteraction(error("InteractionRequiredAuthError", "login_required"))).toBe(true);
  });

  it("does not hide other failures", () => {
    expect(needsInteraction(error("ClientAuthError", "network_error"))).toBe(false);
    expect(needsInteraction("timed_out")).toBe(false);
  });
});
