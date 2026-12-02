/**
 * Admin "Users" panel: list accounts, create them, change their role/status,
 * reset passwords and delete them.
 *
 * Hidden from non-admins; the server's 403 is the real protection.
 * UsersController holds the state and talks to the API (testable without a DOM);
 * UsersView renders it.
 */

import { ApiError } from "./api.js";
import { formatDateTime } from "./downloads.js";

export const MIN_PASSWORD_LENGTH = 8;
export const MAX_PASSWORD_LENGTH = 1024;
const USERNAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}$/;

/** Whether the signed-in account may see the Users panel. */
export function canManageUsers(status) {
  return Boolean(status && status.auth_enabled && status.authenticated && status.is_admin);
}

/** Client-side check of the create-user form (the server validates again). */
export function validateNewUser({ username = "", password = "", confirm = "" } = {}) {
  const name = username.trim();
  if (!USERNAME_RE.test(name)) {
    return {
      ok: false,
      field: "username",
      message: "Username must be 1-64 characters: letters, digits and . _ @ - (starting with a letter or digit).",
    };
  }
  const pw = validatePassword(password, confirm);
  if (!pw.ok) return pw;
  return { ok: true, username: name };
}

export function validatePassword(password = "", confirm = "") {
  if (password.length < MIN_PASSWORD_LENGTH) {
    return { ok: false, field: "password", message: `Password must be at least ${MIN_PASSWORD_LENGTH} characters long.` };
  }
  if (password.length > MAX_PASSWORD_LENGTH) {
    return { ok: false, field: "password", message: `Password must be at most ${MAX_PASSWORD_LENGTH} characters long.` };
  }
  if (password !== confirm) {
    return { ok: false, field: "confirm", message: "The passwords do not match." };
  }
  return { ok: true };
}

const errorMessage = (err, fallback) => (err instanceof ApiError ? err.message : fallback);

export class UsersController {
  /**
   * @param {object} deps
   * @param {import("./api.js").ApiClient} deps.api
   * @param {string|null} [deps.currentUsername]  the signed-in admin (cannot act on itself)
   * @param {(message: string, type?: string) => void} [deps.notify]
   * @param {(message: string, options?: object) => Promise<boolean>} [deps.confirm]
   * @param {(user: object) => Promise<string|null>} [deps.promptPassword]  new password or null
   */
  constructor({ api, currentUsername = null, notify, confirm, promptPassword }) {
    this.api = api;
    this.currentUsername = currentUsername;
    this.notify = notify || (() => {});
    this.confirm = confirm || (async () => true);
    this.promptPassword = promptPassword || (async () => null);
    this.users = [];
    this.error = "";
    this.loading = false;
    this.busy = new Set();
    this.listeners = new Set();
  }

  onChange(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  #changed() {
    for (const fn of this.listeners) {
      try {
        fn(this);
      } catch (err) {
        console.error("Users listener failed", err);
      }
    }
  }

  isSelf(user) {
    return Boolean(this.currentUsername) && user.username.toLowerCase() === this.currentUsername.toLowerCase();
  }

  get(id) {
    return this.users.find((u) => u.id === id) || null;
  }

  #replace(user) {
    const index = this.users.findIndex((u) => u.id === user.id);
    if (index >= 0) this.users[index] = user;
    else this.users.push(user);
    this.users.sort((a, b) => a.username.localeCompare(b.username, undefined, { sensitivity: "base" }));
  }

  async load() {
    this.loading = true;
    this.#changed();
    try {
      const users = await this.api.listUsers();
      this.users = [];
      users.forEach((u) => this.#replace(u));
      this.error = "";
    } catch (err) {
      this.error = errorMessage(err, "Could not load the users.");
    } finally {
      this.loading = false;
      this.#changed();
    }
  }

  /** Create an account. Returns {ok, message?, field?}; errors are also shown inline. */
  async create(form) {
    const check = validateNewUser(form);
    if (!check.ok) return check;
    try {
      const user = await this.api.createUser({
        username: check.username,
        password: form.password,
        isAdmin: Boolean(form.isAdmin),
      });
      this.#replace(user);
      this.error = "";
      this.#changed();
      this.notify(`User ${user.username} created.`, "success");
      return { ok: true, user };
    } catch (err) {
      const message = errorMessage(err, "Could not create the user.");
      return { ok: false, message, field: err?.status === 409 ? "username" : undefined };
    }
  }

  async #act(id, work) {
    if (this.busy.has(id)) return false;
    this.busy.add(id);
    this.error = "";
    this.#changed();
    try {
      await work();
      return true;
    } catch (err) {
      this.error = errorMessage(err, "The change could not be saved.");
      if (err?.status === 404) {
        this.users = this.users.filter((u) => u.id !== id);
      }
      return false;
    } finally {
      this.busy.delete(id);
      this.#changed();
    }
  }

  async #update(user, changes, done) {
    return this.#act(user.id, async () => {
      this.#replace(await this.api.updateUser(user.id, changes));
      this.notify(done, "success");
    });
  }

  setAdmin(id, isAdmin) {
    const user = this.get(id);
    if (!user) return Promise.resolve(false);
    return this.#update(user, { is_admin: isAdmin },
      isAdmin ? `${user.username} is now an admin.` : `${user.username} is no longer an admin.`);
  }

  async setActive(id, isActive) {
    const user = this.get(id);
    if (!user) return false;
    if (!isActive) {
      const ok = await this.confirm(
        `Disable ${user.username}? They are signed out immediately and cannot sign in until re-enabled.`,
        { confirmLabel: "Disable", danger: true },
      );
      if (!ok) return false;
    }
    return this.#update(user, { is_active: isActive },
      isActive ? `${user.username} is enabled.` : `${user.username} is disabled.`);
  }

  async resetPassword(id) {
    const user = this.get(id);
    if (!user) return false;
    const password = await this.promptPassword(user);
    if (!password) return false;
    return this.#act(id, async () => {
      await this.api.resetUserPassword(id, password);
      this.notify(`Password of ${user.username} reset. They have been signed out.`, "success");
    });
  }

  async remove(id) {
    const user = this.get(id);
    if (!user) return false;
    const ok = await this.confirm(
      `Delete ${user.username}? All of their downloads and files will be removed permanently.`,
      { confirmLabel: "Delete user", danger: true },
    );
    if (!ok) return false;
    return this.#act(id, async () => {
      await this.api.deleteUser(id);
      this.users = this.users.filter((u) => u.id !== id);
      this.notify(`User ${user.username} deleted.`, "success");
    });
  }
}

/* -------------------------------------------------------------------------- */
/* View                                                                        */
/* -------------------------------------------------------------------------- */

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function actionButton(label, action, { danger = false, disabled = false, title } = {}) {
  const button = el("button", `btn btn-ghost btn-small${danger ? " btn-danger" : ""}`, label);
  button.type = "button";
  button.dataset.action = action;
  button.disabled = disabled;
  if (title) button.title = title;
  return button;
}

/** Labels and actions for one row (pure, so it can be unit tested). */
export function describeUser(user, { self = false } = {}) {
  const badges = [];
  if (user.is_admin) badges.push("Admin");
  if (!user.is_active) badges.push("Disabled");
  if (self) badges.push("You");
  const lastLogin = user.last_login_at ? formatDateTime(user.last_login_at) : "Never";
  const active = user.active_downloads ?? 0;
  const actions = self
    ? [] // an admin cannot demote, disable or delete themselves (and a reset would sign them out)
    : [
        { action: user.is_admin ? "demote" : "promote", label: user.is_admin ? "Remove admin" : "Make admin" },
        { action: user.is_active ? "disable" : "enable", label: user.is_active ? "Disable" : "Enable" },
        { action: "password", label: "Reset password" },
        { action: "delete", label: "Delete", danger: true },
      ];
  return {
    role: user.is_admin ? "Admin" : "User",
    status: user.is_active ? "Active" : "Disabled",
    badges,
    lastLogin,
    activeDownloads: `${active} active download${active === 1 ? "" : "s"}`,
    actions,
  };
}

export class UsersView {
  /**
   * @param {object} els  {list, count, error, form, formError}
   * @param {UsersController} controller
   */
  constructor(els, controller) {
    this.els = els;
    this.controller = controller;
    els.list.addEventListener("click", (event) => this.#onClick(event));
    controller.onChange(() => this.render());
  }

  #onClick(event) {
    const button = event.target.closest("button[data-action]");
    if (!button || button.disabled) return;
    const row = button.closest("[data-user-id]");
    if (!row) return;
    const id = Number(row.dataset.userId);
    const c = this.controller;
    switch (button.dataset.action) {
      case "promote": c.setAdmin(id, true); break;
      case "demote": c.setAdmin(id, false); break;
      case "enable": c.setActive(id, true); break;
      case "disable": c.setActive(id, false); break;
      case "password": c.resetPassword(id); break;
      case "delete": c.remove(id); break;
      default: break;
    }
  }

  render() {
    const { list, count, error } = this.els;
    const c = this.controller;
    count.textContent = String(c.users.length);
    error.textContent = c.error || "";
    error.hidden = !c.error;
    list.setAttribute("aria-busy", c.loading ? "true" : "false");
    list.replaceChildren(...c.users.map((user) => this.#row(user)));
  }

  #row(user) {
    const c = this.controller;
    const self = c.isSelf(user);
    const info = describeUser(user, { self });
    const busy = c.busy.has(user.id);

    const li = el("li", `user-row${user.is_active ? "" : " is-disabled"}`);
    li.dataset.userId = String(user.id);

    const main = el("div", "user-main");
    const name = el("div", "user-row-name");
    name.append(el("strong", null, user.username));
    for (const badge of info.badges) {
      name.append(el("span", `badge badge--${badge.toLowerCase()}`, badge));
    }
    const meta = el("div", "user-row-meta");
    meta.append(
      el("span", null, `${info.role} · ${info.status}`),
      el("span", null, `Last login: ${info.lastLogin}`),
      el("span", null, info.activeDownloads),
    );
    main.append(name, meta);

    const actions = el("div", "user-actions");
    for (const a of info.actions) {
      actions.append(actionButton(a.label, a.action, { danger: a.danger, disabled: busy }));
    }
    li.append(main, actions);
    return li;
  }
}
