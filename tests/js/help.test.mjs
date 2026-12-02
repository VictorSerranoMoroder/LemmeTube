import { test } from "node:test";
import assert from "node:assert/strict";

import { setupHelp } from "../../src/static/js/app.js";

/** Tiny element stand-in with click listeners. */
class FakeElement {
  constructor(attrs = {}) {
    this.attrs = attrs;
    this.listeners = {};
    this.scrolled = 0;
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  click() {
    const event = { defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const fn of this.listeners.click || []) fn(event);
    return event;
  }
  scrollIntoView() {
    this.scrolled += 1;
  }
}

function fakeDialog() {
  const closeButtons = [new FakeElement(), new FakeElement()];
  const install = new FakeElement();
  const tocLinks = [new FakeElement({ href: "#help-install" }), new FakeElement({ href: "#help-missing" })];
  const dialog = {
    open: false,
    showModal() {
      this.open = true;
    },
    close() {
      this.open = false;
    },
    querySelectorAll(selector) {
      if (selector === "[data-help-close]") return closeButtons;
      if (selector.startsWith(".help-toc")) return tocLinks;
      return [];
    },
    querySelector(selector) {
      return selector === "#help-install" ? install : null;
    },
  };
  return { dialog, closeButtons, install, tocLinks };
}

test("help opens from every opener and closes from its close buttons", () => {
  const { dialog, closeButtons } = fakeDialog();
  const button = new FakeElement();
  const link = new FakeElement({ href: "#how-to-use" });
  setupHelp(dialog, { openers: [button, link, null], location: { hash: "" } });
  assert.equal(dialog.open, false);

  button.click();
  assert.equal(dialog.open, true);
  closeButtons[1].click();
  assert.equal(dialog.open, false);

  const event = link.click();
  assert.equal(dialog.open, true);
  assert.equal(event.defaultPrevented, true, "the footer link must not change the URL");
  closeButtons[0].click();
  assert.equal(dialog.open, false);
});

test("help opens automatically for a #how-to-use link", () => {
  const { dialog } = fakeDialog();
  setupHelp(dialog, { location: { hash: "#how-to-use" } });
  assert.equal(dialog.open, true);

  const other = fakeDialog();
  setupHelp(other.dialog, { location: { hash: "#something-else" } });
  assert.equal(other.dialog.open, false);
});

test("topic links scroll inside the dialog without touching history", () => {
  const { dialog, install, tocLinks } = fakeDialog();
  setupHelp(dialog, { location: { hash: "" } });
  const event = tocLinks[0].click();
  assert.equal(install.scrolled, 1);
  assert.equal(event.defaultPrevented, true);
  // Unknown targets fall back to the default link behaviour.
  assert.equal(tocLinks[1].click().defaultPrevented, false);
});

test("dialogs without showModal fall back to the open attribute", () => {
  const attrs = new Set();
  const dialog = {
    setAttribute: (name) => attrs.add(name),
    removeAttribute: (name) => attrs.delete(name),
    querySelectorAll: () => [],
    querySelector: () => null,
  };
  const help = setupHelp(dialog, { location: { hash: "" } });
  help.open();
  assert.ok(attrs.has("open"));
  help.close();
  assert.ok(!attrs.has("open"));
});

test("a missing dialog is a no-op", () => {
  const help = setupHelp(null);
  help.open();
  help.close();
});
