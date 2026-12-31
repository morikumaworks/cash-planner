"use strict";
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const read = name => fs.readFileSync(path.join(__dirname, "../../planner/static", name), "utf8");

/** One worker and its pages, with a server that is only a number. */
function browser() {
  const out = {}, timers = new Map();
  let ids = 0;
  const worker = vm.createContext({
    onconnect: null,
    EventSource: class { constructor() { out.source = this; } },
    setTimeout: run => (timers.set(++ids, run), ids), clearTimeout: id => timers.delete(id),
    navigator: {locks: {request() {}}}
  });
  vm.runInContext(read("alive_worker.js"), worker);
  out.wait = () => { const all = [...timers.values()]; timers.clear(); all.forEach(run => run()); };
  out.open = run => {
    const said = [], on = {}, note = {shown: false, textContent: "", append() {}, setAttribute() {}, remove() { this.shown = false; }};
    const document = {
      visibilityState: "visible", currentScript: {dataset: {run}}, body: {prepend: () => { note.shown = true; }},
      createElement: tag => tag === "div" ? note : {}, addEventListener: (name, act) => { on[name] = act; }
    };
    const port = {postMessage() {}};
    const window = {SharedWorker: true, addEventListener: (name, act) => { on[name] = act; }};
    vm.runInNewContext(read("alive.js"), {
      window, document, crypto: globalThis.crypto, Uint8Array, location: {},
      navigator: {sendBeacon: (url, body) => said.push(JSON.parse(body).state), locks: {request() {}}},
      SharedWorker: class { constructor() { this.port = port; } }
    });
    worker.onconnect({ports: [{postMessage: data => port.onmessage({data})}]});
    return {said, on, document, text: () => note.shown ? note.textContent : ""};
  };
  return out;
}

test("only the page of an earlier start is told that it is old", () => {
  const all = browser(), old = all.open("run1");
  all.source.onmessage({data: "run1"});
  assert.strictEqual(old.text(), "");
  all.source.onerror();
  assert.strictEqual(old.text(), "");
  all.wait();
  assert.match(old.text(), /アプリは終わっています/);
  // The application is started again while the old window is still there.
  const fresh = all.open("run2");
  all.source.onmessage({data: "run2"});
  assert.strictEqual(fresh.text(), "");
  assert.match(old.text(), /この画面は古い/);
  assert.strictEqual(all.open("run2").text(), "");
});

test("a page that opens while the worker still connects anew is not told anything wrong", () => {
  const all = browser();
  all.open("run1");
  all.source.onmessage({data: "run1"});
  all.source.onerror();
  assert.strictEqual(all.open("run2").text(), "");
});

test("a page that closes is not hidden afterwards", () => {
  const page = browser().open("run1");
  page.document.visibilityState = "hidden";
  page.on.visibilitychange();
  page.on.pagehide();
  page.on.visibilitychange();
  assert.deepStrictEqual(page.said, ["shown", "hidden", "closed"]);
  page.document.visibilityState = "visible";
  page.on.pageshow({persisted: true});
  assert.strictEqual(page.said.at(-1), "shown");
});
