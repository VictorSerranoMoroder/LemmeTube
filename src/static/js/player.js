/**
 * Built-in media player with phone-friendly background playback.
 *
 * Browsers on phones usually pause a <video> when the screen is turned off or
 * the app is sent to the background, while <audio> is allowed to keep going.
 * The player therefore owns two media elements playing the same file:
 *
 *   - video mode: the <video> element (normal watching)
 *   - audio mode: the <audio> element ("Audio only", explicit or automatic)
 *
 * When the page becomes hidden and the browser pauses the video, playback is
 * handed over to the audio element at the same position; when the page is
 * visible again it is handed back to the video. The Media Session API gives
 * lock-screen / notification controls and artwork in both modes.
 */

export const AUDIO_ONLY_KEY = "lemmetube.audioOnly";
const SEEK_STEP = 10; // seconds, for the lock-screen skip buttons
const CATCH_UP_TIMEOUT_MS = 15000;
const PAUSE_GRACE_MS = 1000; // a pause this close to the page hiding counts as automatic

function safeHttpUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

function bufferedEnd(media) {
  const ranges = media.buffered;
  if (!ranges || !ranges.length) return 0;
  return ranges.end(ranges.length - 1);
}

function seekableEnd(media) {
  const ranges = media.seekable;
  if (!ranges || !ranges.length) return 0;
  return ranges.end(ranges.length - 1);
}

export class MediaPlayer {
  /**
   * @param {object} deps
   * @param {HTMLMediaElement} deps.video
   * @param {HTMLMediaElement} deps.audio
   * @param {object} [deps.ui] optional DOM hooks: {title, note, artwork, audioToggle, pipButton, root}
   * @param {Document} [deps.doc]
   * @param {Navigator} [deps.nav]
   * @param {Storage} [deps.storage]
   */
  constructor({ video, audio, ui = {}, doc = globalThis.document, nav = globalThis.navigator, storage }) {
    this.video = video;
    this.audio = audio;
    this.ui = ui;
    this.doc = doc;
    this.nav = nav;
    this.storage = storage === undefined ? safeStorage() : storage;
    this.source = null;
    this.active = video;
    this.autoAudio = false; // audio mode entered automatically because the page went hidden
    this.wantPlaying = false; // the user intends playback to be running
    this.pendingSeek = null;
    this.lastPauseAt = 0;
    this.audioOnly = this.#readPreference();

    for (const media of [video, audio]) {
      media.addEventListener("play", () => this.#onPlay(media));
      media.addEventListener("pause", () => this.#onPause(media));
      media.addEventListener("ended", () => this.#onEnded(media));
      media.addEventListener("timeupdate", () => this.#onTimeUpdate(media));
      media.addEventListener("progress", () => this.#tryPendingSeek(media));
      media.addEventListener("loadedmetadata", () => this.#tryPendingSeek(media));
      media.addEventListener("canplay", () => this.#tryPendingSeek(media));
      media.addEventListener("error", () => this.#onError(media));
    }
    doc?.addEventListener?.("visibilitychange", () => this.#onVisibility());
    this.#setupMediaSession();
    this.#renderControls();
  }

  get isOpen() {
    return this.source !== null;
  }

  get hidden() {
    return this.doc?.visibilityState === "hidden";
  }

  /** Start playing a source: {id, url, title, live, thumbnail}. Call from a user gesture. */
  open(source) {
    this.#stopAll();
    this.source = { ...source, thumbnail: safeHttpUrl(source.thumbnail) };
    this.autoAudio = false;
    this.active = this.audioOnly ? this.audio : this.video;
    if (this.ui.title) this.ui.title.textContent = source.title;
    this.#setNote(
      source.live ? "Streaming while downloading. Seeking is available once the download is complete." : "",
    );
    this.#renderArtwork();
    this.#renderControls();
    this.#updateMetadata();
    this.wantPlaying = true;
    this.#start(this.active, 0);
  }

  close() {
    this.wantPlaying = false;
    this.#stopAll();
    this.source = null;
    this.autoAudio = false;
    const session = this.nav?.mediaSession;
    if (session) {
      session.metadata = null;
      session.playbackState = "none";
    }
    if (this.doc?.pictureInPictureElement && this.doc.exitPictureInPicture) {
      this.doc.exitPictureInPicture().catch(() => {});
    }
    this.#renderControls();
  }

  /** Switch between video and audio-only playback, keeping the position. */
  setAudioOnly(on) {
    this.audioOnly = Boolean(on);
    this.#writePreference();
    if (this.isOpen) {
      this.autoAudio = false;
      this.#switchTo(this.audioOnly ? this.audio : this.video);
    }
    this.#renderArtwork();
    this.#renderControls();
  }

  toggleAudioOnly() {
    this.setAudioOnly(!this.audioOnly);
  }

  async togglePictureInPicture() {
    const doc = this.doc;
    try {
      if (doc.pictureInPictureElement) {
        await doc.exitPictureInPicture();
        return;
      }
      if (this.active !== this.video) this.setAudioOnly(false);
      await this.video.requestPictureInPicture();
    } catch {
      this.#setNote("Picture-in-picture is not available for this video.");
    }
  }

  play() {
    if (!this.isOpen) return;
    this.wantPlaying = true;
    this.active.play()?.catch?.(() => {});
  }

  pause() {
    if (!this.isOpen) return;
    this.wantPlaying = false;
    this.active.pause();
  }

  seekBy(delta) {
    if (!this.isOpen) return;
    this.seekTo((this.active.currentTime || 0) + delta);
  }

  seekTo(time) {
    if (!this.isOpen) return;
    const media = this.active;
    const end = this.source.live ? bufferedEnd(media) : media.duration;
    let target = Math.max(0, time);
    if (Number.isFinite(end) && end > 0) target = Math.min(target, end);
    try {
      if (typeof media.fastSeek === "function") media.fastSeek(target);
      else media.currentTime = target;
    } catch {
      /* not seekable (yet) */
    }
  }

  /* -- internals ----------------------------------------------------------- */

  #start(media, position) {
    this.active = media;
    this.pendingSeek = position > 0.5 ? { media, time: position, since: Date.now() } : null;
    if (media.getAttribute?.("src") !== this.source.url) media.src = this.source.url;
    // Muted until caught up, so a restarted live stream is not heard from the start.
    media.muted = this.pendingSeek !== null && this.source.live;
    this.#tryPendingSeek(media);
    if (!this.wantPlaying) return;
    const result = media.play();
    if (result && typeof result.catch === "function") {
      result.catch(() => {
        // Autoplay blocked (e.g. no user gesture while hidden): the lock-screen
        // or on-page play button resumes it.
        this.#updatePlaybackState();
      });
    }
  }

  #release(media) {
    media.pause();
    if (media.getAttribute?.("src")) {
      media.removeAttribute("src");
      media.load(); // aborts the HTTP stream
    }
    media.muted = false;
  }

  #stopAll() {
    this.pendingSeek = null;
    this.#release(this.video);
    this.#release(this.audio);
  }

  #switchTo(target) {
    if (!this.isOpen || target === this.active) return;
    const from = this.active;
    const position = from.currentTime || 0;
    const playing = this.wantPlaying;
    this.#release(from);
    this.wantPlaying = playing;
    this.#start(target, position);
    this.#renderArtwork();
    this.#renderControls();
  }

  /** Seek once the target position is reachable (live streams only buffer forward). */
  #tryPendingSeek(media) {
    const pending = this.pendingSeek;
    if (!pending || pending.media !== media) return;
    const reachable = Math.max(seekableEnd(media), this.source?.live ? bufferedEnd(media) : 0);
    const timedOut = Date.now() - pending.since > CATCH_UP_TIMEOUT_MS;
    if (reachable >= pending.time || (timedOut && reachable > 0)) {
      try {
        media.currentTime = Math.min(pending.time, reachable);
      } catch {
        return;
      }
      this.pendingSeek = null;
      media.muted = false;
    } else if (timedOut) {
      this.pendingSeek = null;
      media.muted = false;
    }
  }

  #onPlay(media) {
    if (media !== this.active) return;
    this.wantPlaying = true;
    this.#updatePlaybackState();
  }

  #onPause(media) {
    if (media !== this.active || !this.isOpen) return;
    if (this.hidden && this.wantPlaying && !media.ended && media === this.video) {
      // Paused by the browser because the screen went off / app was backgrounded.
      this.autoAudio = true;
      this.#switchTo(this.audio);
      return;
    }
    if (!this.hidden) {
      // Could be the user, or the browser pausing just before the page is
      // reported hidden (screen lock on some phones); see #onVisibility.
      this.lastPauseAt = Date.now();
      this.wantPlaying = false;
    }
    this.#updatePlaybackState();
  }

  #onEnded(media) {
    if (media !== this.active) return;
    this.wantPlaying = false;
    this.#updatePlaybackState();
  }

  #onVisibility() {
    if (!this.isOpen) return;
    if (this.hidden) {
      // The browser paused the video right before hiding the page.
      const justPaused = Date.now() - (this.lastPauseAt || 0) < PAUSE_GRACE_MS;
      const video = this.video;
      if (this.active === video && video.paused && !video.ended && justPaused) {
        this.wantPlaying = true;
        this.autoAudio = true;
        this.#switchTo(this.audio);
      }
      return;
    }
    if (this.autoAudio && !this.audioOnly) {
      this.autoAudio = false;
      this.#switchTo(this.video);
    }
  }

  #onTimeUpdate(media) {
    if (media !== this.active) return;
    this.#tryPendingSeek(media);
    const session = this.nav?.mediaSession;
    if (!session || typeof session.setPositionState !== "function") return;
    const duration = media.duration;
    if (this.source?.live || !Number.isFinite(duration) || duration <= 0) return;
    try {
      session.setPositionState({
        duration,
        playbackRate: media.playbackRate || 1,
        position: Math.min(Math.max(media.currentTime || 0, 0), duration),
      });
    } catch {
      /* invalid state while loading */
    }
  }

  #onError(media) {
    if (media !== this.active || !media.getAttribute?.("src")) return;
    this.#setNote(
      "This video cannot be played in the browser (unsupported format, or it is no longer available). " +
        "Download the file and open it with a media player instead.",
      true,
    );
  }

  #setupMediaSession() {
    const session = this.nav?.mediaSession;
    if (!session || typeof session.setActionHandler !== "function") return;
    const handlers = {
      play: () => this.play(),
      pause: () => this.pause(),
      stop: () => this.pause(),
      seekbackward: (details) => this.seekBy(-(details?.seekOffset || SEEK_STEP)),
      seekforward: (details) => this.seekBy(details?.seekOffset || SEEK_STEP),
      seekto: (details) => {
        if (details && Number.isFinite(details.seekTime)) this.seekTo(details.seekTime);
      },
    };
    for (const [action, handler] of Object.entries(handlers)) {
      try {
        session.setActionHandler(action, handler);
      } catch {
        /* action not supported by this browser */
      }
    }
  }

  #updateMetadata() {
    const session = this.nav?.mediaSession;
    const Metadata = globalThis.MediaMetadata;
    if (!session || !this.source) return;
    const artwork = this.source.thumbnail
      ? [{ src: this.source.thumbnail, sizes: "480x360", type: "image/jpeg" }]
      : [];
    const data = { title: this.source.title, artist: "LemmeTube", album: "", artwork };
    try {
      session.metadata = typeof Metadata === "function" ? new Metadata(data) : data;
    } catch {
      /* ignore */
    }
  }

  #updatePlaybackState() {
    const session = this.nav?.mediaSession;
    if (!session || !this.isOpen) return;
    session.playbackState = this.active.paused ? "paused" : "playing";
  }

  #setNote(text, isError = false) {
    const note = this.ui.note;
    if (!note) return;
    note.textContent = text;
    note.classList.toggle("is-error", isError);
  }

  #renderArtwork() {
    const { artwork, root } = this.ui;
    const audioMode = this.isOpen && this.active === this.audio;
    root?.classList.toggle("is-audio", audioMode);
    if (!artwork) return;
    const src = this.source?.thumbnail;
    if (audioMode && src) artwork.setAttribute("src", src);
    else artwork.removeAttribute("src");
  }

  #renderControls() {
    const { audioToggle, pipButton } = this.ui;
    if (audioToggle) {
      audioToggle.setAttribute("aria-pressed", this.audioOnly ? "true" : "false");
    }
    if (pipButton) {
      pipButton.hidden = !(this.doc?.pictureInPictureEnabled && typeof this.video.requestPictureInPicture === "function");
    }
  }

  #readPreference() {
    try {
      return this.storage?.getItem(AUDIO_ONLY_KEY) === "1";
    } catch {
      return false;
    }
  }

  #writePreference() {
    try {
      this.storage?.setItem(AUDIO_ONLY_KEY, this.audioOnly ? "1" : "0");
    } catch {
      /* private mode */
    }
  }
}

function safeStorage() {
  try {
    return globalThis.localStorage ?? null;
  } catch {
    return null;
  }
}
