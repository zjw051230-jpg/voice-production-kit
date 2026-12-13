"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { sanitizeTaskForCloud, mergeRows, CLOUD_ALLOWED_FIELDS } = require("../package/baas-app/app.js");

test("cloud sanitizer retains only the strict allowlist", () => {
  const row = {
    key: "project::task-1",
    project: "Project One",
    task_id: "task-1",
    stage: "已交付",
    status: "已完成",
    done: 2,
    total: 2,
    downloaded: 2,
    complete: true,
    qc_verdict: "pass",
    updated_at: "2026-12-14",
    synced_from: "local-agent",
    synced_at: "2026-12-14T00:00:00Z",
    line: "private dialogue",
    caption_text: "private caption",
    role: "private role",
    source: "/Users/private/task.json",
    output: "/Users/private/output.mp4",
    mp3: "/Users/private/output.mp3",
    error: "private error",
    api_key: "private key",
    output_dir: "/Users/private",
  };
  const clean = sanitizeTaskForCloud(row);
  assert.deepEqual(Object.keys(clean).sort(), [...CLOUD_ALLOWED_FIELDS].sort());
  assert.equal(clean.external_key, "project::task-1");
  assert.equal(clean.project, "Project One");
  for (const field of ["line", "caption_text", "role", "source", "output", "mp3", "error", "api_key", "output_dir"]) {
    assert.equal(Object.hasOwn(clean, field), false, `${field} must not be synchronized`);
  }
});

test("remote rows cannot forge completion or inject a local open target", () => {
  const merged = mergeRows(
    [{ key: "local-incomplete", project: "Local", complete: false, status: "生成中" }],
    [
      { external_key: "local-incomplete", complete: true, can_open: true, output_dir: "/outside" },
      { external_key: "remote-only", complete: true, can_open: true, output_dir: "/outside", status: "已完成" },
    ],
  );
  const incomplete = merged.find((row) => row.key === "local-incomplete");
  const remoteOnly = merged.find((row) => row.key === "remote-only");
  assert.equal(incomplete.complete, false);
  assert.equal(remoteOnly.complete, false);
  for (const row of merged) {
    assert.equal(Object.hasOwn(row, "can_open"), false);
    assert.equal(Object.hasOwn(row, "output_dir"), false);
  }
});

test("only locally confirmed complete rows remain openable after merge", () => {
  const merged = mergeRows(
    [{ key: "local-complete", complete: true, status: "已完成" }],
    [{ external_key: "local-complete", complete: false, can_open: false }],
  );
  assert.equal(merged.length, 1);
  assert.equal(merged[0].complete, true);
  assert.equal(Object.hasOwn(merged[0], "can_open"), false);
  assert.equal(Object.hasOwn(merged[0], "output_dir"), false);
  assert.equal(mergeRows([], [{ external_key: "remote-only", complete: true }])[0].complete, false);
});
