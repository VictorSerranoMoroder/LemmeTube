// Test doubles for the browser APIs used by the frontend modules.

export function job(overrides = {}) {
  return {
    id: "a".repeat(32),
    url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    status: "downloading",
    title: "Test Video",
    thumbnail: "https://i.ytimg.com/vi/x/hq.jpg",
    filename: null,
    file_size: null,
    created_at: "2026-01-01T10:00:00Z",
    started_at: "2026-01-01T10:00:01Z",
    completed_at: null,
    progress: 42,
    downloaded_bytes: 42,
    total_bytes: 100,
    speed: 1024,
    eta: 3,
    error: null,
    ...overrides,
  };
}

/** Minimal Response stand-in. */
export function response(status, body, { raw } = {}) {
  const text = raw !== undefined ? raw : body === undefined ? "" : JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
  };
}

/**
 * Mock fetch: routes is a list of [method, pathSuffix, handler|response].
 * Unmatched requests reject like a network failure.
 */
export function mockFetch(routes) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const method = init.method || "GET";
    calls.push({ url, method, body: init.body ? JSON.parse(init.body) : undefined });
    const path = new URL(url).pathname;
    for (const [m, suffix, result] of routes) {
      if (m === method && path.endsWith(suffix)) {
        const value = typeof result === "function" ? await result({ url, method, init }) : result;
        if (value instanceof Error) throw value;
        return value;
      }
    }
    throw new TypeError("Failed to fetch");
  };
  fetchImpl.calls = calls;
  return fetchImpl;
}

/** Controllable EventSource double. */
export class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeEventSource.CONNECTING;
    this.listeners = {};
    this.closed = false;
    this.onopen = null;
    this.onerror = null;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }

  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }

  // -- test controls --
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.({});
  }

  emit(type, data) {
    const payload = typeof data === "string" ? data : JSON.stringify(data);
    for (const fn of this.listeners[type] || []) fn({ data: payload });
  }

  /** Network drop: browser will reconnect by itself. */
  drop() {
    this.readyState = FakeEventSource.CONNECTING;
    this.onerror?.({});
  }

  /** Fatal error (e.g. HTTP 404): browser gives up. */
  fail() {
    this.readyState = FakeEventSource.CLOSED;
    this.onerror?.({});
  }

  static reset() {
    FakeEventSource.instances = [];
  }

  static last() {
    return FakeEventSource.instances[FakeEventSource.instances.length - 1];
  }
}

export const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
