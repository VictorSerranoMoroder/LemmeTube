import { test } from "node:test";
import assert from "node:assert/strict";

import { ApiClient } from "../../src/static/js/api.js";
import {
  dashboardUrl,
  loginErrorMessage,
  stripCredentials,
  validateCredentials,
} from "../../src/static/js/login.js";
import { mockFetch, response } from "./helpers.mjs";

const BASE = "http://test.local/app/api/";

test("validates the login form", () => {
  assert.equal(validateCredentials({ username: " ", password: "x" }, false), "Enter your username.");
  assert.equal(validateCredentials({ username: "a", password: "" }, false), "Enter your password.");
  assert.equal(validateCredentials({ username: "a", password: "x" }, false), null);
});

test("account creation needs a long, confirmed password", () => {
  assert.match(validateCredentials({ username: "a", password: "short", confirm: "short" }, true), /at least 8/);
  assert.match(validateCredentials({ username: "a", password: "longenough", confirm: "other" }, true), /match/);
  assert.equal(validateCredentials({ username: "a", password: "longenough", confirm: "longenough" }, true), null);
});

test("returns to the dashboard keeping shared-link parameters", () => {
  assert.equal(dashboardUrl(""), "./");
  assert.equal(dashboardUrl("?url=x"), "./?url=x");
});

test("credentials never survive in the URL", () => {
  assert.equal(stripCredentials("?username=a&password=secret"), "");
  assert.equal(stripCredentials("?url=x&Password=secret&password-confirm=s"), "?url=x");
  assert.equal(stripCredentials("?url=x"), "?url=x");
  assert.equal(dashboardUrl("?username=a&password=secret&url=x&error=invalid"), "./?url=x");
});

test("shows errors reported by the form fallback", () => {
  assert.equal(loginErrorMessage(""), "");
  assert.match(loginErrorMessage("?error=invalid"), /Invalid username or password/);
  assert.match(loginErrorMessage("?error=throttled"), /Too many/);
  assert.equal(loginErrorMessage("?error=whatever"), "Sign-in failed.");
});

test("a 401 from the API triggers the login redirect", async () => {
  let redirects = 0;
  const api = new ApiClient({
    baseUrl: BASE,
    fetchImpl: mockFetch([["GET", "/downloads", response(401, { detail: "Authentication required." })]]),
    onUnauthorized: () => redirects++,
  });
  await assert.rejects(api.listDownloads(), (err) => err.status === 401);
  assert.equal(redirects, 1);
});

test("wrong credentials do not trigger the redirect", async () => {
  let redirects = 0;
  const api = new ApiClient({
    baseUrl: BASE,
    fetchImpl: mockFetch([["POST", "/auth/login", response(401, { detail: "Invalid username or password" })]]),
    onUnauthorized: () => redirects++,
  });
  await assert.rejects(api.login("a", "b"), /Invalid username or password/);
  assert.equal(redirects, 0);
});

test("auth endpoints", async () => {
  const fetchImpl = mockFetch([
    ["GET", "/auth/status", response(200, { auth_enabled: true, authenticated: false, setup_required: true })],
    ["POST", "/auth/setup", response(201, { username: "alice" })],
    ["POST", "/auth/logout", response(204)],
  ]);
  const api = new ApiClient({ baseUrl: BASE, fetchImpl });
  assert.equal((await api.authStatus()).setup_required, true);
  assert.deepEqual(await api.setup("alice", "longenough"), { username: "alice" });
  assert.deepEqual(fetchImpl.calls[1].body, { username: "alice", password: "longenough" });
  await api.logout();
  assert.equal(fetchImpl.calls[2].url, "http://test.local/app/api/auth/logout");
});
