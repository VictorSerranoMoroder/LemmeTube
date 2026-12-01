import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

import { ApiClient, ApiError } from "../../src/static/js/api.js";
import { FakeEventSource, job, mockFetch, response } from "./helpers.mjs";

const BASE = "http://test.local/app/api/";
const client = (routes) =>
  new ApiClient({ baseUrl: BASE, fetchImpl: mockFetch(routes), EventSourceImpl: FakeEventSource });

beforeEach(() => FakeEventSource.reset());

test("lists downloads relative to the configured base URL", async () => {
  const api = client([["GET", "/app/api/downloads", response(200, { downloads: [job()], total: 1 })]]);
  const jobs = await api.listDownloads();
  assert.equal(jobs.length, 1);
  assert.equal(api.fetch.calls[0].url, "http://test.local/app/api/downloads");
});

test("creates a download with a JSON body", async () => {
  const created = job({ status: "pending", progress: 0 });
  const api = client([["POST", "/downloads", response(201, created)]]);
  const result = await api.createDownload("https://youtu.be/dQw4w9WgXcQ");
  assert.deepEqual(result, created);
  assert.deepEqual(api.fetch.calls[0].body, { url: "https://youtu.be/dQw4w9WgXcQ" });
});

test("surfaces backend validation messages", async () => {
  const api = client([["POST", "/downloads", response(422, { detail: "Only YouTube URLs are supported" })]]);
  await assert.rejects(api.createDownload("https://vimeo.com/1"), (err) => {
    assert.ok(err instanceof ApiError);
    assert.equal(err.status, 422);
    assert.equal(err.message, "Only YouTube URLs are supported");
    return true;
  });
});

test("handles FastAPI validation error arrays", async () => {
  const api = client([["POST", "/downloads", response(422, { detail: [{ msg: "Field required", loc: ["body"] }] })]]);
  await assert.rejects(api.createDownload(""), /Field required/);
});

test("network failures become ApiError(kind=network)", async () => {
  const api = client([]);
  await assert.rejects(api.listDownloads(), (err) => err instanceof ApiError && err.isNetwork && err.status === 0);
});

test("invalid JSON and wrong shapes are rejected", async () => {
  let api = client([["GET", "/downloads", response(200, undefined, { raw: "<html>proxy error</html>" })]]);
  await assert.rejects(api.listDownloads(), (err) => err.kind === "invalid");
  api = client([["GET", "/downloads", response(200, { items: [] })]]);
  await assert.rejects(api.listDownloads(), (err) => err.kind === "invalid");
  api = client([["GET", "/downloads/" + "a".repeat(32), response(200, { foo: 1 })]]);
  await assert.rejects(api.getDownload("a".repeat(32)), (err) => err.kind === "invalid");
});

test("HTTP errors without a body use generic messages", async () => {
  const api = client([["GET", "/downloads", response(502, undefined, { raw: "Bad gateway" })]]);
  await assert.rejects(api.listDownloads(), (err) => err.status === 502 && /HTTP 502/.test(err.message));
});

test("missing jobs report isNotFound", async () => {
  const api = client([["GET", "/downloads/x", response(404, { detail: "Download 'x' not found" })]]);
  await assert.rejects(api.getDownload("x"), (err) => err.isNotFound);
});

test("delete validates the action", async () => {
  const id = "a".repeat(32);
  let api = client([["DELETE", `/downloads/${id}`, response(200, { id, action: "deleted", job: null })]]);
  assert.equal((await api.deleteDownload(id)).action, "deleted");
  api = client([["DELETE", `/downloads/${id}`, response(200, { id })]]);
  await assert.rejects(api.deleteDownload(id), (err) => err.kind === "invalid");
});

test("checkFile uses HEAD and reports unavailable files", async () => {
  const id = "a".repeat(32);
  let api = client([["HEAD", `/downloads/${id}/file`, response(200)]]);
  assert.equal(await api.checkFile(id), `${BASE}downloads/${id}/file`);
  assert.equal(api.fetch.calls[0].method, "HEAD");
  api = client([["HEAD", `/downloads/${id}/file`, response(409)]]);
  await assert.rejects(api.checkFile(id), (err) => err.status === 409 && /not available/.test(err.message));
});

test("ids are URL-encoded", () => {
  const api = client([]);
  assert.equal(api.fileUrl("../x y"), `${BASE}downloads/..%2Fx%20y/file`);
});

/* ---- SSE subscriptions ---------------------------------------------------- */

test("subscription delivers job events and closes on terminal status", () => {
  const api = client([]);
  const received = [];
  const sub = api.subscribe("a".repeat(32), { onJob: (j) => received.push(j) });
  const es = FakeEventSource.last();
  assert.equal(es.url, `${BASE}downloads/${"a".repeat(32)}/events`);
  es.open();
  es.emit("job", job({ progress: 50 }));
  es.emit("job", "not json"); // ignored
  es.emit("job", job({ id: "b".repeat(32) })); // other job: ignored
  assert.equal(received.length, 1);
  assert.equal(sub.closed, false);
  es.emit("job", job({ status: "completed", progress: 100 }));
  assert.equal(received.length, 2);
  assert.equal(sub.closed, true);
  assert.equal(es.closed, true);
});

test("subscription closes on failure, cancellation and deletion", () => {
  const api = client([]);
  for (const status of ["failed", "cancelled"]) {
    const sub = api.subscribe("a".repeat(32), {});
    FakeEventSource.last().emit("job", job({ status }));
    assert.equal(sub.closed, true, status);
  }
  let deleted = null;
  const sub = api.subscribe("a".repeat(32), { onDeleted: (id) => (deleted = id) });
  FakeEventSource.last().emit("deleted", { id: "a".repeat(32) });
  assert.equal(deleted, "a".repeat(32));
  assert.equal(sub.closed, true);
});

test("transient drops report disconnect then reconnect", () => {
  const api = client([]);
  const events = [];
  api.subscribe("a".repeat(32), {
    onOpen: () => events.push("open"),
    onDisconnect: () => events.push("disconnect"),
    onReconnect: () => events.push("reconnect"),
  });
  const es = FakeEventSource.last();
  es.open();
  es.drop();
  es.open(); // the browser reconnected the same EventSource
  assert.deepEqual(events, ["open", "disconnect", "reconnect"]);
  assert.equal(FakeEventSource.instances.length, 1);
});

test("fatal stream errors retry with backoff until closed", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const api = client([]);
  const errors = [];
  const sub = new (await import("../../src/static/js/api.js")).JobSubscription(
    api,
    "a".repeat(32),
    { onError: (info) => errors.push(info) },
    { minRetryMs: 100, maxRetryMs: 400 },
  );
  FakeEventSource.last().fail();
  assert.equal(errors.length, 1);
  assert.equal(FakeEventSource.instances.length, 1);
  t.mock.timers.tick(100);
  assert.equal(FakeEventSource.instances.length, 2);
  FakeEventSource.last().fail();
  t.mock.timers.tick(100);
  assert.equal(FakeEventSource.instances.length, 2, "backoff doubled");
  t.mock.timers.tick(100);
  assert.equal(FakeEventSource.instances.length, 3);
  FakeEventSource.last().fail();
  sub.close();
  t.mock.timers.tick(1000);
  assert.equal(FakeEventSource.instances.length, 3, "no retry after close");
});
