import assert from "node:assert/strict";
import test from "node:test";

// A fresh module evaluation must not even read these browser globals.
for (const name of ["document", "window", "Node", "HTMLElement", "fetch",
  "localStorage", "sessionStorage"]) {
  Object.defineProperty(globalThis, name, {
    configurable: true,
    get() { throw new Error(`access at import time: ${name}`); },
  });
}
const { el, appendKids } = await import("../../backend/app/web/dom.js");
delete globalThis.document;

class Element {
  nodeType = 1;
  children = [];
  attrs = {};
  listeners = {};
  constructor(tag) { this.tag = tag; }
  append(child) { this.children.push(child); }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  addEventListener(name, fn) { this.listeners[name] = fn; }
}
globalThis.document = {
  createElement: (tag) => new Element(tag),
  createTextNode: (text) => ({ nodeType: 3, text }),
};

test("el sets ordinary attributes, className, onclick, and other listeners", () => {
  const click = () => {};
  const keydown = () => {};
  const focus = () => {};
  const button = el("button", {
    class: "primary", type: "button", "data-index": 0,
    onclick: click, onkeydown: keydown, onfocus: focus,
  });
  assert.equal(button.tag, "button");
  assert.equal(button.className, "primary");
  assert.deepEqual(button.attrs, { type: "button", "data-index": "0" });
  assert.equal(button.onclick, click);
  assert.deepEqual(button.listeners, { keydown, focus });
});

test("el and appendKids preserve order, identity and meaningful text", () => {
  const em = el("em");
  const text = document.createTextNode("already a node");
  const markup = "<img src=x onerror=alert(1)>";
  const panel = el("div", {}, "first", [null, [em, 0, ""], true, text], undefined, false);
  appendKids(panel, [null, [markup], false, "last"]);
  const textNode = (value) => ({ nodeType: 3, text: value });
  assert.deepEqual(panel.children, [
    textNode("first"), em, textNode("0"), textNode(""), text,
    textNode(markup), textNode("last"),
  ]);
  assert.equal(panel.children[1], em);
  assert.equal(panel.children[4], text);
});
