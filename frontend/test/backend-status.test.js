import assert from "node:assert/strict";
import test from "node:test";

import { getBackendStatus, getBackendStatusLabel } from "../src/lib/backendStatus.js";

const response = (body, ok = true) => ({
  ok,
  async json() {
    return body;
  },
});

test("HTTP 200 with a healthy API and no index reports index unavailable", async () => {
  const health = {
    status: "ok",
    project: "STIF.ai SVCE College Assistant",
    college: "Sri Venkateswara College of Engineering, Tirupati",
    chunks_loaded: 0,
    index_ready: false,
    llm_configured: true,
  };
  const status = await getBackendStatus("/health", async (url) => {
    assert.equal(url, "/health");
    return response(health);
  });

  assert.deepEqual(status, { state: "index-unavailable", chunks: 0 });
  assert.equal(getBackendStatusLabel(status.state), "SVCE index unavailable");
});

test("HTTP 200 with a ready index reports ready", async () => {
  const status = await getBackendStatus("/health", async () => response({
    status: "ok",
    chunks_loaded: 12,
    index_ready: true,
    llm_configured: true,
  }));

  assert.deepEqual(status, { state: "ready", chunks: 12 });
  assert.equal(
    getBackendStatusLabel(status.state),
    "SVCE index available · answers are not independently verified",
  );
});

test("failed health requests report backend unavailable", async () => {
  const status = await getBackendStatus("/health", async () => response({}, false));

  assert.deepEqual(status, { state: "offline" });
  assert.equal(getBackendStatusLabel(status.state), "Backend status unavailable");
});

test("invalid health JSON reports backend unavailable", async () => {
  const status = await getBackendStatus("/health", async () => ({
    ok: true,
    async json() {
      throw new SyntaxError("Invalid JSON");
    },
  }));

  assert.deepEqual(status, { state: "offline" });
});

test("incomplete HTTP 200 health payload reports backend unavailable", async () => {
  const status = await getBackendStatus("/health", async () => response({
    status: "ok",
    chunks_loaded: 0,
  }));

  assert.deepEqual(status, { state: "offline" });
});
