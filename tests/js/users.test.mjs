import { test } from "node:test";
import assert from "node:assert/strict";

import { ApiClient } from "../../src/static/js/api.js";
import {
  UsersController,
  canManageUsers,
  describeUser,
  validateNewUser,
  validatePassword,
} from "../../src/static/js/users.js";
import { mockFetch, response } from "./helpers.mjs";

const BASE = "http://test.local/api/";

function user(overrides = {}) {
  return {
    id: 2,
    username: "alice",
    is_admin: false,
    is_active: true,
    created_at: "2026-01-01T10:00:00Z",
    last_login_at: null,
    active_downloads: 0,
    ...overrides,
  };
}

const ROOT = user({ id: 1, username: "root", is_admin: true, last_login_at: "2026-01-02T10:00:00Z" });

function setup(routes, { confirm = async () => true, promptPassword = async () => null } = {}) {
  const fetchImpl = mockFetch(routes);
  const unauthorized = [];
  const api = new ApiClient({ baseUrl: BASE, fetchImpl, onUnauthorized: () => unauthorized.push(true) });
  const notes = [];
  const confirms = [];
  const controller = new UsersController({
    api,
    currentUsername: "root",
    notify: (message, type) => notes.push({ message, type }),
    confirm: async (message, options) => {
      confirms.push({ message, options });
      return confirm(message, options);
    },
    promptPassword,
  });
  return { api, controller, notes, confirms, fetchImpl, unauthorized };
}

const listRoute = (users) => ["GET", "/api/users", response(200, { users, total: users.length })];

/* -- visibility ----------------------------------------------------------- */

test("the Users panel is only for signed-in admins with auth enabled", () => {
  assert.equal(canManageUsers({ auth_enabled: true, authenticated: true, is_admin: true }), true);
  assert.equal(canManageUsers({ auth_enabled: true, authenticated: true, is_admin: false }), false);
  assert.equal(canManageUsers({ auth_enabled: true, authenticated: false, is_admin: true }), false);
  assert.equal(canManageUsers({ auth_enabled: false, authenticated: true, is_admin: true }), false);
  assert.equal(canManageUsers(null), false);
});

test("the dashboard markup keeps the Users panel and admin controls hidden by default", async () => {
  const { readFile } = await import("node:fs/promises");
  const html = await readFile(new URL("../../src/static/index.html", import.meta.url), "utf8");
  assert.match(html, /<section[^>]*id="users-panel"[^>]*hidden/);
  assert.match(html, /id="users-button"[^>]*hidden|<button[^>]*id="users-button"[\s\S]*?hidden>/);
  assert.match(html, /id="admin-badge"[^>]*hidden/);
  for (const name of ["username", "password", "confirm", "is_admin"]) {
    assert.match(html, new RegExp(`name="${name}"`));
  }
});

/* -- validation ----------------------------------------------------------- */

test("validates the create-user form", () => {
  assert.equal(validateNewUser({ username: " bob ", password: "longenough", confirm: "longenough" }).username, "bob");
  assert.equal(validateNewUser({ username: "bad name", password: "longenough", confirm: "longenough" }).field, "username");
  assert.equal(validateNewUser({ username: "", password: "longenough", confirm: "longenough" }).field, "username");
  assert.equal(validateNewUser({ username: "bob", password: "short", confirm: "short" }).field, "password");
  const mismatch = validateNewUser({ username: "bob", password: "longenough", confirm: "different1" });
  assert.equal(mismatch.field, "confirm");
  assert.match(mismatch.message, /do not match/);
  assert.equal(validatePassword("x".repeat(1025), "x".repeat(1025)).ok, false);
});

/* -- row description ------------------------------------------------------ */

test("describes rows: role, status, last login, active downloads and actions", () => {
  const plain = describeUser(user({ active_downloads: 1 }));
  assert.equal(plain.role, "User");
  assert.equal(plain.status, "Active");
  assert.equal(plain.lastLogin, "Never");
  assert.equal(plain.activeDownloads, "1 active download");
  assert.deepEqual(plain.actions.map((a) => a.action), ["promote", "disable", "password", "delete"]);

  const admin = describeUser(user({ is_admin: true, is_active: false, active_downloads: 3 }));
  assert.deepEqual(admin.badges, ["Admin", "Disabled"]);
  assert.equal(admin.activeDownloads, "3 active downloads");
  assert.deepEqual(admin.actions.map((a) => a.action), ["demote", "enable", "password", "delete"]);

  const self = describeUser(ROOT, { self: true });
  assert.ok(self.badges.includes("You"));
  assert.deepEqual(self.actions, [], "no self-demote / disable / delete");
});

/* -- controller ----------------------------------------------------------- */

test("loads and sorts users", async () => {
  const { controller } = setup([listRoute([user({ id: 3, username: "zed" }), ROOT, user()])]);
  await controller.load();
  assert.deepEqual(controller.users.map((u) => u.username), ["alice", "root", "zed"]);
  assert.equal(controller.error, "");
  assert.equal(controller.isSelf(ROOT), true);
  assert.equal(controller.isSelf(controller.get(2)), false);
});

test("a 403 while loading is shown inline", async () => {
  const { controller } = setup([["GET", "/api/users", response(403, { detail: "Administrator access required" })]]);
  await controller.load();
  assert.equal(controller.error, "Administrator access required");
  assert.deepEqual(controller.users, []);
});

test("a 401 (session revoked) sends the admin to the login page", async () => {
  const { controller, unauthorized } = setup([["GET", "/api/users", response(401, { detail: "Authentication required." })]]);
  await controller.load();
  assert.equal(unauthorized.length, 1);
});

test("creates a user and posts the right payload", async () => {
  const created = user({ id: 5, username: "bob", is_admin: true });
  const { controller, fetchImpl, notes } = setup([listRoute([ROOT]), ["POST", "/api/users", response(201, created)]]);
  await controller.load();
  const result = await controller.create({ username: "bob", password: "longenough", confirm: "longenough", isAdmin: true });
  assert.equal(result.ok, true);
  const post = fetchImpl.calls.find((c) => c.method === "POST");
  assert.deepEqual(post.body, { username: "bob", password: "longenough", is_admin: true });
  assert.deepEqual(controller.users.map((u) => u.username), ["bob", "root"]);
  assert.equal(notes.at(-1).type, "success");
});

test("invalid forms never reach the server", async () => {
  const { controller, fetchImpl } = setup([]);
  const result = await controller.create({ username: "bob", password: "longenough", confirm: "nope" });
  assert.equal(result.ok, false);
  assert.equal(result.field, "confirm");
  assert.equal(fetchImpl.calls.length, 0);
});

test("a duplicate username shows the server error for the username field", async () => {
  const { controller } = setup([["POST", "/api/users", response(409, { detail: "A user with that name already exists" })]]);
  const result = await controller.create({ username: "root", password: "longenough", confirm: "longenough" });
  assert.deepEqual(result, { ok: false, message: "A user with that name already exists", field: "username" });
});

test("promote / demote / enable / disable send PATCH and update the row", async () => {
  let current = user();
  const { controller, fetchImpl, confirms } = setup([
    listRoute([ROOT, current]),
    ["PATCH", "/api/users/2", ({ init }) => {
      current = { ...current, ...JSON.parse(init.body) };
      return response(200, current);
    }],
  ]);
  await controller.load();
  assert.equal(await controller.setAdmin(2, true), true);
  assert.equal(controller.get(2).is_admin, true);
  assert.equal(await controller.setAdmin(2, false), true);
  assert.equal(controller.get(2).is_admin, false);
  assert.equal(await controller.setActive(2, false), true);
  assert.equal(controller.get(2).is_active, false);
  assert.equal(confirms.length, 1, "disabling asks for confirmation");
  assert.match(confirms[0].message, /signed out/);
  assert.equal(await controller.setActive(2, true), true);
  assert.equal(controller.get(2).is_active, true);
  const patches = fetchImpl.calls.filter((c) => c.method === "PATCH").map((c) => c.body);
  assert.deepEqual(patches, [{ is_admin: true }, { is_admin: false }, { is_active: false }, { is_active: true }]);
});

test("declining the disable confirmation sends nothing", async () => {
  const { controller, fetchImpl } = setup([listRoute([ROOT, user()])], { confirm: async () => false });
  await controller.load();
  assert.equal(await controller.setActive(2, false), false);
  assert.equal(fetchImpl.calls.filter((c) => c.method === "PATCH").length, 0);
});

test("last-admin violations are shown inline", async () => {
  const { controller } = setup([
    listRoute([ROOT, user({ is_admin: true })]),
    ["PATCH", "/api/users/2", response(409, { detail: "There must always be at least one active admin." })],
  ]);
  await controller.load();
  assert.equal(await controller.setAdmin(2, false), false);
  assert.equal(controller.error, "There must always be at least one active admin.");
  assert.equal(controller.get(2).is_admin, true, "row unchanged");
  assert.equal(controller.busy.size, 0);
});

test("reset password prompts, posts the new password and can be cancelled", async () => {
  const answers = ["brand new password", null];
  const { controller, fetchImpl, notes } = setup(
    [listRoute([ROOT, user()]), ["POST", "/api/users/2/password", response(204)]],
    { promptPassword: async () => answers.shift() },
  );
  await controller.load();
  assert.equal(await controller.resetPassword(2), true);
  const posts = fetchImpl.calls.filter((c) => c.method === "POST");
  assert.deepEqual(posts.map((c) => c.body), [{ password: "brand new password" }]);
  assert.match(notes.at(-1).message, /signed out/);
  assert.equal(await controller.resetPassword(2), false);
  assert.equal(fetchImpl.calls.filter((c) => c.method === "POST").length, 1);
});

test("delete confirms that downloads are removed, then removes the row", async () => {
  const { controller, confirms, fetchImpl } = setup([listRoute([ROOT, user()]), ["DELETE", "/api/users/2", response(204)]]);
  await controller.load();
  assert.equal(await controller.remove(2), true);
  assert.match(confirms[0].message, /Delete alice\?/);
  assert.match(confirms[0].message, /downloads/);
  assert.equal(confirms[0].options.danger, true);
  assert.equal(fetchImpl.calls.filter((c) => c.method === "DELETE").length, 1);
  assert.deepEqual(controller.users.map((u) => u.username), ["root"]);
});

test("cancelled delete keeps the user; a 404 drops the stale row", async () => {
  let ok = false;
  const { controller, fetchImpl } = setup(
    [listRoute([ROOT, user()]), ["DELETE", "/api/users/2", response(404, { detail: "User not found" })]],
    { confirm: async () => ok },
  );
  await controller.load();
  assert.equal(await controller.remove(2), false);
  assert.equal(fetchImpl.calls.filter((c) => c.method === "DELETE").length, 0);
  ok = true;
  assert.equal(await controller.remove(2), false);
  assert.equal(controller.error, "User not found");
  assert.deepEqual(controller.users.map((u) => u.username), ["root"]);
});

test("change listeners fire on load", async () => {
  const { controller } = setup([listRoute([ROOT])]);
  let calls = 0;
  controller.onChange(() => calls++);
  await controller.load();
  assert.ok(calls >= 2);
});
