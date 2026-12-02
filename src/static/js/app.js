/**
 * Application controller: wires the API client, the store and the view.
 *
 * Data flow:
 *   REST  -> initial load and reconciliation (after reconnects, focus, errors)
 *   SSE   -> one subscription per active job for live progress
 */

import { ApiClient, ApiError, isTerminal } from "./api.js";
import { DownloadStore, DownloadsView, displayTitle, validateYoutubeUrl } from "./downloads.js";
import { MediaPlayer } from "./player.js";
import { UsersController, UsersView, canManageUsers, validatePassword } from "./users.js";

const HEALTH_INTERVAL_MS = 30000;
const OFFLINE_RETRY_MS = 5000;

export class DownloadController {
  /**
   * @param {object} deps
   * @param {ApiClient} deps.api
   * @param {DownloadStore} deps.store
   * @param {(message: string, type?: "success"|"error"|"info") => void} [deps.notify]
   * @param {(message: string, options?: object) => Promise<boolean>} [deps.confirm]
   * @param {(url: string) => void} [deps.startFileDownload]
   * @param {(busy: boolean, id: string) => void} [deps.setBusy]
   * @param {(source: {url: string, title: string, live: boolean, id: string}) => void} [deps.openPlayer]
   */
  constructor({ api, store, notify, confirm, startFileDownload, setBusy, openPlayer }) {
    this.api = api;
    this.store = store;
    this.notify = notify || (() => {});
    this.confirm = confirm || (async () => true);
    this.startFileDownload = startFileDownload || (() => {});
    this.setBusy = setBusy || (() => {});
    this.openPlayer = openPlayer || (() => {});
    this.subscriptions = new Map();
    this.pending = new Set();
    this.reconciling = null;
    this.submitting = false;
    this.online = true;
    this.loaded = false;
    this.onStatus = () => {};
    this.onConnectionProblem = () => {};
    /** Admins only: list every user's downloads instead of just their own. */
    this.showAll = false;
    /** Signed-in username (null in single-user mode); used to spot others' jobs. */
    this.username = null;
  }

  /** Switch between "my downloads" and "all users' downloads" (admins). */
  async setShowAll(showAll) {
    this.showAll = Boolean(showAll);
    if (this.reconciling) await this.reconciling.catch(() => {});
    return this.reconcile();
  }

  /** True when ``job`` belongs to another user (only admins ever see those). */
  isOthers(job) {
    return Boolean(job && job.owner && this.username && job.owner !== this.username);
  }

  /* -- loading / reconciliation ------------------------------------------ */

  async init() {
    await this.reconcile();
  }

  /** Reload every job from the REST API and fix subscriptions. Coalesces concurrent calls. */
  reconcile() {
    if (!this.reconciling) {
      this.reconciling = (async () => {
        try {
          const jobs = await this.api.listDownloads(this.showAll ? { all: true } : undefined);
          this.store.replaceAll(jobs);
          this.syncSubscriptions();
          this.loaded = true;
          this.#setOnline(true);
          return true;
        } catch (err) {
          if (err instanceof ApiError && err.isNetwork) this.#setOnline(false);
          throw err;
        } finally {
          this.reconciling = null;
        }
      })();
    }
    return this.reconciling;
  }

  #setOnline(online) {
    if (this.online === online) return;
    this.online = online;
    this.onStatus(online);
  }

  /** Subscribe to every active job, drop subscriptions of finished/removed jobs. */
  syncSubscriptions() {
    for (const job of this.store.all()) {
      if (!isTerminal(job.status)) this.subscribe(job.id);
    }
    for (const [id, sub] of this.subscriptions) {
      const job = this.store.get(id);
      if (!job || isTerminal(job.status)) {
        sub.close();
        this.subscriptions.delete(id);
      }
    }
  }

  subscribe(id) {
    if (this.subscriptions.has(id)) return this.subscriptions.get(id);
    const sub = this.api.subscribe(id, {
      onJob: (job) => this.#onJobEvent(job),
      onDeleted: (jobId) => {
        this.#dropSubscription(jobId);
        this.store.remove(jobId);
      },
      onReconnect: () => this.#reconcileQuietly(),
      onDisconnect: () => this.onConnectionProblem(),
      onError: () => {
        this.onConnectionProblem();
        this.#onStreamError(id);
      },
    });
    this.subscriptions.set(id, sub);
    return sub;
  }

  #dropSubscription(id) {
    const sub = this.subscriptions.get(id);
    if (sub) sub.close();
    this.subscriptions.delete(id);
  }

  #onJobEvent(job) {
    const previous = this.store.get(job.id);
    this.store.upsert(job);
    if (!isTerminal(job.status)) return;
    this.#dropSubscription(job.id);
    if (previous && !isTerminal(previous.status)) {
      const title = displayTitle(job);
      if (job.status === "completed") this.notify(`Download finished: ${title}`, "success");
      else if (job.status === "failed") this.notify(`Download failed: ${title}`, "error");
    }
  }

  async #onStreamError(id) {
    // The event stream was closed for good; find out why through the REST API.
    try {
      const job = await this.api.getDownload(id);
      this.#onJobEvent(job);
      this.#setOnline(true);
    } catch (err) {
      if (err instanceof ApiError && err.isNotFound) {
        this.#dropSubscription(id);
        this.store.remove(id);
      } else if (err instanceof ApiError && err.isNetwork) {
        this.#setOnline(false); // the subscription keeps retrying with backoff
      }
    }
  }

  async #reconcileQuietly() {
    try {
      await this.reconcile();
    } catch {
      /* status indicator already reflects the problem */
    }
  }

  /* -- user actions ------------------------------------------------------ */

  /**
   * Validate and submit a URL.
   * @returns {Promise<{ok: boolean, message?: string, job?: object}>}
   */
  async submit(input) {
    if (this.submitting) return { ok: false, message: "A request is already in progress." };
    const check = validateYoutubeUrl(input);
    if (!check.ok) return { ok: false, message: check.message };
    this.submitting = true;
    try {
      const job = await this.api.createDownload(check.url);
      this.store.upsert(job);
      if (!isTerminal(job.status)) this.subscribe(job.id);
      this.notify("Download added to the queue.", "success");
      return { ok: true, job };
    } catch (err) {
      const message = err instanceof ApiError ? err.message : "Could not add the download.";
      if (err instanceof ApiError && err.isNetwork) this.#setOnline(false);
      return { ok: false, message };
    } finally {
      this.submitting = false;
    }
  }

  async #withJob(id, fn) {
    if (this.pending.has(id)) return;
    this.pending.add(id);
    this.setBusy(true, id);
    try {
      await fn();
    } finally {
      this.pending.delete(id);
      this.setBusy(false, id);
    }
  }

  #handleActionError(id, err, fallback) {
    if (err instanceof ApiError && err.isNotFound) {
      this.#dropSubscription(id);
      this.store.remove(id);
      this.notify("That download no longer exists.", "info");
      return;
    }
    if (err instanceof ApiError && err.isNetwork) this.#setOnline(false);
    this.notify(err instanceof ApiError ? err.message : fallback, "error");
  }

  cancel(id) {
    return this.#withJob(id, async () => {
      const job = this.store.get(id);
      if (!job || isTerminal(job.status)) return;
      const others = this.isOthers(job);
      const message = others
        ? `Cancel and remove ${job.owner}'s download "${displayTitle(job)}"? This removes the file permanently.`
        : `Cancel the download of "${displayTitle(job)}"?`;
      const ok = await this.confirm(message, {
        confirmLabel: "Cancel download",
        cancelLabel: "Keep downloading",
        danger: others,
      });
      if (!ok) return;
      try {
        const result = await this.api.deleteDownload(id);
        if (result.job) this.#onJobEvent(result.job);
        this.#dropSubscription(id);
        // An admin cancelling another user's download removes it entirely.
        if (result.action === "deleted") this.store.remove(id);
        this.notify("Download cancelled.", "info");
      } catch (err) {
        this.#handleActionError(id, err, "Could not cancel the download.");
      }
    });
  }

  remove(id) {
    return this.#withJob(id, async () => {
      const job = this.store.get(id);
      if (!job) return;
      const what = job.status === "completed" ? "the downloaded file" : "this entry";
      const message = this.isOthers(job)
        ? `Delete ${job.owner}'s video "${displayTitle(job)}"? This removes the file permanently.`
        : `Delete ${what} for "${displayTitle(job)}"? This cannot be undone.`;
      const ok = await this.confirm(message, {
        confirmLabel: "Delete",
        cancelLabel: "Keep",
        danger: true,
      });
      if (!ok) return;
      try {
        const result = await this.api.deleteDownload(id);
        if (result.action === "cancelled") {
          // It was still running (state was stale): it is now cancelled, not deleted.
          if (result.job) this.#onJobEvent(result.job);
          this.notify("The download was still running and has been cancelled.", "info");
          return;
        }
        this.#dropSubscription(id);
        this.store.remove(id);
        this.notify(job.status === "completed" ? "File deleted." : "Entry removed.", "success");
      } catch (err) {
        this.#handleActionError(id, err, "Could not delete the download.");
      }
    });
  }

  downloadFile(id) {
    return this.#withJob(id, async () => {
      try {
        const url = await this.api.checkFile(id);
        this.startFileDownload(url);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          this.notify("The file is no longer available on the server.", "error");
          this.#reconcileQuietly();
          return;
        }
        this.#handleActionError(id, err, "Could not download the file.");
      }
    });
  }

  /** Open the built-in player; works while downloading once the job is streamable. */
  play(id) {
    const job = this.store.get(id);
    if (!job) return false;
    const live = job.status === "downloading";
    if (!(job.status === "completed" || (live && job.streamable))) {
      this.notify("This video cannot be played yet.", "info");
      return false;
    }
    this.openPlayer({
      id,
      url: this.api.streamUrl(id),
      title: displayTitle(job),
      live,
      thumbnail: job.thumbnail || null,
    });
    return true;
  }

  /** Download a failed, cancelled or interrupted video again (creates a new job). */
  async retry(id) {
    const job = this.store.get(id);
    if (!job) return { ok: false, message: "That download no longer exists." };
    const result = await this.submit(job.url);
    if (!result.ok) this.notify(result.message, "error");
    return result;
  }

  close() {
    for (const sub of this.subscriptions.values()) sub.close();
    this.subscriptions.clear();
  }
}

/* -------------------------------------------------------------------------- */
/* Browser UI glue                                                             */
/* -------------------------------------------------------------------------- */

function createToaster(container) {
  return (message, type = "info") => {
    const toast = document.createElement("div");
    toast.className = `toast toast--${type}`;
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    const text = document.createElement("span");
    text.textContent = message;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.setAttribute("aria-label", "Dismiss notification");
    close.textContent = "×";
    toast.append(text, close);
    container.append(toast);
    const dismiss = () => {
      toast.classList.add("is-leaving");
      setTimeout(() => toast.remove(), 200);
    };
    close.addEventListener("click", dismiss);
    setTimeout(dismiss, type === "error" ? 8000 : 4000);
    while (container.children.length > 4) container.firstElementChild.remove();
  };
}

function createConfirm(dialog) {
  if (!dialog || typeof dialog.showModal !== "function") {
    return async (message) => window.confirm(message);
  }
  const messageEl = dialog.querySelector("[data-confirm-message]");
  const okButton = dialog.querySelector("[data-confirm-ok]");
  const cancelButton = dialog.querySelector("[data-confirm-cancel]");
  return (message, { confirmLabel = "Confirm", cancelLabel = "Cancel", danger = false } = {}) =>
    new Promise((resolve) => {
      messageEl.textContent = message;
      okButton.textContent = confirmLabel;
      cancelButton.textContent = cancelLabel;
      okButton.classList.toggle("btn-danger-solid", danger);
      okButton.classList.toggle("btn-primary", !danger);
      dialog.returnValue = "";
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true });
      dialog.showModal();
      cancelButton.focus();
    });
}

/** Ask for a new password (with confirmation) in a modal; resolves to the password or null. */
function createPasswordPrompt(dialog) {
  if (!dialog || typeof dialog.showModal !== "function") {
    return async (user) => window.prompt(`New password for ${user.username}`) || null;
  }
  const form = dialog.querySelector("form");
  const message = dialog.querySelector("[data-password-message]");
  const error = dialog.querySelector("[data-password-error]");
  const password = form.elements.password;
  const confirm = form.elements.confirm;
  const okButton = dialog.querySelector("[data-password-ok]");
  // Enter in a field would otherwise trigger the first button (Cancel).
  form.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
      event.preventDefault();
      okButton.click();
    }
  });
  form.addEventListener("submit", (event) => {
    if (event.submitter?.value !== "ok") return;
    const check = validatePassword(password.value, confirm.value);
    if (!check.ok) {
      event.preventDefault();
      error.textContent = check.message;
      (check.field === "confirm" ? confirm : password).focus();
    }
  });
  return (user) =>
    new Promise((resolve) => {
      message.textContent = `Set a new password for ${user.username}. They will be signed out of every device.`;
      error.textContent = "";
      form.reset();
      dialog.returnValue = "";
      dialog.addEventListener(
        "close",
        () => {
          const value = dialog.returnValue === "ok" ? password.value : null;
          form.reset();
          resolve(value);
        },
        { once: true },
      );
      dialog.showModal();
      password.focus();
    });
}

/** Wire the admin Users panel (only called for admins). */
function setupUsersPanel(api, status, { notify, confirm }) {
  const $ = (selector) => document.querySelector(selector);
  const panel = $("#users-panel");
  const toggle = $("#users-button");
  const users = new UsersController({
    api,
    currentUsername: status.username,
    notify,
    confirm,
    promptPassword: createPasswordPrompt($("#password-dialog")),
  });
  new UsersView(
    { list: $("#users-list"), count: $("#users-count"), error: $("#users-error") },
    users,
  );

  function show(open) {
    panel.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.classList.toggle("is-active", open);
    if (open) {
      users.load();
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }
  toggle.hidden = false;
  toggle.addEventListener("click", () => show(panel.hidden));
  $("#users-close").addEventListener("click", () => {
    show(false);
    toggle.focus();
  });

  const form = $("#user-form");
  const formError = $("#user-form-error");
  const submit = form.querySelector('button[type="submit"]');
  form.addEventListener("input", () => {
    formError.textContent = "";
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    formError.textContent = "";
    try {
      const result = await users.create({
        username: form.elements.username.value,
        password: form.elements.password.value,
        confirm: form.elements.confirm.value,
        isAdmin: form.elements.is_admin.checked,
      });
      if (result.ok) {
        form.reset();
        form.elements.username.focus();
      } else {
        formError.textContent = result.message;
        form.elements[result.field || "username"]?.focus();
      }
    } finally {
      submit.disabled = false;
    }
  });
  return users;
}

/**
 * Built-in player in a modal dialog. While a download is running the server
 * streams the growing file, so playback starts before it finishes (seeking
 * becomes available once the download is complete). On phones playback keeps
 * going with the screen off (see player.js).
 */
function createPlayer(dialog) {
  if (!dialog) return () => {};
  const player = new MediaPlayer({
    video: dialog.querySelector("video"),
    audio: dialog.querySelector("audio"),
    ui: {
      root: dialog,
      title: dialog.querySelector("[data-player-title]"),
      note: dialog.querySelector("[data-player-note]"),
      artwork: dialog.querySelector("[data-player-artwork]"),
      audioToggle: dialog.querySelector("[data-player-audio]"),
      pipButton: dialog.querySelector("[data-player-pip]"),
    },
  });
  dialog.querySelector("[data-player-close]").addEventListener("click", () => dialog.close());
  dialog.querySelector("[data-player-audio]").addEventListener("click", () => player.toggleAudioOnly());
  dialog.querySelector("[data-player-pip]").addEventListener("click", () => player.togglePictureInPicture());
  dialog.addEventListener("close", () => player.close());

  return (source) => {
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) dialog.showModal();
    } else dialog.setAttribute("open", "");
    player.open(source); // within the click gesture, so autoplay with sound is allowed
  };
}

/**
 * "How to use" guide: a modal dialog opened from the header button, the footer
 * link or a `#how-to-use` URL. Topic links scroll inside the dialog without
 * touching the browser history.
 *
 * @param {HTMLDialogElement} dialog
 * @param {{openers?: Element[], location?: {hash: string}}} [options]
 * @returns {{open: () => void, close: () => void}}
 */
export function setupHelp(dialog, { openers = [], location: loc = globalThis.location } = {}) {
  if (!dialog) return { open() {}, close() {} };
  const open = () => {
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) dialog.showModal();
    } else dialog.setAttribute("open", "");
  };
  const close = () => {
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  };
  for (const opener of openers) {
    if (!opener) continue;
    opener.addEventListener("click", (event) => {
      event.preventDefault();
      open();
    });
  }
  for (const button of dialog.querySelectorAll("[data-help-close]")) {
    button.addEventListener("click", close);
  }
  for (const link of dialog.querySelectorAll('.help-toc a[href^="#"]')) {
    link.addEventListener("click", (event) => {
      const target = dialog.querySelector(link.getAttribute("href"));
      if (!target) return;
      event.preventDefault();
      target.scrollIntoView?.({ behavior: "smooth", block: "start" });
    });
  }
  if (loc && (loc.hash === "#how-to-use" || loc.hash === "#help")) open();
  return { open, close };
}

/** Pull a YouTube link out of text shared to the app (Web Share Target). */
export function sharedLink(search) {
  const params = new URLSearchParams(search);
  for (const key of ["url", "text", "title"]) {
    const value = params.get(key);
    if (!value) continue;
    for (const candidate of [value.trim(), ...(value.match(/https?:\/\/\S+/g) || [])]) {
      const check = validateYoutubeUrl(candidate);
      if (check.ok) return check.url;
    }
  }
  return null;
}

function startBrowserDownload(url) {
  const link = document.createElement("a");
  link.href = url;
  link.download = "";
  link.rel = "noopener";
  document.body.append(link);
  link.click();
  link.remove();
}

function setupApp() {
  const $ = (selector) => document.querySelector(selector);

  const api = new ApiClient();
  const store = new DownloadStore();
  const notify = createToaster($("#toasts"));
  const confirm = createConfirm($("#confirm-dialog"));
  setupHelp($("#help-dialog"), { openers: [$("#help-button"), $("#help-link")] });

  let view;
  const controller = new DownloadController({
    api,
    store,
    notify,
    confirm,
    startFileDownload: startBrowserDownload,
    setBusy: (busy, id) => view?.setBusy(id, busy),
    openPlayer: createPlayer($("#player-dialog")),
  });

  view = new DownloadsView(
    { active: $("#active-list"), completed: $("#completed-list"), failed: $("#failed-list") },
    { active: $("#active-count"), completed: $("#completed-count"), failed: $("#failed-count") },
    {
      onCancel: (id) => controller.cancel(id),
      onDelete: (id) => controller.remove(id),
      onDownload: (id) => controller.downloadFile(id),
      onPlay: (id) => controller.play(id),
      onRetry: (id) => controller.retry(id),
    },
  );

  /* -- header status ---------------------------------------------------- */
  const statusEl = $("#server-status");
  const statusText = $("#server-status-text");
  const activeBadge = $("#active-downloads");
  const banner = $("#offline-banner");

  function setStatus(state, text) {
    statusEl.dataset.state = state;
    statusText.textContent = text;
    banner.hidden = state !== "offline";
  }

  function renderHeader() {
    const active = store.activeCount();
    const pending = store.pendingCount();
    activeBadge.replaceChildren(document.createTextNode(`${active} active`));
    if (pending) {
      const queued = document.createElement("span");
      queued.className = "pill-extra";
      queued.textContent = ` · ${pending} queued`;
      activeBadge.append(queued);
    }
    activeBadge.title = `${active} downloading, ${pending} queued`;
    document.title = active ? `(${active}) YouTube Downloader` : "YouTube Downloader";
  }

  let healthTimer = null;
  async function checkHealth() {
    clearTimeout(healthTimer);
    let next = HEALTH_INTERVAL_MS;
    try {
      const health = await api.health();
      const wasOffline = statusEl.dataset.state === "offline";
      if (health.status === "ok") setStatus("online", "Online");
      else setStatus("degraded", "Degraded");
      statusEl.title =
        health.status === "ok"
          ? `Server OK · v${health.version}`
          : "Some server dependencies are missing (FFmpeg or Node.js). Downloads may fail.";
      if (wasOffline || !controller.loaded) controller.reconcile().catch(() => {});
    } catch {
      setStatus("offline", "Offline");
      statusEl.title = "The server cannot be reached.";
      next = OFFLINE_RETRY_MS;
    }
    healthTimer = setTimeout(checkHealth, next);
  }

  // A dropped event stream is the fastest sign that the server went away.
  let lastProblemCheck = 0;
  controller.onConnectionProblem = () => {
    const now = Date.now();
    if (now - lastProblemCheck < 2000) return;
    lastProblemCheck = now;
    checkHealth();
  };

  controller.onStatus = (online) => {
    if (!online) setStatus("offline", "Offline");
    checkHealth();
  };

  store.onChange(() => {
    view.render(store);
    renderHeader();
  });

  /* -- URL form ------------------------------------------------------------ */
  const form = $("#download-form");
  const input = $("#url-input");
  const submitButton = $("#submit-button");
  const feedback = $("#url-feedback");

  const touchScreen = typeof matchMedia === "function" && matchMedia("(pointer: coarse)").matches;

  function setFeedback(message, isError = true) {
    feedback.textContent = message || "";
    feedback.classList.toggle("is-error", Boolean(message) && isError);
    input.setAttribute("aria-invalid", message && isError ? "true" : "false");
  }

  input.addEventListener("input", () => {
    if (feedback.textContent) setFeedback("");
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (controller.submitting) return;
    const check = validateYoutubeUrl(input.value);
    if (!check.ok) {
      setFeedback(check.message);
      input.focus();
      return;
    }
    setFeedback("");
    form.classList.add("is-loading");
    submitButton.disabled = true;
    input.readOnly = true;
    submitButton.setAttribute("aria-busy", "true");
    try {
      const result = await controller.submit(input.value);
      if (result.ok) {
        input.value = "";
      } else {
        setFeedback(result.message);
        notify(result.message, "error");
      }
    } finally {
      form.classList.remove("is-loading");
      submitButton.disabled = false;
      input.readOnly = false;
      submitButton.removeAttribute("aria-busy");
      // On touch screens re-focusing would pop the keyboard up over the list.
      if (!touchScreen || feedback.classList.contains("is-error")) input.focus();
      else input.blur();
    }
  });

  // Paste button: handy on phones where long-press pasting is fiddly.
  const pasteButton = $("#paste-button");
  if (pasteButton && navigator.clipboard && typeof navigator.clipboard.readText === "function") {
    pasteButton.hidden = false;
    pasteButton.addEventListener("click", async () => {
      try {
        const text = (await navigator.clipboard.readText()).trim();
        if (!text) return;
        input.value = text;
        setFeedback("");
        if (!touchScreen) input.focus();
      } catch {
        notify("Clipboard access was denied. Long-press the field to paste instead.", "info");
      }
    });
  }

  // Links shared to the installed app (Android share sheet) arrive as query parameters.
  if (location.search) {
    const link = sharedLink(location.search);
    if (link) {
      input.value = link;
      setFeedback("Shared link ready. Tap Download to add it.", false);
    }
    history.replaceState(null, "", location.pathname);
  }

  /* -- account ------------------------------------------------------------- */
  const userMenu = $("#user-menu");
  api
    .authStatus()
    .then((status) => {
      if (!status.auth_enabled) return;
      if (!status.authenticated) {
        api.onUnauthorized();
        return;
      }
      $("#user-name").textContent = status.username || "";
      $("#user-name").title = `Signed in as ${status.username}`;
      userMenu.hidden = false;
      $("#admin-badge").hidden = !status.is_admin;
      controller.username = view.currentUser = status.username || null;
      view.render(store); // owner labels depend on who is signed in
      if (status.is_admin) setupAllUsersToggle(controller, notify);
      if (canManageUsers(status)) setupUsersPanel(api, status, { notify, confirm });
    })
    .catch(() => {});
  $("#logout-button").addEventListener("click", async () => {
    controller.close();
    try {
      await api.logout();
    } catch {
      // The cookie is cleared server-side; go to the login page regardless.
    }
    location.replace(new URL("login", document.baseURI).href);
  });

  /* -- lifecycle ------------------------------------------------------------ */
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") controller.reconcile().catch(() => {});
  });
  window.addEventListener("online", () => checkHealth());
  window.addEventListener("pagehide", () => controller.close());

  const loading = $("#loading");
  controller
    .init()
    .catch((err) => {
      notify(err instanceof ApiError ? err.message : "Could not load downloads.", "error");
    })
    .finally(() => {
      loading.hidden = true;
      document.body.classList.remove("is-loading");
      view.render(store);
      renderHeader();
    });
  checkHealth();
}

/** Admin-only switch between own downloads and every user's downloads. */
function setupAllUsersToggle(controller, notify) {
  const wrapper = document.querySelector("#all-users-control");
  const toggle = document.querySelector("#all-users-toggle");
  if (!wrapper || !toggle) return;
  wrapper.hidden = false;
  toggle.checked = controller.showAll;
  toggle.addEventListener("change", async () => {
    toggle.disabled = true;
    try {
      await controller.setShowAll(toggle.checked);
    } catch (err) {
      notify(err instanceof ApiError ? err.message : "Could not load downloads.", "error");
      toggle.checked = controller.showAll = false;
    } finally {
      toggle.disabled = false;
    }
  });
}

if (typeof document !== "undefined" && document.querySelector("#download-form")) {
  setupApp();
}
