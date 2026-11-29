export async function getBackendStatus(url, fetcher = fetch) {
  try {
    const response = await fetcher(url);
    if (!response.ok) return { state: "offline" };

    const health = await response.json();
    if (
      !health ||
      typeof health !== "object" ||
      Array.isArray(health) ||
      health.status !== "ok" ||
      typeof health.index_ready !== "boolean" ||
      !Number.isInteger(health.chunks_loaded) ||
      health.chunks_loaded < 0
    ) {
      return { state: "offline" };
    }

    return {
      state: health.index_ready ? "ready" : "index-unavailable",
      chunks: health.chunks_loaded,
    };
  } catch {
    return { state: "offline" };
  }
}

export function getBackendStatusLabel(state) {
  if (state === "checking") return "Checking SVCE index…";
  if (state === "ready") return "SVCE index available · answers are not independently verified";
  if (state === "index-unavailable") return "SVCE index unavailable";
  return "Backend status unavailable";
}
