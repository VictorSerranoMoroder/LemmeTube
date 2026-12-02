import { test } from "node:test";
import assert from "node:assert/strict";

import { AUDIO_ONLY_KEY, MediaPlayer } from "../../src/static/js/player.js";
import { sharedLink } from "../../src/static/js/app.js";
import { tick } from "./helpers.mjs";

/* -- test doubles ---------------------------------------------------------- */

class Emitter {
  constructor() {
    this.listeners = {};
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type) {
    for (const fn of this.listeners[type] || []) fn({ type });
  }
}

function ranges(end) {
  return end > 0 ? { length: 1, end: () => end } : { length: 0, end: () => 0 };
}

class FakeMedia extends Emitter {
  constructor(name) {
    super();
    this.name = name;
    this.attrs = {};
    this.paused = true;
    this.ended = false;
    this.muted = false;
    this._time = 0;
    this.duration = NaN;
    this.playbackRate = 1;
    this.bufferedTo = 0;
    this.seekableTo = 0;
    this.playCalls = 0;
    this.rejectPlay = false;
  }
  get src() {
    return this.attrs.src ?? "";
  }
  set src(value) {
    this.attrs.src = value;
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  removeAttribute(name) {
    delete this.attrs[name];
  }
  get currentTime() {
    return this._time;
  }
  set currentTime(value) {
    this._time = value;
  }
  get buffered() {
    return ranges(this.bufferedTo);
  }
  get seekable() {
    return ranges(this.seekableTo);
  }
  load() {
    this._time = 0;
  }
  play() {
    this.playCalls += 1;
    if (this.rejectPlay) return Promise.reject(new Error("NotAllowedError"));
    if (this.paused) {
      this.paused = false;
      queueMicrotask(() => this.dispatch("play"));
    }
    return Promise.resolve();
  }
  pause() {
    if (!this.paused) {
      this.paused = true;
      queueMicrotask(() => this.dispatch("pause"));
    }
  }
  /** The browser pausing the element on its own (screen off). */
  systemPause() {
    this.paused = true;
    this.dispatch("pause");
  }
}

class FakeDoc extends Emitter {
  constructor() {
    super();
    this.visibilityState = "visible";
    this.pictureInPictureEnabled = false;
    this.pictureInPictureElement = null;
  }
  setVisibility(state) {
    this.visibilityState = state;
    this.dispatch("visibilitychange");
  }
}

class FakeSession {
  constructor() {
    this.handlers = {};
    this.metadata = null;
    this.playbackState = "none";
    this.positions = [];
  }
  setActionHandler(action, fn) {
    this.handlers[action] = fn;
  }
  setPositionState(state) {
    this.positions.push(state);
  }
}

class FakeStorage {
  constructor(values = {}) {
    this.values = { ...values };
  }
  getItem(key) {
    return key in this.values ? this.values[key] : null;
  }
  setItem(key, value) {
    this.values[key] = String(value);
  }
}

const URL_A = "http://test.local/api/downloads/a/stream";
const SOURCE = { id: "a", url: URL_A, title: "Song", live: false, thumbnail: "https://i.ytimg.com/vi/x/hq.jpg" };

function setup({ storage = new FakeStorage() } = {}) {
  const video = new FakeMedia("video");
  const audio = new FakeMedia("audio");
  const doc = new FakeDoc();
  const session = new FakeSession();
  const root = { classes: new Set(), classList: null };
  root.classList = { toggle: (c, on) => (on ? root.classes.add(c) : root.classes.delete(c)) };
  const artwork = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } };
  const player = new MediaPlayer({
    video,
    audio,
    doc,
    nav: { mediaSession: session },
    storage,
    ui: { root, artwork },
  });
  return { player, video, audio, doc, session, root, artwork, storage };
}

/* -- tests ----------------------------------------------------------------- */

test("open plays the video and publishes lock-screen metadata", async () => {
  const { player, video, audio, session } = setup();
  player.open(SOURCE);
  await tick();
  assert.equal(video.src, URL_A);
  assert.equal(video.paused, false);
  assert.equal(audio.getAttribute("src"), null);
  assert.equal(session.metadata.title, "Song");
  assert.equal(session.metadata.artwork[0].src, SOURCE.thumbnail);
  assert.equal(session.playbackState, "playing");
  for (const action of ["play", "pause", "seekbackward", "seekforward", "seekto"]) {
    assert.equal(typeof session.handlers[action], "function", action);
  }
});

test("screen off: a browser-paused video is handed over to audio at the same position", async () => {
  const { player, video, audio, doc, root } = setup();
  player.open(SOURCE);
  await tick();
  video.seekableTo = 200;
  video.currentTime = 42;
  doc.setVisibility("hidden");
  video.systemPause();
  await tick();
  assert.equal(player.active, audio);
  assert.equal(audio.src, URL_A);
  assert.equal(video.getAttribute("src"), null, "the video stream is released");
  audio.seekableTo = 200;
  audio.dispatch("loadedmetadata");
  assert.equal(audio.currentTime, 42);
  assert.equal(audio.paused, false);
  assert.ok(root.classes.has("is-audio"));

  // Back on screen: video again, from where the audio got to.
  audio.currentTime = 60;
  doc.setVisibility("visible");
  await tick();
  assert.equal(player.active, video);
  video.seekableTo = 200;
  video.dispatch("loadedmetadata");
  assert.equal(video.currentTime, 60);
  assert.equal(video.paused, false);
  assert.equal(audio.getAttribute("src"), null);
});

test("a pause just before the page hides (iOS screen lock) also hands over", async () => {
  const { player, video, audio, doc } = setup();
  player.open(SOURCE);
  await tick();
  video.systemPause(); // page still reported visible
  doc.setVisibility("hidden");
  await tick();
  assert.equal(player.active, audio);
  assert.equal(audio.paused, false);
});

test("a video the user paused stays paused when the screen goes off", async () => {
  const { player, video, audio, doc } = setup();
  player.open(SOURCE);
  await tick();
  video.pause();
  await tick();
  player.lastPauseAt = 0; // long ago
  doc.setVisibility("hidden");
  await tick();
  assert.equal(player.active, video);
  assert.equal(audio.getAttribute("src"), null);
});

test("lock-screen pause while in background audio does not restart playback", async () => {
  const { player, video, audio, doc, session } = setup();
  player.open(SOURCE);
  await tick();
  doc.setVisibility("hidden");
  video.systemPause();
  await tick();
  session.handlers.pause();
  await tick();
  assert.equal(audio.paused, true);
  assert.equal(session.playbackState, "paused");
  session.handlers.play();
  await tick();
  assert.equal(audio.paused, false);
});

test("audio-only mode is remembered and keeps the position when toggled", async () => {
  const { player, video, audio, storage, artwork } = setup();
  player.open(SOURCE);
  await tick();
  video.seekableTo = 100;
  video.currentTime = 10;
  player.setAudioOnly(true);
  assert.equal(storage.getItem(AUDIO_ONLY_KEY), "1");
  assert.equal(player.active, audio);
  assert.equal(artwork.attrs.src, SOURCE.thumbnail);
  audio.seekableTo = 100;
  audio.dispatch("loadedmetadata");
  assert.equal(audio.currentTime, 10);

  // A new player instance starts in audio mode.
  const again = setup({ storage });
  again.player.open(SOURCE);
  assert.equal(again.player.active, again.audio);
  assert.equal(again.video.getAttribute("src"), null);
});

test("returning to the page does not leave explicit audio-only mode", async () => {
  const { player, audio, doc } = setup({ storage: new FakeStorage({ [AUDIO_ONLY_KEY]: "1" }) });
  player.open(SOURCE);
  await tick();
  doc.setVisibility("hidden");
  doc.setVisibility("visible");
  await tick();
  assert.equal(player.active, audio);
});

test("live streams stay muted until the hand-over catches up with the old position", async () => {
  const { player, video, audio, doc } = setup();
  player.open({ ...SOURCE, live: true });
  await tick();
  video.currentTime = 30;
  doc.setVisibility("hidden");
  video.systemPause();
  await tick();
  assert.equal(audio.muted, true);
  audio.bufferedTo = 12;
  audio.dispatch("progress");
  assert.equal(audio.currentTime, 0);
  audio.bufferedTo = 35;
  audio.dispatch("progress");
  assert.equal(audio.currentTime, 30);
  assert.equal(audio.muted, false);
});

test("blocked autoplay in the background is not fatal", async () => {
  const { player, video, audio, doc, session } = setup();
  player.open(SOURCE);
  await tick();
  audio.rejectPlay = true;
  doc.setVisibility("hidden");
  video.systemPause();
  await tick();
  assert.equal(player.active, audio);
  assert.equal(session.playbackState, "paused");
  audio.rejectPlay = false;
  session.handlers.play(); // lock-screen play button
  await tick();
  assert.equal(audio.paused, false);
});

test("seek actions clamp to the duration and position state is published", async () => {
  const { player, video, session } = setup();
  player.open(SOURCE);
  await tick();
  video.duration = 100;
  video.currentTime = 95;
  session.handlers.seekforward({});
  assert.equal(video.currentTime, 100);
  session.handlers.seekbackward({ seekOffset: 30 });
  assert.equal(video.currentTime, 70);
  session.handlers.seekto({ seekTime: 5 });
  assert.equal(video.currentTime, 5);
  video.dispatch("timeupdate");
  assert.deepEqual(session.positions.at(-1), { duration: 100, playbackRate: 1, position: 5 });
});

test("close releases both elements and clears the media session", async () => {
  const { player, video, audio, session, doc } = setup();
  player.open(SOURCE);
  await tick();
  player.close();
  await tick();
  assert.equal(video.getAttribute("src"), null);
  assert.equal(audio.getAttribute("src"), null);
  assert.equal(session.metadata, null);
  assert.equal(session.playbackState, "none");
  doc.setVisibility("hidden");
  doc.setVisibility("visible");
  assert.equal(video.getAttribute("src"), null, "nothing restarts after closing");
});

test("unsafe thumbnails are not used as artwork", () => {
  const { player, session } = setup();
  player.open({ ...SOURCE, thumbnail: "javascript:alert(1)" });
  assert.deepEqual(session.metadata.artwork, []);
});

/* -- Safari unlock, picture-in-picture ------------------------------------- */

test("opening unlocks the idle element from the gesture without loading anything (Safari)", async () => {
  const { player, video, audio } = setup();
  player.open(SOURCE);
  await tick();
  assert.equal(audio.playCalls, 1, "audio element played once from the gesture");
  assert.equal(audio.paused, true);
  assert.equal(audio.getAttribute("src"), null, "no stream opened for the unlock");
  assert.equal(video.paused, false);
  assert.equal(player.active, video);
  // Reopening does not repeat it.
  player.open(SOURCE);
  await tick();
  assert.equal(audio.playCalls, 1);

  // Audio-only start unlocks the video element instead.
  const other = setup({ storage: new FakeStorage({ [AUDIO_ONLY_KEY]: "1" }) });
  other.player.open(SOURCE);
  await tick();
  assert.equal(other.video.playCalls, 1);
  assert.equal(other.video.paused, true);
  assert.equal(other.audio.paused, false);
});

function withStandardPip(ctx) {
  const { doc, video } = ctx;
  doc.pictureInPictureEnabled = true;
  video.readyState = 4;
  video.pipRequests = 0;
  video.requestPictureInPicture = function () {
    this.pipRequests += 1;
    doc.pictureInPictureElement = this;
    this.dispatch("enterpictureinpicture");
    return Promise.resolve({});
  };
  doc.exitPictureInPicture = () => {
    doc.pictureInPictureElement = null;
    video.dispatch("leavepictureinpicture");
    return Promise.resolve();
  };
  return ctx;
}

test("pop out uses the standard API (Chrome) and toggles back", async () => {
  const ctx = withStandardPip(setup());
  const { player, video, doc } = ctx;
  assert.equal(player.pipSupported, true);
  player.open(SOURCE);
  await tick();
  assert.equal(await player.togglePictureInPicture(), true);
  assert.equal(doc.pictureInPictureElement, video);
  await player.togglePictureInPicture();
  assert.equal(doc.pictureInPictureElement, null);
});

test("pop out uses WebKit presentation mode on iPhone Safari", async () => {
  const ctx = setup();
  const { player, video } = ctx;
  video.readyState = 4;
  video.webkitPresentationMode = "inline";
  video.webkitSupportsPresentationMode = (mode) => mode === "picture-in-picture";
  video.webkitSetPresentationMode = function (mode) {
    this.webkitPresentationMode = mode;
    this.dispatch("webkitpresentationmodechanged");
  };
  assert.equal(player.pipSupported, true);
  player.open(SOURCE);
  await tick();
  await player.togglePictureInPicture();
  assert.equal(video.webkitPresentationMode, "picture-in-picture");
  assert.equal(player.inPictureInPicture, true);
  await player.togglePictureInPicture();
  assert.equal(video.webkitPresentationMode, "inline");
});

test("pop out is reported unsupported without either API", () => {
  const { player } = setup();
  assert.equal(player.pipSupported, false);
});

test("pop out from audio-only switches to the video and pops out once it has loaded", async () => {
  const ctx = withStandardPip(setup({ storage: new FakeStorage({ [AUDIO_ONLY_KEY]: "1" }) }));
  const { player, video, audio, doc } = ctx;
  player.open(SOURCE);
  await tick();
  audio.currentTime = 20;
  await player.togglePictureInPicture();
  assert.equal(player.active, video);
  assert.equal(player.audioOnly, false);
  assert.equal(video.pipRequests, 0, "not before the video can be shown");
  video.seekableTo = 100;
  video.dispatch("loadedmetadata");
  assert.equal(doc.pictureInPictureElement, video);
  assert.equal(video.currentTime, 20);
});

test("while popped out, leaving the page keeps the video (no audio hand-over)", async () => {
  const ctx = withStandardPip(setup());
  const { player, video, audio, doc } = ctx;
  player.open(SOURCE);
  await tick();
  await player.togglePictureInPicture();
  doc.setVisibility("hidden");
  await tick();
  assert.equal(player.active, video);
  assert.equal(video.paused, false);
  // Pausing from the pop-out window is a user pause, not a screen-off pause.
  video.systemPause();
  await tick();
  assert.equal(player.active, video);
  assert.equal(audio.getAttribute("src"), null);
  assert.equal(player.wantPlaying, false);
});

test("closing the pop-out window while away does not restart playback as audio", async () => {
  const ctx = withStandardPip(setup());
  const { player, video, doc } = ctx;
  player.open(SOURCE);
  await tick();
  await player.togglePictureInPicture();
  doc.setVisibility("hidden");
  await doc.exitPictureInPicture(); // user taps the window's close button
  video.systemPause(); // Chrome pauses the video it was showing
  await tick();
  assert.equal(player.active, video);
});

test("Chrome automatic pop-out on leaving the page is wired through the media session", async () => {
  const ctx = withStandardPip(setup());
  const { player, video, session, doc } = ctx;
  assert.equal(video.autoPictureInPicture, undefined, "fake has no property; nothing forced");
  player.open(SOURCE);
  await tick();
  assert.equal(typeof session.handlers.enterpictureinpicture, "function");
  session.handlers.enterpictureinpicture();
  await tick();
  assert.equal(doc.pictureInPictureElement, video);
});

test("closing the player leaves picture-in-picture", async () => {
  const ctx = withStandardPip(setup());
  const { player, doc } = ctx;
  player.open(SOURCE);
  await tick();
  await player.togglePictureInPicture();
  player.close();
  await tick();
  assert.equal(doc.pictureInPictureElement, null);
});

test("sharedLink extracts a YouTube link from share-sheet parameters", () => {
  assert.equal(
    sharedLink("?url=https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ"),
    "https://youtu.be/dQw4w9WgXcQ",
  );
  const text = encodeURIComponent("Look at this https://www.youtube.com/watch?v=dQw4w9WgXcQ cool");
  assert.match(sharedLink(`?title=x&text=${text}`), /dQw4w9WgXcQ/);
  assert.equal(sharedLink("?text=hello"), null);
  assert.equal(sharedLink("?url=https%3A%2F%2Fexample.com%2F"), null);
});
