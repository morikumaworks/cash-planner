"use strict";
// planner/static/pages.js：画面の移動を履歴に残さず、「アプリを終了」で窓を閉じる。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const code = fs.readFileSync(path.join(__dirname, "../../planner/static/pages.js"), "utf8");

function page({href = "http://127.0.0.1:1/settings", fields = [], blocked = false, answers = [], responses = [], home, others = []} = {}) {
  const out = {went: [], replaced: [], reloaded: 0, sent: [], asked: [], closed: 0}, on = {}, waiting = [];
  out.later = () => { for (const run of waiting.splice(0)) run(); };
  const listen = (name, act) => { (on[name] ||= []).push(act); };
  const location = Object.assign(new URL(href), {});
  const place = {get href() { return location.href; }, get hash() { return location.hash; }, get origin() { return location.origin; },
    get pathname() { return location.pathname; }, replace: url => out.went.push(String(url)), reload: () => { out.reloaded++; }};
  const history = {scrollRestoration: "auto", pushState() { throw new Error("増えた"); },
    replaceState: (state, title, url) => { out.replaced.push(String(url)); location.href = new URL(url, location).href; }};
  const form = {elements: fields, parentNode: {querySelector: () => null}, after: note => { out.note = note.textContent; },
    setAttribute() {}, removeAttribute() {}, method: "post", action: "http://127.0.0.1:1/edit/years",
    classList: {contains: name => name === "stop" && form.stop}};
  const window = {addEventListener: listen,
    // In the order they were added, whatever "capture" says: that is what Chrome does here.
    dispatchEvent: () => {
      let stopped = false, prevented = false;
      const event = {preventDefault() { prevented = true; }, stopImmediatePropagation() { stopped = true; }};
      for (const act of [...(on.beforeunload || []), ...(blocked ? [event => event.preventDefault()] : [])]) if (!stopped) act(event);
      return !prevented;
    }, close: () => { out.closed++; }};
  const document = {addEventListener: listen, querySelector: () => home ? {dataset: {home}} : null, getElementById: () => null, createElement: () => ({setAttribute() {}}),
    querySelectorAll: what => what.startsWith("form") ? [form, ...others] : [form, ...others].flatMap(({elements}) => elements), body: {replaceWith: body => { out.body = body; }}};
  vm.runInNewContext(code, {window, document, location: place, history, URL, URLSearchParams, Event, Map,
    setTimeout: run => { waiting.push(run); },
    FormData: class { *[Symbol.iterator]() { yield ["token", "t"]; } },
    DOMParser: class { parseFromString(text) { return {title: "終了しました", body: text}; } },
    confirm: text => { out.asked.push(text); return answers.shift(); },
    fetch: async (url, {body, headers}) => {
      out.sent.push([url.pathname, String(body), headers["X-Planner-Page"]]);
      const {status = 204, headers: names = {}, text = ""} = responses.shift();
      return {status, ok: status < 400, headers: {get: name => names[name] ?? null}, text: async () => text};
    }});
  out.history = history;
  out.leaves = () => window.dispatchEvent();
  out.fire = async (name, event) => {
    event = {defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...event};
    for (const act of on[name]) await act(event);
    return event.defaultPrevented;
  };
  out.submit = (stop, submitter = null) => { form.stop = stop; return out.fire("submit", {target: form, submitter}); };
  out.click = (link, more) => out.fire("click", {target: {closest: () => link}, button: 0, ...more});
  return out;
}
const link = (more = {}) => ({href: "http://127.0.0.1:1/items", origin: "http://127.0.0.1:1", target: "", hasAttribute: () => false, ...more});
const field = (value, more = {}) => ({type: "text", tagName: "INPUT", matches: () => true, defaultValue: "1", value, ...more});

test("a link replaces the page, and one for a new tab is left alone", async () => {
  const p = page();
  assert.equal(await p.click(link()), true);
  assert.deepEqual(p.went, ["http://127.0.0.1:1/items"]);
  for (const more of [{ctrlKey: true}, {shiftKey: true}, {button: 1}]) assert.equal(await p.click(link(), more), false);
  assert.equal(await p.click(link({target: "_blank"})), false);
  assert.equal(await p.click(link({origin: "http://example.invalid"})), false);
  assert.equal(p.went.length, 1);
  p.history.pushState(null, "", "/daily");
  assert.deepEqual(p.replaced, ["/daily"]);
});

test("a save goes where the server says, and loads the same page again", async () => {
  const p = page({responses: [{headers: {"X-Planner-Location": "/table"}}]});
  await p.submit();
  assert.deepEqual([p.sent[0], p.went], [["/edit/years", "token=t", "true"], ["http://127.0.0.1:1/table"]]);
  const same = page({responses: [{headers: {"X-Planner-Location": "/settings#years"}}]});
  await same.submit();
  assert.deepEqual([same.went.length, same.reloaded, same.history.scrollRestoration], [0, 1, "manual"]);
});

test("an answer keeps its own address, unless its page can be asked for anew", async () => {
  const p = page({responses: [{headers: {"X-Planner-Location": "/shown/ab"}}]});
  await p.submit();
  assert.deepEqual(p.went, ["http://127.0.0.1:1/shown/ab"]);
  assert.deepEqual(page({href: p.went[0]}).replaced, []);  // To load it again shows the same message.
  assert.deepEqual(page({href: p.went[0], home: "/settings?span=6"}).replaced, ["/settings?span=6"]);
  assert.deepEqual(page({home: "/settings?span=6"}).replaced, []);
});

test("the end closes the window at once when nothing is lost", async () => {
  const p = page({fields: [field("1"), field("x", {matches: () => false}), field("x", {type: "hidden"})],
                  responses: [{status: 200, text: "終"}]});
  await p.submit(true);
  assert.deepEqual([p.asked.length, p.closed, p.body], [0, 1, "終"]);
});

test("the end asks before input is lost, and an answer of no changes nothing", async () => {
  for (const lost of [{fields: [field("2")]}, {blocked: true}]) {
    const no = page({...lost, answers: [false]});
    await no.submit(true);
    assert.deepEqual([no.asked.length, no.sent.length, no.closed], [1, 0, 0]);
    const yes = page({...lost, answers: [true], responses: [{status: 200}]});
    await yes.submit(true);
    assert.deepEqual([yes.sent[0][1], yes.closed], ["token=t", 1]);
    assert.equal(yes.leaves(), true);
  }
});

test("a failure is told and can be tried again", async () => {
  const p = page({responses: []});
  await p.submit();
  assert.match(p.note, /読み直して/);
  await p.submit();
  assert.equal(p.sent.length, 2);
});

test("a second press while the next page is on its way sends nothing", async () => {
  const p = page({responses: [{headers: {"X-Planner-Location": "/table"}}, {headers: {"X-Planner-Location": "/table"}}]});
  await p.submit();
  p.later();  // However long the next page takes.
  await p.submit();
  assert.deepEqual([p.sent.length, p.went], [1, ["http://127.0.0.1:1/table", "http://127.0.0.1:1/table"]]);
});

test("after a move that was broken off, nothing that was typed since is dropped unasked", async () => {
  const saved = {headers: {"X-Planner-Location": "/table"}};
  const broken = async (answers, responses = []) => {
    const own = field("2"), other = field("1"), box = {elements: [other], getAttribute: () => "post"};
    const p = page({fields: [own], others: [box], answers, responses: [saved, ...responses]});
    await p.submit();
    return {p, own, other, box};
  };
  // Another field, and then a save, the end, a link or another form: each asks, and a no leaves all as it is.
  for (const act of [p => p.submit(), p => p.submit(true), p => p.click(link())]) {
    const {p, other} = await broken([false]);
    other.value = "5";
    await act(p);
    assert.deepEqual([p.asked.length, p.sent.length, p.went.length, p.closed, other.value], [1, 1, 1, 0, "5"]);
  }
  // After a yes the save is sent. It is a new one.
  let {p, own, other} = await broken([true], [saved]);
  other.value = "5";
  await p.submit();
  assert.deepEqual([p.asked.length, p.sent.length, p.went.length], [1, 2, 2]);
  // The same field changed once more is saved once more.
  ({p, own} = await broken([], [saved]));
  own.value = "3";
  await p.submit();
  assert.deepEqual([p.asked.length, p.sent.length], [0, 2]);
  // Also when it was changed by a button of the page, which tells no event, or another button sends the form.
  ({p} = await broken([], [saved]));
  await p.submit(false, {hasAttribute: () => false});
  assert.equal(p.sent.length, 2);
  // A no, or a failure, is not a save: the same press after it sends, and does not just move on.
  ({p, own, other} = await broken([false, true], [saved]));
  own.value = "3";
  other.value = "5";
  await p.submit();
  await p.submit();
  assert.deepEqual([p.asked.length, p.sent.length], [2, 2]);
  ({p, own} = await broken([]));  // No answer comes for the second one.
  own.value = "3";
  await p.submit();
  await p.submit();
  assert.deepEqual([p.sent.length, p.went.length], [3, 1]);
  // Nothing touched: the same save is not sent again.
  ({p} = await broken([]));
  await p.submit();
  assert.deepEqual([p.asked.length, p.sent.length, p.went.length], [0, 1, 2]);
  // Nor does a yes from before the move was broken off hold for the next try.
  const old = page({others: [{elements: [field("5")]}], answers: [true, false], responses: [saved]});
  await old.submit();
  await old.submit();
  assert.deepEqual([old.asked.length, old.sent.length, old.went.length], [2, 1, 1]);
});

test("a yes to losing input counts for that move only", async () => {
  const p = page({blocked: true, answers: [true]});  // The sending fails, and the page stays.
  await p.submit();
  assert.match(p.note, /読み直して/);
  assert.equal(p.leaves(), false);
  const q = page({blocked: true, answers: [true], responses: [{headers: {"X-Planner-Location": "/table"}}]});
  await q.submit();
  assert.equal(q.leaves(), true);
  await q.fire("keydown", {});  // The move was broken off, and the user goes on here.
  assert.equal(q.leaves(), false);
});

test("input in another form is not dropped without asking, by a save or by a link", async () => {
  const others = [{elements: [field("2")]}];
  const no = page({others, answers: [false, false]});
  await no.submit();
  assert.equal(await no.click(link()), true);
  assert.deepEqual([no.asked.length, no.sent.length, no.went.length], [2, 0, 0]);
  const yes = page({others, answers: [true]});
  await yes.click(link());
  assert.deepEqual([yes.asked.length, yes.went.length], [1, 1]);
  const own = page({fields: [field("2")], responses: [{headers: {"X-Planner-Location": "/table"}}]});
  await own.submit();
  assert.deepEqual([own.asked.length, own.sent.length], [0, 1]);  // What is being saved is not lost.
});

test("a field that is back at its first value is not asked about", async () => {
  const p = page({fields: [field("1")], responses: [{status: 200}]});
  await p.fire("focusin", {target: field("filled in", {isConnected: true, form: {getAttribute: () => "post"}})});
  await p.submit(true);
  assert.deepEqual([p.asked.length, p.closed], [0, 1]);
});

test("what was typed into a dialog that is closed again is not asked about", async () => {
  for (const shown of [false, true]) {
    const p = page({answers: [false]}), box = field("", {isConnected: true, checkVisibility: () => shown});
    await p.fire("focusin", {target: box});
    box.value = "7";
    await p.click(link());
    assert.deepEqual([p.asked.length, p.went.length], shown ? [1, 0] : [0, 1]);
  }
});

test("a save that would drop other input asks before it is sent", async () => {
  const no = page({blocked: true, answers: [false]});
  await no.submit();
  assert.deepEqual([no.asked.length, no.sent.length], [1, 0]);
  const yes = page({blocked: true, answers: [true], responses: [{headers: {"X-Planner-Location": "/table"}}]});
  await yes.submit();
  assert.deepEqual([yes.asked.length, yes.sent.length, yes.went.length], [1, 1, 1]);
  assert.deepEqual([no.leaves(), yes.leaves()], [false, true]);
});
