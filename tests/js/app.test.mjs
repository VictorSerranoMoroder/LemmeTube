import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

import { ApiClient } from "../../src/static/js/api.js";
import { DownloadController } from "../../src/static/js/app.js";
import { DownloadStore } from "../../src/static/js/downloads.js";
import { FakeEventSource, job, mockFetch, response, tick } from "./helpers.mjs";

const BASE = "http://test.local/api/";
const A = "a".repeat(32);
const B = "b".repeat(32);

function setup(routes, { confirm = async () => true } = {}) {
  const api = new ApiClient({ baseUrl: BASE, fetchImpl: mockFetch(routes), EventSourceImpl: FakeEventSource });
  const store = new DownloadStore();
  const notes = [];
  const downloads = [];
  const busy = [];
  const controller = new DownloadController({
    api,
    store,
    notify: (message, type) => notes.push({ message, type }),
    confirm,
    startFileDownload: (url) => downloads.push(url),
    setBusy: (b, id) => busy.push([b, id]),
  });
  return { api, store, controller, notes, downloads, busy };
}

const streamFor = (id) => FakeEventSource.instances.filter((es) => es.url.includes(id));

beforeEach(() => FakeEventSource.reset());

test("initial load renders all jobs and subscribes only to active ones", async () => {
  const list = [
    job({ id: A, status: "downloading" }),
    job({ id: B, status: "pending" }),
    job({ id: "c".repeat(32), status: "completed" }),
    job({ id: "d".repeat(32), status: "failed", error: "This video is private." }),
  ];
  const { controller, store } = setup([["GET", "/downloads", response(200, { downloads: list, total: 4 })]]);
  await controller.init();
  assert.equal(store.all().length, 4);
  assert.equal(store.byCategory("active").length, 2);
  assert.equal(store.byCategory("completed").length, 1);
  assert.equal(store.byCategory("failed").length, 1);
  assert.deepEqual([...controller.subscriptions.keys()].sort(), [A, B]);
  assert.equal(FakeEventSource.instances.length, 2);
});

test("progress events update the store; completion moves the job and closes the stream", async () => {
  const { controller, store, notes } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A, progress: 10 })], total: 1 })],
  ]);
  await controller.init();
  const es = streamFor(A)[0];
  es.open();
  es.emit("job", job({ id: A, progress: 55, speed: 2048, eta: 9 }));
  assert.equal(store.get(A).progress, 55);
  assert.equal(store.get(A).eta, 9);
  es.emit("job", job({ id: A, status: "completed", progress: 100, file_size: 1000, completed_at: "2026-01-01T10:01:00Z" }));
  assert.equal(store.byCategory("completed")[0].id, A);
  assert.equal(es.closed, true);
  assert.equal(controller.subscriptions.has(A), false);
  assert.equal(notes.at(-1).type, "success");
});

test("failure events move the job to failed and notify", async () => {
  const { controller, store, notes } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A })], total: 1 })],
  ]);
  await controller.init();
  streamFor(A)[0].emit("job", job({ id: A, status: "failed", error: "This video is private." }));
  assert.equal(store.byCategory("failed")[0].error, "This video is private.");
  assert.equal(controller.subscriptions.size, 0);
  assert.equal(notes.at(-1).type, "error");
});

test("multiple simultaneous downloads have independent streams", async () => {
  const { controller, store } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A }), job({ id: B })], total: 2 })],
  ]);
  await controller.init();
  streamFor(A)[0].emit("job", job({ id: A, progress: 70 }));
  streamFor(B)[0].emit("job", job({ id: B, status: "completed", progress: 100 }));
  assert.equal(store.get(A).progress, 70);
  assert.equal(store.get(B).status, "completed");
  assert.equal(streamFor(A)[0].closed, false);
  assert.equal(streamFor(B)[0].closed, true);
});

test("submitting a URL adds the job and subscribes to it", async () => {
  const created = job({ id: A, status: "pending", progress: 0, title: null });
  const { controller, store, api } = setup([["POST", "/downloads", response(201, created)]]);
  const result = await controller.submit("https://youtu.be/dQw4w9WgXcQ");
  assert.equal(result.ok, true);
  assert.equal(store.get(A).status, "pending");
  assert.equal(streamFor(A).length, 1);
  assert.deepEqual(api.fetch.calls[0].body, { url: "https://youtu.be/dQw4w9WgXcQ" });
});

test("invalid URLs are rejected without a request", async () => {
  const { controller, api } = setup([]);
  const result = await controller.submit("https://vimeo.com/1");
  assert.equal(result.ok, false);
  assert.match(result.message, /Only YouTube/);
  assert.equal(api.fetch.calls.length, 0);
});

test("backend rejections are reported", async () => {
  const { controller } = setup([["POST", "/downloads", response(422, { detail: "Invalid YouTube video id" })]]);
  const result = await controller.submit("https://www.youtube.com/watch?v=bad");
  assert.deepEqual(result, { ok: false, message: "Invalid YouTube video id" });
});

test("duplicate submissions are prevented while a request is pending", async () => {
  let release;
  const gate = new Promise((resolve) => (release = resolve));
  const { controller, api } = setup([
    ["POST", "/downloads", async () => (await gate, response(201, job({ id: A, status: "pending" })))],
  ]);
  const first = controller.submit("https://youtu.be/dQw4w9WgXcQ");
  const second = await controller.submit("https://youtu.be/dQw4w9WgXcQ");
  assert.equal(second.ok, false);
  release();
  assert.equal((await first).ok, true);
  assert.equal(api.fetch.calls.length, 1);
});

test("backend unavailable: submit fails gracefully and marks offline", async () => {
  const { controller } = setup([]);
  const statuses = [];
  controller.onStatus = (online) => statuses.push(online);
  const result = await controller.submit("https://youtu.be/dQw4w9WgXcQ");
  assert.equal(result.ok, false);
  assert.match(result.message, /Cannot reach the server/);
  assert.deepEqual(statuses, [false]);
  await assert.rejects(controller.init());
});

test("cancel asks for confirmation, calls DELETE and closes the stream", async () => {
  const cancelled = job({ id: A, status: "cancelled", completed_at: "2026-01-01T10:00:05Z" });
  const { controller, store, api, busy } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A })], total: 1 })],
    ["DELETE", `/downloads/${A}`, response(200, { id: A, action: "cancelled", job: cancelled })],
  ]);
  await controller.init();
  await controller.cancel(A);
  assert.equal(api.fetch.calls.at(-1).method, "DELETE");
  assert.equal(store.get(A).status, "cancelled");
  assert.equal(store.byCategory("failed")[0].id, A);
  assert.equal(streamFor(A)[0].closed, true);
  assert.deepEqual(busy, [[true, A], [false, A]]);
});

test("declining the confirmation does nothing", async () => {
  const { controller, api, store } = setup(
    [["GET", "/downloads", response(200, { downloads: [job({ id: A })], total: 1 })]],
    { confirm: async () => false },
  );
  await controller.init();
  await controller.cancel(A);
  await controller.remove(A);
  assert.equal(api.fetch.calls.filter((c) => c.method === "DELETE").length, 0);
  assert.equal(store.get(A).status, "downloading");
});

test("deleting a completed download removes it", async () => {
  const done = job({ id: A, status: "completed", progress: 100 });
  const { controller, store, notes } = setup([
    ["GET", "/downloads", response(200, { downloads: [done], total: 1 })],
    ["DELETE", `/downloads/${A}`, response(200, { id: A, action: "deleted", job: null })],
  ]);
  await controller.init();
  await controller.remove(A);
  assert.equal(store.has(A), false);
  assert.equal(notes.at(-1).message, "File deleted.");
});

test("deleting an already-removed job drops it locally", async () => {
  const { controller, store, notes } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A, status: "failed" })], total: 1 })],
    ["DELETE", `/downloads/${A}`, response(404, { detail: "not found" })],
  ]);
  await controller.init();
  await controller.remove(A);
  assert.equal(store.has(A), false);
  assert.equal(notes.at(-1).type, "info");
});

test("downloading a completed file checks availability first", async () => {
  const done = job({ id: A, status: "completed" });
  const { controller, downloads } = setup([
    ["GET", "/downloads", response(200, { downloads: [done], total: 1 })],
    ["HEAD", `/downloads/${A}/file`, response(200)],
  ]);
  await controller.init();
  await controller.downloadFile(A);
  assert.deepEqual(downloads, [`${BASE}downloads/${A}/file`]);
});

test("failed file downloads are reported and do not navigate", async () => {
  const done = job({ id: A, status: "completed" });
  const { controller, downloads, notes } = setup([
    ["GET", "/downloads", response(200, { downloads: [done], total: 1 })],
    ["HEAD", `/downloads/${A}/file`, response(409)],
  ]);
  await controller.init();
  await controller.downloadFile(A);
  assert.deepEqual(downloads, []);
  assert.match(notes.at(-1).message, /no longer available/);
});

test("SSE reconnect triggers a REST reconciliation", async () => {
  let list = [job({ id: A })];
  const { controller, store, api } = setup([
    ["GET", "/downloads", () => response(200, { downloads: list, total: list.length })],
  ]);
  await controller.init();
  const es = streamFor(A)[0];
  es.open();
  es.drop();
  list = [job({ id: A, status: "completed", progress: 100 })];
  es.open();
  await tick();
  assert.equal(api.fetch.calls.filter((c) => c.url.endsWith("/downloads")).length, 2);
  assert.equal(store.get(A).status, "completed");
  assert.equal(controller.subscriptions.has(A), false);
});

test("fatal SSE errors fall back to REST and drop missing jobs", async () => {
  const { controller, store } = setup([
    ["GET", "/downloads", response(200, { downloads: [job({ id: A })], total: 1 })],
    ["GET", `/downloads/${A}`, response(404, { detail: "not found" })],
  ]);
  await controller.init();
  streamFor(A)[0].fail();
  await tick();
  await tick();
  assert.equal(store.has(A), false);
  assert.equal(controller.subscriptions.size, 0);
});

test("refresh (a new controller) restores the job list from the server", async () => {
  const list = [job({ id: A, status: "completed" }), job({ id: B, status: "downloading" })];
  const routes = [["GET", "/downloads", response(200, { downloads: list, total: 2 })]];
  const first = setup(routes);
  await first.controller.init();
  first.controller.close();
  const second = setup(routes);
  await second.controller.init();
  assert.deepEqual(second.store.all().map((j) => j.id).sort(), [A, B]);
  assert.equal(second.controller.subscriptions.has(B), true);
});

test("dropped streams report a connection problem", async () => {
  const { controller } = setup([["GET", "/downloads", response(200, { downloads: [job({ id: A })], total: 1 })]]);
  let problems = 0;
  controller.onConnectionProblem = () => problems++;
  await controller.init();
  const es = streamFor(A)[0];
  es.open();
  es.drop();
  assert.equal(problems, 1);
});

/* -- ownership (admin "all users" view) ------------------------------------ */

test("admins can switch to every user's downloads with ?all=true", async () => {
  const mine = job({ id: A, status: "completed", owner: "root" });
  const theirs = job({ id: B, status: "completed", owner: "alice" });
  const { api, controller, store } = setup([
    ["GET", "/downloads", ({ url }) =>
      response(200, url.includes("all=true") ? { downloads: [mine, theirs], total: 2 } : { downloads: [mine], total: 1 })],
  ]);
  await controller.init();
  assert.deepEqual(store.all().map((j) => j.id), [A]);
  await controller.setShowAll(true);
  assert.deepEqual(store.all().map((j) => j.id).sort(), [A, B]);
  await controller.setShowAll(false);
  assert.deepEqual(store.all().map((j) => j.id), [A]);
  const urls = api.fetch.calls.map((c) => c.url);
  assert.equal(urls.filter((u) => u.endsWith("downloads?all=true")).length, 1);
});

test("deleting another user's video names the owner and removes it", async () => {
  const messages = [];
  const theirs = job({ id: B, status: "completed", title: "Clip", owner: "alice" });
  const { controller, store } = setup(
    [
      ["GET", "/downloads", response(200, { downloads: [theirs], total: 1 })],
      ["DELETE", `/downloads/${B}`, response(200, { id: B, action: "deleted", job: null })],
    ],
    { confirm: async (message) => (messages.push(message), true) },
  );
  controller.username = "root";
  await controller.init();
  await controller.remove(B);
  assert.equal(messages[0], `Delete alice's video "Clip"? This removes the file permanently.`);
  assert.equal(store.get(B), undefined);
});

test("cancelling another user's active download removes it from the list", async () => {
  const messages = [];
  const theirs = job({ id: B, status: "downloading", title: "Clip", owner: "alice" });
  const { controller, store } = setup(
    [
      ["GET", "/downloads", response(200, { downloads: [theirs], total: 1 })],
      ["DELETE", `/downloads/${B}`, response(200, { id: B, action: "deleted", job: null })],
    ],
    { confirm: async (message) => (messages.push(message), true) },
  );
  controller.username = "root";
  await controller.init();
  await controller.cancel(B);
  assert.match(messages[0], /alice's download "Clip"/);
  assert.equal(store.get(B), undefined);
  assert.equal(controller.subscriptions.has(B), false);
});

test("own downloads keep the usual confirmation text", async () => {
  const messages = [];
  const mine = job({ id: A, status: "completed", title: "Mine", owner: "root" });
  const { controller } = setup(
    [
      ["GET", "/downloads", response(200, { downloads: [mine], total: 1 })],
      ["DELETE", `/downloads/${A}`, response(200, { id: A, action: "deleted", job: null })],
    ],
    { confirm: async (message) => (messages.push(message), true) },
  );
  controller.username = "root";
  await controller.init();
  await controller.remove(A);
  assert.match(messages[0], /^Delete the downloaded file for "Mine"/);
});
