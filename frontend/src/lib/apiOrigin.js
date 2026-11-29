const isLoopbackHost = (hostname) => {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, "");
  return host === "localhost" || host.endsWith(".localhost")
    || host === "::1" || host === "0.0.0.0" || host.startsWith("127.");
};

export function resolveApiBaseUrl(value, production = false) {
  const baseUrl = (typeof value === "string" ? value.trim() : "").replace(/\/+$/, "");
  if (!baseUrl) return "";

  let parsed;
  try {
    parsed = new URL(baseUrl);
  } catch {
    throw new Error("VITE_API_BASE_URL must be an absolute HTTP(S) URL.");
  }
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("VITE_API_BASE_URL must use HTTP or HTTPS.");
  }
  if (production && isLoopbackHost(parsed.hostname)) {
    throw new Error("Production VITE_API_BASE_URL cannot point to a local host.");
  }
  if (production && parsed.protocol !== "https:") {
    throw new Error("Production VITE_API_BASE_URL must use HTTPS.");
  }
  return baseUrl;
}

export function apiUrl(path, baseUrl = "") {
  const route = path.startsWith("/") ? path : `/${path}`;
  return `${baseUrl}${route}`;
}
