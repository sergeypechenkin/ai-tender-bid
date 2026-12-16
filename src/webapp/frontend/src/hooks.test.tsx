import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { usePolling } from "./hooks";

it("ignores older responses and responses from a previous subject", async () => {
  const pending: ((value: string) => void)[] = [];
  const load = vi.fn(() => new Promise<string>((resolve) => pending.push(resolve)));
  const { result, rerender, unmount } = renderHook(
    ({ id }) => usePolling(load, () => false, [id]),
    { initialProps: { id: "a" } },
  );
  let refresh!: Promise<void>;
  act(() => { refresh = result.current.refresh(); });
  await act(async () => { pending[1]("new"); await refresh; });
  await act(async () => { pending[0]("old"); });
  expect(result.current.data).toBe("new");

  act(() => { void result.current.refresh(); });
  rerender({ id: "b" });
  await act(async () => { pending[3]("subject b"); });
  await act(async () => { pending[2]("subject a"); });
  expect(result.current.data).toBe("subject b");

  act(() => { void result.current.refresh(); });
  unmount();
  await act(async () => { pending[4]("after unmount"); });
});
