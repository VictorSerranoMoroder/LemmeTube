/**
 * Download state and presentation.
 *
 * - Pure helpers (formatting, validation, friendly errors).
 * - DownloadStore: client-side job state.
 * - DownloadsView: renders the three job lists. All user/remote data is
 *   inserted with textContent / validated attributes, never as HTML.
 */

import { isTerminal } from "./api.js";

/* ------------------------------------------------------------------------ */
/* Formatting                                                                */
/* ------------------------------------------------------------------------ */

export function formatBytes(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 || value >= 100 ? 0 : 1;
  return `${value.toFixed(digits)} ${units[unit]}`;
}

export function formatSpeed(bytesPerSecond) {
  const text = formatBytes(bytesPerSecond);
  return text ? `${text}/s` : "";
}

export function formatEta(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, "0")}m`;
}

export function formatPercent(progress) {
  const p = typeof progress === "number" && Number.isFinite(progress) ? progress : 0;
  return `${Math.max(0, Math.min(100, p)).toFixed(p >= 100 || p <= 0 ? 0 : 1)}%`;
}

/** Short local date/time, e.g. "Today, 14:05" or "3 Mar 2026, 09:12". */
export function formatDateTime(iso, now = new Date()) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const time = date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const sameDay = date.toDateString() === now.toDateString();
  if (sameDay) return `Today, ${time}`;
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return `Yesterday, ${time}`;
  const day = date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  return `${day}, ${time}`;
}

const STATUS_LABELS = {
  pending: "Queued",
  downloading: "Downloading",
  completed: "Completed",
  failed: "Failed",
  cancelled: "Cancelled",
  interrupted: "Interrupted",
};

export function statusLabel(job) {
  if (job.status === "downloading" && job.progress >= 99 && job.speed == null) return "Processing";
  if (job.status === "downloading" && !job.title) return "Fetching info";
  return STATUS_LABELS[job.status] || job.status;
}

/** "active" | "completed" | "failed" (failed and cancelled jobs). */
export function categoryOf(job) {
  if (job.status === "completed") return "completed";
  if (job.status === "failed" || job.status === "cancelled" || job.status === "interrupted") return "failed";
  return "active";
}

export function displayTitle(job) {
  if (job.title) return job.title;
  return job.url || "Untitled video";
}

/* ------------------------------------------------------------------------ */
/* Validation and user-facing errors                                          */
/* ------------------------------------------------------------------------ */

const YOUTUBE_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "music.youtube.com",
  "youtu.be",
  "www.youtu.be",
  "youtube-nocookie.com",
  "www.youtube-nocookie.com",
]);

/**
 * Quick client-side check giving instant feedback. The backend remains the
 * authority (it also rejects playlists, bad ids, ...).
 * @returns {{ok: true, url: string} | {ok: false, message: string}}
 */
export function validateYoutubeUrl(input) {
  const value = String(input ?? "").trim();
  if (!value) return { ok: false, message: "Paste a YouTube video link." };
  let candidate = value;
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(candidate)) candidate = `https://${candidate}`;
  let url;
  try {
    url = new URL(candidate);
  } catch {
    return { ok: false, message: "That doesn't look like a valid link." };
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return { ok: false, message: "Only http and https links are supported." };
  }
  const host = url.hostname.toLowerCase().replace(/\.$/, "");
  if (!YOUTUBE_HOSTS.has(host)) {
    return { ok: false, message: "Only YouTube links are supported." };
  }
  const path = url.pathname.replace(/\/+$/, "");
  if (path === "/playlist") {
    return { ok: false, message: "Playlists are not supported. Paste a link to a single video." };
  }
  return { ok: true, url: candidate };
}

const FRIENDLY_ERRORS = [
  [/unexpected internal error/i, "Something went wrong on the server while downloading. Please try again."],
  [/dependenc(y|ies).*not installed|ffmpeg is required/i, "The server is missing software needed to download videos. Ask the administrator to check the installation."],
  [/maximum allowed download size/i, "This video is larger than the maximum size allowed on this server."],
  [/could not reach youtube|network|timed out|connection/i, "Could not connect to YouTube. Check the server's internet connection and try again."],
  [/http error 403|forbidden/i, "YouTube refused the download. Try again later."],
  [/http error 429|too many requests/i, "YouTube is limiting requests from this server. Try again later."],
  [/sign in to confirm you.?re not a bot/i, "YouTube asked for verification. Try again later."],
  [/did not produce a valid file|unsafe output/i, "The download finished but no usable video file was produced."],
];

/** Turn a backend error string into something non-technical users understand. */
export function friendlyError(message) {
  if (!message) return "The download failed for an unknown reason.";
  for (const [pattern, friendly] of FRIENDLY_ERRORS) {
    if (pattern.test(message)) return friendly;
  }
  return message;
}

/* ------------------------------------------------------------------------ */
/* Store                                                                     */
/* ------------------------------------------------------------------------ */

const STATUS_RANK = { pending: 0, downloading: 1, completed: 2, failed: 2, cancelled: 2, interrupted: 2 };

export class DownloadStore {
  constructor() {
    this.jobs = new Map();
    this.listeners = new Set();
  }

  onChange(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  #changed() {
    for (const listener of this.listeners) listener(this);
  }

  get(id) {
    return this.jobs.get(id);
  }

  has(id) {
    return this.jobs.has(id);
  }

  /**
   * Insert or update a job. Out-of-order snapshots (e.g. a late REST response
   * after an SSE "completed" event) never move a job backwards.
   * @returns {boolean} whether the stored state changed
   */
  upsert(job, { silent = false } = {}) {
    const current = this.jobs.get(job.id);
    if (current && (STATUS_RANK[job.status] ?? 0) < (STATUS_RANK[current.status] ?? 0)) return false;
    if (current && isTerminal(current.status) && current.status !== job.status) return false;
    if (current && JSON.stringify(current) === JSON.stringify(job)) return false;
    this.jobs.set(job.id, job);
    if (!silent) this.#changed();
    return true;
  }

  remove(id) {
    const removed = this.jobs.delete(id);
    if (removed) this.#changed();
    return removed;
  }

  /** Replace the whole state with an authoritative server list. */
  replaceAll(jobs) {
    const next = new Map();
    for (const job of jobs) {
      const current = this.jobs.get(job.id);
      // Keep a newer local terminal state if the list was produced just before it.
      const keepCurrent =
        current && (STATUS_RANK[job.status] ?? 0) < (STATUS_RANK[current.status] ?? 0);
      next.set(job.id, keepCurrent ? current : job);
    }
    this.jobs = next;
    this.#changed();
  }

  all() {
    return [...this.jobs.values()];
  }

  byCategory(category) {
    const jobs = this.all().filter((job) => categoryOf(job) === category);
    const time = (job) => {
      const value = category === "active" ? job.created_at : job.completed_at || job.created_at;
      return new Date(value).getTime() || 0;
    };
    // Active: oldest first (queue order). Finished: most recent first.
    return jobs.sort((a, b) => (category === "active" ? time(a) - time(b) : time(b) - time(a)));
  }

  activeCount() {
    return this.all().filter((job) => job.status === "downloading").length;
  }

  pendingCount() {
    return this.all().filter((job) => job.status === "pending").length;
  }
}

/* ------------------------------------------------------------------------ */
/* View                                                                      */
/* ------------------------------------------------------------------------ */

function safeImageUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

const ICONS = {
  download:
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m0 0-5-5m5 5 5-5M5 21h14"/></svg>',
  trash:
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M10 11v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>',
  cancel: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12-7.5z"/></svg>',
  retry:
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12a8 8 0 1 0 2.4-5.7M4 4v4h4"/></svg>',
  video:
    '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3z"/></svg>',
};

function iconButton({ icon, label, action, variant = "" }) {
  const button = el("button", `btn btn-icon ${variant}`.trim());
  button.type = "button";
  button.dataset.action = action;
  button.setAttribute("aria-label", label);
  button.title = label;
  button.innerHTML = ICONS[icon]; // static markup only
  const text = el("span", "btn-label", label);
  button.append(text);
  return button;
}

export class DownloadsView {
  /**
   * @param {object} roots  {active, completed, failed} list containers
   * @param {object} counters  {active, completed, failed} badge elements
   * @param {object} handlers  {onCancel(id), onDelete(id), onDownload(id), onPlay(id), onRetry(id)}
   */
  constructor(roots, counters, handlers) {
    this.roots = roots;
    this.counters = counters;
    this.handlers = handlers;
    this.cards = new Map(); // id -> {node, category}
    this.busy = new Set();
    /** Signed-in username; cards of other owners (admin view) get an owner label. */
    this.currentUser = null;
    for (const root of Object.values(roots)) {
      root.addEventListener("click", (event) => this.#onClick(event));
    }
  }

  #onClick(event) {
    const button = event.target.closest("button[data-action]");
    if (!button || button.disabled) return;
    const card = button.closest("[data-job-id]");
    if (!card) return;
    const id = card.dataset.jobId;
    const handler = {
      cancel: "onCancel",
      delete: "onDelete",
      download: "onDownload",
      play: "onPlay",
      retry: "onRetry",
    }[button.dataset.action];
    if (handler && this.handlers[handler]) this.handlers[handler](id);
  }

  /** Disable a card's buttons while an operation on it is in flight. */
  setBusy(id, busy) {
    if (busy) this.busy.add(id);
    else this.busy.delete(id);
    const entry = this.cards.get(id);
    if (!entry) return;
    entry.node.classList.toggle("is-busy", busy);
    entry.node.setAttribute("aria-busy", String(busy));
    for (const button of entry.node.querySelectorAll("button[data-action]")) button.disabled = busy;
  }

  render(store) {
    const seen = new Set();
    for (const category of ["active", "completed", "failed"]) {
      const root = this.roots[category];
      const jobs = store.byCategory(category);
      if (this.counters[category]) this.counters[category].textContent = String(jobs.length);
      root.closest("section")?.classList.toggle("is-empty", jobs.length === 0);

      let previous = null;
      for (const job of jobs) {
        seen.add(job.id);
        let entry = this.cards.get(job.id);
        if (!entry || entry.category !== category) {
          entry?.node.remove();
          entry = { node: this.#createCard(job, category), category, key: "" };
          entry.node.classList.add("is-new");
          this.cards.set(job.id, entry);
        }
        this.#updateCard(entry, job);
        // Keep DOM order in sync with the sorted list.
        const expectedPosition = previous ? previous.nextSibling : root.firstChild;
        if (expectedPosition !== entry.node) root.insertBefore(entry.node, expectedPosition);
        previous = entry.node;
        this.setBusy(job.id, this.busy.has(job.id));
      }
    }
    for (const [id, entry] of this.cards) {
      if (!seen.has(id)) {
        entry.node.remove();
        this.cards.delete(id);
        this.busy.delete(id);
      }
    }
  }

  #createCard(job, category) {
    const card = el("li", `job job--${category}`);
    card.dataset.jobId = job.id;

    const thumb = el("div", "job-thumb");
    const placeholder = el("span", "job-thumb-placeholder");
    placeholder.innerHTML = ICONS.video;
    thumb.append(placeholder);
    const img = el("img");
    img.alt = "";
    img.loading = "lazy";
    img.decoding = "async";
    img.referrerPolicy = "no-referrer";
    // Not `hidden`: lazy images with display:none are never fetched.
    img.addEventListener("load", () => thumb.classList.add("is-loaded"));
    img.addEventListener("error", () => thumb.classList.remove("is-loaded"));
    thumb.append(img);

    const body = el("div", "job-body");
    const title = el("h3", "job-title");
    const meta = el("p", "job-meta");
    body.append(title, meta);

    const actions = el("div", "job-actions");

    if (category === "active") {
      const progress = el("div", "progress");
      progress.setAttribute("role", "progressbar");
      progress.setAttribute("aria-valuemin", "0");
      progress.setAttribute("aria-valuemax", "100");
      const bar = el("div", "progress-bar");
      progress.append(bar);
      const stats = el("div", "job-stats");
      stats.append(el("span", "stat stat-percent"), el("span", "stat stat-speed"), el("span", "stat stat-eta"));
      body.append(progress, stats);
      const play = iconButton({ icon: "play", label: "Watch now", action: "play", variant: "btn-ghost" });
      play.hidden = true; // shown once the server reports the job as streamable
      actions.append(play, iconButton({ icon: "cancel", label: "Cancel", action: "cancel", variant: "btn-ghost" }));
    } else if (category === "completed") {
      actions.append(
        iconButton({ icon: "play", label: "Play", action: "play", variant: "btn-ghost" }),
        iconButton({ icon: "download", label: "Download", action: "download", variant: "btn-primary" }),
        iconButton({ icon: "trash", label: "Delete", action: "delete", variant: "btn-ghost btn-danger" }),
      );
    } else {
      body.append(el("p", "job-error"));
      actions.append(
        iconButton({ icon: "retry", label: "Retry", action: "retry", variant: "btn-ghost" }),
        iconButton({ icon: "trash", label: "Delete", action: "delete", variant: "btn-ghost btn-danger" }),
      );
    }

    card.append(thumb, body, actions);
    return card;
  }

  #updateCard(entry, job) {
    const key = JSON.stringify(job);
    if (entry.key === key) return;
    entry.key = key;
    const card = entry.node;
    const title = displayTitle(job);
    card.querySelector(".job-title").textContent = title;
    card.querySelector(".job-title").title = title;
    card.dataset.status = job.status;
    card.setAttribute("aria-label", `${title}: ${statusLabel(job)}`);

    const img = card.querySelector(".job-thumb img");
    const src = safeImageUrl(job.thumbnail);
    if (src && img.getAttribute("src") !== src) {
      card.querySelector(".job-thumb").classList.remove("is-loaded");
      img.src = src;
    }
    if (!src && img.hasAttribute("src")) {
      img.removeAttribute("src");
      card.querySelector(".job-thumb").classList.remove("is-loaded");
    }

    const meta = card.querySelector(".job-meta");
    meta.replaceChildren();
    const badge = el("span", `badge badge--${job.status}`, statusLabel(job));
    meta.append(badge);
    // ``owner`` is only ever sent to admins; label other people's downloads.
    if (job.owner && job.owner !== this.currentUser) meta.append(el("span", "meta-item job-owner", `by ${job.owner}`));

    if (entry.category === "active") {
      const progress = Math.max(0, Math.min(100, job.progress || 0));
      const bar = card.querySelector(".progress");
      bar.setAttribute("aria-valuenow", String(Math.round(progress)));
      bar.setAttribute("aria-label", `Download progress for ${title}`);
      bar.classList.toggle("is-indeterminate", job.status === "pending" || (job.status === "downloading" && progress === 0));
      card.querySelector(".progress-bar").style.width = `${progress}%`;
      const play = card.querySelector('button[data-action="play"]');
      if (play) play.hidden = !(job.status === "downloading" && job.streamable);
      card.querySelector(".stat-percent").textContent = formatPercent(progress);
      const speed = formatSpeed(job.speed);
      const eta = formatEta(job.eta);
      card.querySelector(".stat-speed").textContent = speed || (job.status === "pending" ? "Waiting for a free slot" : "—");
      card.querySelector(".stat-eta").textContent = eta ? `${eta} left` : "";
      const sizes = [formatBytes(job.downloaded_bytes), formatBytes(job.total_bytes)].filter(Boolean);
      if (sizes.length) meta.append(el("span", "meta-item", sizes.join(" of ")));
    } else if (entry.category === "completed") {
      const size = formatBytes(job.file_size);
      if (size) meta.append(el("span", "meta-item", size));
      const done = formatDateTime(job.completed_at);
      if (done) {
        const time = el("time", "meta-item", done);
        time.dateTime = job.completed_at;
        meta.append(time);
      }
    } else {
      const created = formatDateTime(job.created_at);
      if (created) {
        const time = el("time", "meta-item", `Added ${created}`);
        time.dateTime = job.created_at;
        meta.append(time);
      }
      const error = card.querySelector(".job-error");
      if (job.status === "cancelled") error.textContent = "The download was cancelled.";
      else if (job.status === "interrupted")
        error.textContent = job.error || "The download was interrupted by a server restart. Retry to download it again.";
      else error.textContent = friendlyError(job.error);
    }
  }
}
