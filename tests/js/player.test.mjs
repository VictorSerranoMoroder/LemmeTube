import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

import { ApiClient, isTerminal } from "../../src/static/js/api.js";
import { DownloadController } from "../../src/static/js/app.js";
import { DownloadStore, categoryOf, statusLabel } from "../../src/static/js/downloads.js";
import { FakeEventSource, job, mockFetch, response } from "./helpers.mjs";

const BASE = "http://test.local/api/";
const A = "a".repeat(32);

function setup(routes) {
  const fetchImpl = mockFetch(routes);
  const api = new ApiClient({ baseUrl: BASE, fetchImpl, EventSourceImpl: FakeEventSource });
  const store = new DownloadStore();
  const notes = [];
  const players = [];
  const controller = new DownloadController({
    api,
    store,
    notify: (message, type) => notes.push({ message, type }),
    openPlayer: (source) => players.push(source),
  });
  return { api, store, controller, notes, players, fetchImpl };
}

beforeEach(() => FakeEventSource.reset());

test("interrupted jobs are terminal and listed with failed ones", () => {
  const j = job({ status: "interrupted", error: "The download was interrupted." });
  assert.equal(isTerminal("interrupted"), true);
  assert.equal(categoryOf(j), "failed");
  assert.equal(statusLabel(j), "Interrupted");
  const store = new DownloadStore();
  store.upsert(j);
  // A late "downloading" snapshot must not resurrect it.
  assert.equal(store.upsert(job({ status: "downloading" })), false);
});

test("interrupted jobs from the server are not subscribed to", async () => {
  const list = [job({ id: A, status: "interrupted" })];
  const { controller } = setup([["GET", "/downloads", response(200, { downloads: list, total: 1 })]]);
  await controller.init();
  assert.equal(controller.subscriptions.size, 0);
});

test("play opens the live stream once the job is streamable", async () => {
  const { controller, store, players, notes } = setup([]);
  store.upsert(job({ id: A, status: "downloading", streamable: false }));
  assert.equal(controller.play(A), false);
  assert.equal(players.length, 0);
  assert.match(notes[0].message, /cannot be played yet/);

  store.upsert(job({ id: A, status: "downloading", streamable: true, progress: 50 }));
  assert.equal(controller.play(A), true);
  assert.deepEqual(players[0], {
    id: A,
    url: `${BASE}downloads/${A}/stream`,
    title: "Test Video",
    live: true,
    thumbnail: "https://i.ytimg.com/vi/x/hq.jpg",
  });
});

test("play on a completed job uses the seekable stream", () => {
  const { controller, store, players } = setup([]);
  store.upsert(job({ id: A, status: "completed", streamable: true, progress: 100 }));
  assert.equal(controller.play(A), true);
  assert.equal(players[0].live, false);
  assert.equal(controller.play("missing"), false);
});

test("retry submits the original URL as a new download", async () => {
  const created = job({ id: "b".repeat(32), status: "pending" });
  const { controller, store, fetchImpl } = setup([["POST", "/downloads", response(201, created)]]);
  store.upsert(job({ id: A, status: "interrupted" }));
  const result = await controller.retry(A);
  assert.equal(result.ok, true);
  const post = fetchImpl.calls.find((c) => c.method === "POST");
  assert.deepEqual(post.body, { url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ" });
  assert.ok(store.get("b".repeat(32)));
  assert.ok(store.get(A), "the old entry stays in the history");
});

test("queue-full responses are shown to the user", async () => {
  const { controller, notes, store } = setup([
    ["POST", "/downloads", response(429, { detail: "Too many downloads in progress (20)." })],
  ]);
  store.upsert(job({ id: A, status: "failed" }));
  const result = await controller.retry(A);
  assert.equal(result.ok, false);
  assert.match(notes.at(-1).message, /Too many downloads/);
});
