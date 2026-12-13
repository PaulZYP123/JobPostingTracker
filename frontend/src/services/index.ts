import type { Service, Stage } from "./types";
export const demo = import.meta.env.VITE_API_MODE === "mock";
const fixtures = demo ? await import("./mock") : null;
export const api: Service =
  fixtures?.mock ??
  (await import("./backend")).createBackend(
    import.meta.env.VITE_GATEWAY_BASE_URL,
  );
export const preview = fixtures?.preview ?? { mine: [], others: [] };
export async function watch(
  id: string,
  signal: AbortSignal,
  update: (s: Stage) => void,
) {
  const deadline = Date.now() + 12000;
  while (!signal.aborted) {
    const state = await api.status(id);
    signal.throwIfAborted();
    update(state);
    if (state === "Awaiting confirmation" || state === "Completed")
      return api.result(id);
    if (Date.now() > deadline)
      throw Error("Verification timed out. Retry or switch entry method.");
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw signal.reason;
}
