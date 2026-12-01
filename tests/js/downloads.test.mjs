import { test } from "node:test";
import assert from "node:assert/strict";

import {
  DownloadStore,
  categoryOf,
  formatBytes,
  formatEta,
  formatPercent,
  formatSpeed,
  friendlyError,
  statusLabel,
  validateYoutubeUrl,
} from "../../src/static/js/downloads.js";
import { job } from "./helpers.mjs";

test("formats sizes, speeds and times", () => {
  assert.equal(formatBytes(0), "0 B");
  assert.equal(formatBytes(1536), "1.5 KB");
  assert.equal(formatBytes(533932), "521 KB");
  assert.equal(formatBytes(5 * 1024 ** 3), "5.0 GB");
  assert.equal(formatBytes(null), "");
  assert.equal(formatSpeed(2 * 1024 ** 2), "2.0 MB/s");
  assert.equal(formatSpeed(undefined), "");
  assert.equal(formatEta(5), "5s");
  assert.equal(formatEta(125), "2m 05s");
  assert.equal(formatEta(3 * 3600 + 120), "3h 02m");
  assert.equal(formatEta(null), "");
  assert.equal(formatPercent(42.123), "42.1%");
  assert.equal(formatPercent(100), "100%");
  assert.equal(formatPercent(undefined), "0%");
});

test("validates YouTube URLs on the client", () => {
  assert.equal(validateYoutubeUrl("https://www.youtube.com/watch?v=dQw4w9WgXcQ").ok, true);
  assert.equal(validateYoutubeUrl("youtu.be/dQw4w9WgXcQ").url, "https://youtu.be/dQw4w9WgXcQ");
  assert.equal(validateYoutubeUrl("  https://m.youtube.com/shorts/abcdefghijk ").ok, true);
  assert.match(validateYoutubeUrl("").message, /Paste/);
  assert.match(validateYoutubeUrl("https://vimeo.com/1").message, /Only YouTube/);
  assert.match(validateYoutubeUrl("ftp://youtube.com/watch?v=x").message, /http/);
  assert.match(validateYoutubeUrl("https://www.youtube.com/playlist?list=PL1").message, /Playlists/);
  assert.match(validateYoutubeUrl("http://").message, /valid link/);
});

test("maps technical errors to friendly text", () => {
  assert.match(friendlyError("Unexpected internal error during download."), /went wrong/);
  assert.match(friendlyError("Video exceeds the maximum allowed download size of 10 bytes."), /larger than/);
  assert.match(friendlyError("Required dependencies are not installed: FFmpeg."), /missing software/);
  assert.equal(friendlyError("This video is private."), "This video is private.");
  assert.match(friendlyError(null), /unknown/);
});

test("categorises and labels jobs", () => {
  assert.equal(categoryOf(job({ status: "pending" })), "active");
  assert.equal(categoryOf(job({ status: "downloading" })), "active");
  assert.equal(categoryOf(job({ status: "completed" })), "completed");
  assert.equal(categoryOf(job({ status: "failed" })), "failed");
  assert.equal(categoryOf(job({ status: "cancelled" })), "failed");
  assert.equal(statusLabel(job({ status: "pending" })), "Queued");
  assert.equal(statusLabel(job({ title: null })), "Fetching info");
  assert.equal(statusLabel(job({ progress: 99, speed: null })), "Processing");
});

test("store never moves a job backwards", () => {
  const store = new DownloadStore();
  let changes = 0;
  store.onChange(() => changes++);
  assert.equal(store.upsert(job({ status: "downloading", progress: 50 })), true);
  assert.equal(store.upsert(job({ status: "completed", progress: 100 })), true);
  // A stale snapshot arriving late is ignored.
  assert.equal(store.upsert(job({ status: "downloading", progress: 60 })), false);
  assert.equal(store.upsert(job({ status: "failed" })), false);
  assert.equal(store.get("a".repeat(32)).status, "completed");
  // Identical updates do not trigger renders.
  assert.equal(store.upsert(job({ status: "completed", progress: 100 })), false);
  assert.equal(changes, 2);
});

test("replaceAll reconciles with the server list", () => {
  const store = new DownloadStore();
  store.upsert(job({ id: "1".repeat(32), status: "completed" }));
  store.upsert(job({ id: "2".repeat(32) }));
  store.replaceAll([
    job({ id: "1".repeat(32), status: "downloading" }), // older than local: keep local
    job({ id: "3".repeat(32), status: "pending" }),
  ]);
  assert.equal(store.has("2".repeat(32)), false, "jobs missing on the server are dropped");
  assert.equal(store.get("1".repeat(32)).status, "completed");
  assert.equal(store.get("3".repeat(32)).status, "pending");
});

test("byCategory sorts queue oldest-first and history newest-first", () => {
  const store = new DownloadStore();
  store.upsert(job({ id: "1".repeat(32), status: "pending", created_at: "2026-01-01T10:00:02Z" }));
  store.upsert(job({ id: "2".repeat(32), status: "downloading", created_at: "2026-01-01T10:00:01Z" }));
  store.upsert(job({ id: "3".repeat(32), status: "completed", completed_at: "2026-01-01T09:00:00Z" }));
  store.upsert(job({ id: "4".repeat(32), status: "completed", completed_at: "2026-01-01T11:00:00Z" }));
  assert.deepEqual(store.byCategory("active").map((j) => j.id[0]), ["2", "1"]);
  assert.deepEqual(store.byCategory("completed").map((j) => j.id[0]), ["4", "3"]);
  assert.equal(store.activeCount(), 1);
  assert.equal(store.pendingCount(), 1);
});
