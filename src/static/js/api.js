/**
 * Backend API client: REST calls and Server-Sent Events subscriptions.
 *
 * This module never touches the DOM. Every failure is reported as an ApiError
 * so callers can show a meaningful message.
 */

export const TERMINAL_STATUSES = Object.freeze(["completed", "failed", "cancelled", "interrupted"]);
export const isTerminal = (status) => TERMINAL_STATUSES.includes(status);

export class ApiError extends Error {
  /**
   * @param {string} message  human readable message (safe to show to users)
   * @param {object} [opts]
   * @param {number} [opts.status]  HTTP status (0 when the request never got a response)
   * @param {"network"|"http"|"invalid"} [opts.kind]
   */
  constructor(message, { status = 0, kind = "http" } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.kind = kind;
  }

  get isNetwork() {
    return this.kind === "network";
  }

  get isNotFound() {
    return this.status === 404;
  }
}

/** Send the browser to the login page, keeping shared-link parameters. */
function defaultOnUnauthorized() {
  if (typeof location === "undefined" || typeof document === "undefined") return;
  const target = new URL("login", document.baseURI);
  target.search = location.search;
  location.assign(target.href);
}

/** API base URL, relative to the page so the app also works behind a path prefix. */
function defaultBaseUrl() {
  if (typeof document !== "undefined" && document.baseURI) {
    return new URL("api/", document.baseURI).href;
  }
  return "http://localhost/api/";
}

function isJob(value) {
  return (
    value !== null &&
    typeof value === "object" &&
    typeof value.id === "string" &&
    typeof value.status === "string" &&
    typeof value.url === "string"
  );
}

function isUser(value) {
  return (
    value !== null &&
    typeof value === "object" &&
    Number.isInteger(value.id) &&
    typeof value.username === "string" &&
    typeof value.is_admin === "boolean" &&
    typeof value.is_active === "boolean"
  );
}

function detailMessage(body) {
  if (!body || body.detail === undefined) return null;
  if (typeof body.detail === "string") return body.detail;
  // FastAPI request-validation errors: [{loc, msg, type}, ...]
  if (Array.isArray(body.detail) && body.detail.length && body.detail[0].msg) {
    return String(body.detail[0].msg);
  }
  return null;
}

const STATUS_MESSAGES = {
  401: "Your session has expired. Sign in again.",
  404: "The download no longer exists.",
  409: "The file is not available.",
  422: "The request was rejected.",
  429: "Too many downloads are queued. Wait for some to finish and try again.",
  403: "The server refused the request.",
  503: "The server is busy or shutting down. Try again shortly.",
};

export class ApiClient {
  /**
   * @param {object} [opts]
   * @param {string} [opts.baseUrl]  absolute URL of the API root, ending with "/"
   * @param {typeof fetch} [opts.fetchImpl]
   * @param {typeof EventSource} [opts.EventSourceImpl]
   * @param {number} [opts.timeoutMs]
   * @param {() => void} [opts.onUnauthorized]  called when a request needs a login
   *   (default: go to the login page)
   */
  constructor({ baseUrl, fetchImpl, EventSourceImpl, timeoutMs = 15000, onUnauthorized } = {}) {
    this.baseUrl = baseUrl || defaultBaseUrl();
    if (!this.baseUrl.endsWith("/")) this.baseUrl += "/";
    this.fetch = fetchImpl || globalThis.fetch.bind(globalThis);
    this.EventSource = EventSourceImpl || globalThis.EventSource;
    this.timeoutMs = timeoutMs;
    this.onUnauthorized = onUnauthorized || defaultOnUnauthorized;
  }

  url(path) {
    return new URL(path, this.baseUrl).href;
  }

  jobPath(id, suffix = "") {
    return `downloads/${encodeURIComponent(id)}${suffix}`;
  }

  /** Perform a request and return the parsed JSON body (or null for HEAD). */
  async request(method, path, body) {
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), this.timeoutMs) : null;
    const init = { method, headers: { Accept: "application/json" }, signal: controller?.signal };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }

    let response;
    try {
      response = await this.fetch(this.url(path), init);
    } catch (err) {
      const timedOut = err && err.name === "AbortError";
      throw new ApiError(
        timedOut ? "The server took too long to respond." : "Cannot reach the server. Check that it is running.",
        { kind: "network" },
      );
    } finally {
      if (timer) clearTimeout(timer);
    }

    // Auth endpoints report wrong credentials as 401 themselves.
    if (response.status === 401 && !path.startsWith("auth/")) this.onUnauthorized();

    if (method === "HEAD") {
      if (!response.ok) {
        throw new ApiError(STATUS_MESSAGES[response.status] || `Request failed (HTTP ${response.status}).`, {
          status: response.status,
        });
      }
      return null;
    }

    let data = null;
    const text = await response.text().catch(() => "");
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        if (response.ok) {
          throw new ApiError("The server sent an invalid response.", { status: response.status, kind: "invalid" });
        }
      }
    }

    if (!response.ok) {
      const message =
        detailMessage(data) || STATUS_MESSAGES[response.status] || `Request failed (HTTP ${response.status}).`;
      throw new ApiError(message, { status: response.status });
    }
    return data;
  }

  /** Own downloads; admins may pass {all: true} to list every user's (with `owner`). */
  async listDownloads({ all = false } = {}) {
    const data = await this.request("GET", all ? "downloads?all=true" : "downloads");
    if (!data || !Array.isArray(data.downloads) || !data.downloads.every(isJob)) {
      throw new ApiError("The server sent an invalid download list.", { kind: "invalid" });
    }
    return data.downloads;
  }

  async getDownload(id) {
    return this.#expectJob(await this.request("GET", this.jobPath(id)));
  }

  async createDownload(url) {
    return this.#expectJob(await this.request("POST", "downloads", { url }));
  }

  /** Cancel an active job or delete a finished one. Returns {id, action, job}. */
  async deleteDownload(id) {
    const data = await this.request("DELETE", this.jobPath(id));
    if (!data || (data.action !== "cancelled" && data.action !== "deleted")) {
      throw new ApiError("The server sent an invalid response.", { kind: "invalid" });
    }
    return data;
  }

  /** {auth_enabled, authenticated, username, is_admin, setup_required} */
  async authStatus() {
    const data = await this.request("GET", "auth/status");
    if (!data || typeof data.authenticated !== "boolean") {
      throw new ApiError("The server sent an invalid response.", { kind: "invalid" });
    }
    return data;
  }

  async login(username, password) {
    return this.request("POST", "auth/login", { username, password });
  }

  /** Create the first account (only while none exists); also signs in. */
  async setup(username, password) {
    return this.request("POST", "auth/setup", { username, password });
  }

  async logout() {
    await this.request("POST", "auth/logout");
  }

  /* -- user management (admin only; the server answers 403 otherwise) -- */

  userPath(id, suffix = "") {
    return `users/${encodeURIComponent(id)}${suffix}`;
  }

  /** [{id, username, is_admin, is_active, created_at, last_login_at, active_downloads}] */
  async listUsers() {
    const data = await this.request("GET", "users");
    if (!data || !Array.isArray(data.users) || !data.users.every(isUser)) {
      throw new ApiError("The server sent an invalid user list.", { kind: "invalid" });
    }
    return data.users;
  }

  async createUser({ username, password, isAdmin = false }) {
    return this.#expectUser(await this.request("POST", "users", { username, password, is_admin: Boolean(isAdmin) }));
  }

  /** @param {{is_admin?: boolean, is_active?: boolean}} changes */
  async updateUser(id, changes) {
    return this.#expectUser(await this.request("PATCH", this.userPath(id), changes));
  }

  /** Set a new password; the user's sessions are signed out. */
  async resetUserPassword(id, password) {
    await this.request("POST", this.userPath(id, "/password"), { password });
  }

  /** Delete the account, its sessions and its downloads. */
  async deleteUser(id) {
    await this.request("DELETE", this.userPath(id));
  }

  async health() {
    const data = await this.request("GET", "health");
    if (!data || typeof data.status !== "string") {
      throw new ApiError("The server sent an invalid health report.", { kind: "invalid" });
    }
    return data;
  }

  fileUrl(id) {
    return this.url(this.jobPath(id, "/file"));
  }

  /** Check that a completed file can be downloaded (throws ApiError otherwise). */
  async checkFile(id) {
    await this.request("HEAD", this.jobPath(id, "/file"));
    return this.fileUrl(id);
  }

  /** URL of the built-in player stream (works while downloading when job.streamable). */
  streamUrl(id) {
    return this.url(this.jobPath(id, "/stream"));
  }

  eventsUrl(id) {
    return this.url(this.jobPath(id, "/events"));
  }

  /**
   * Subscribe to a job's progress events.
   * @param {string} id
   * @param {object} handlers  {onJob(job), onDeleted(id), onOpen(), onReconnect(), onDisconnect(), onError(info)}
   * @returns {JobSubscription}
   */
  subscribe(id, handlers = {}) {
    return new JobSubscription(this, id, handlers);
  }

  #expectUser(data) {
    if (!isUser(data)) {
      throw new ApiError("The server sent an invalid response.", { kind: "invalid" });
    }
    return data;
  }

  #expectJob(data) {
    if (!isJob(data)) {
      throw new ApiError("The server sent an invalid response.", { kind: "invalid" });
    }
    return data;
  }
}

/**
 * One EventSource per job. The browser reconnects automatically after network
 * hiccups; if the connection is closed for good (HTTP error, server restart
 * returning 404, ...) we retry ourselves with exponential backoff and let the
 * owner reconcile its state through the REST API.
 */
export class JobSubscription {
  constructor(api, id, handlers, { minRetryMs = 2000, maxRetryMs = 30000 } = {}) {
    this.api = api;
    this.id = id;
    this.handlers = handlers;
    this.minRetryMs = minRetryMs;
    this.maxRetryMs = maxRetryMs;
    this.retryMs = minRetryMs;
    this.closed = false;
    this.source = null;
    this.retryTimer = null;
    this.hadConnection = false;
    this.connected = false;
    this.#connect();
  }

  #emit(name, ...args) {
    const fn = this.handlers[name];
    if (typeof fn === "function") {
      try {
        fn(...args);
      } catch (err) {
        console.error(`Subscription handler ${name} failed`, err);
      }
    }
  }

  #connect() {
    if (this.closed) return;
    const ES = this.api.EventSource;
    if (!ES) {
      this.#emit("onError", { fatal: true, reason: "unsupported" });
      return;
    }
    const source = new ES(this.api.eventsUrl(this.id));
    this.source = source;

    source.onopen = () => {
      this.retryMs = this.minRetryMs;
      this.connected = true;
      if (this.hadConnection) this.#emit("onReconnect");
      else this.#emit("onOpen");
      this.hadConnection = true;
    };

    source.addEventListener("job", (event) => {
      let job;
      try {
        job = JSON.parse(event.data);
      } catch {
        return; // ignore malformed events; the next one carries the full state again
      }
      if (!isJob(job) || job.id !== this.id) return;
      this.#emit("onJob", job);
      if (isTerminal(job.status)) this.close();
    });

    source.addEventListener("deleted", () => {
      this.#emit("onDeleted", this.id);
      this.close();
    });

    source.onerror = () => {
      if (this.closed) return;
      const wasConnected = this.connected;
      this.connected = false;
      const CLOSED = ES.CLOSED ?? 2;
      if (source.readyState === CLOSED) {
        // The browser gave up (HTTP error or wrong content type): retry later.
        source.close();
        this.#emit("onError", { fatal: false, reason: "closed" });
        this.#scheduleRetry();
      } else {
        // Connection lost (or a reconnection attempt failed); the browser retries.
        this.#emit("onDisconnect", { wasConnected });
      }
    };
  }

  #scheduleRetry() {
    if (this.closed || this.retryTimer) return;
    const delay = this.retryMs;
    this.retryMs = Math.min(this.retryMs * 2, this.maxRetryMs);
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.#connect();
    }, delay);
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    this.retryTimer = null;
    if (this.source) this.source.close();
    this.source = null;
  }
}
