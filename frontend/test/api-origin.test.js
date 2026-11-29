import assert from "node:assert/strict";
import test from "node:test";

import { apiUrl, resolveApiBaseUrl } from "../src/lib/apiOrigin.js";

test("production defaults API calls to the current origin", () => {
  const baseUrl = resolveApiBaseUrl(undefined, true);
  assert.equal(baseUrl, "");
  assert.equal(apiUrl("/api/v1/chat", baseUrl), "/api/v1/chat");
  assert.equal(apiUrl("/health", baseUrl), "/health");
});

test("configured API origin is normalized for split hosting", () => {
  const baseUrl = resolveApiBaseUrl(" https://api.example.test/ ", true);
  assert.equal(apiUrl("/api/v1/auth/me", baseUrl), "https://api.example.test/api/v1/auth/me");
});

test("production configuration rejects loopback API origins", () => {
  assert.throws(
    () => resolveApiBaseUrl("http://127.0.0.1:8000", true),
    /cannot point to a local host/,
  );
  assert.throws(
    () => resolveApiBaseUrl("http://localhost:8000", true),
    /cannot point to a local host/,
  );
});

test("production configuration rejects non-HTTPS API origins", () => {
  assert.throws(
    () => resolveApiBaseUrl("http://api.example.test", true),
    /must use HTTPS/,
  );
});

test("development can still use a loopback API origin", () => {
  assert.equal(
    resolveApiBaseUrl("http://127.0.0.1:8000", false),
    "http://127.0.0.1:8000",
  );
});
