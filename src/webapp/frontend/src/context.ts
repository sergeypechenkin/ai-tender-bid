import { createContext, useContext } from "react";
import type { Api } from "./api/api";

export const ApiContext = createContext<Api | null>(null);

export function useApi(): Api {
  const api = useContext(ApiContext);
  if (!api) throw new Error("ApiContext is missing");
  return api;
}

export function messageOf(e: unknown): string {
  return e instanceof Error ? e.message : "Something went wrong";
}
