const test = require("node:test");
const assert = require("node:assert/strict");
const {guard, single} = require("../../planner/static/table.js");

test("leave or close with unsaved transfers", () => {
  let calls = 0;
  const event = {preventDefault() { calls++; }};
  guard(event, []);
  assert.equal(calls, 0);
  guard(event, [{}]);
  assert.equal(calls, 1);
  assert.equal(event.returnValue, true);
});

test("repeat Enter", async () => {
  let count = 0;
  const send = single(async () => count++);
  await Promise.all([send(), send()]);
  assert.equal(count, 1);
  await send();
  assert.equal(count, 2);
});

test("a day step keeps the transfer in memory and cancel clears the exit guard", async () => {
  const vm = require("node:vm");
  const fs = require("node:fs");
  const path = require("node:path");
  const events = {};
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.dataset = {};
      this.children = [];
      this.isConnected = true;
      this.style = {setProperty() {}};
    }
    after(node) { this.next = node; }
    getBoundingClientRect() { return {top: 0}; }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    add(tag) {
      const child = new Element(tag);
      this.append(child);
      return child;
    }
    createTHead() { return this.add("thead"); }
    createTBody() { return this.add("tbody"); }
    insertRow() { return this.add("tr"); }
    insertCell() { return this.add("td"); }
    get rows() { return this.children; }
    *walk() {
      yield this;
      for (const child of this.children) if (child instanceof Element) yield* child.walk();
    }
    querySelectorAll() { return [...this.walk()].filter(n => n.dataset.row); }
    querySelector(wanted) { return wanted === "form" || wanted === ".sheet-error" ? undefined : [...this.walk()].find(n => n.tag === "button"); }
    setAttribute() {}
    removeAttribute() {}
    closest() { return null; }
    scrollTo() {}
    scrollIntoView() {}
    focus() {}
  }
  const root = new Element("section");
  const today = "2026-11-24";
  const f = {kind: "transfer", day: "2026-11-25", id: "7", account_id: "1", to_account_id: "2", yen: "1", done: false};
  const state = {today, last: "2026-12-31", snapshot: today + ":0", accounts: [["1", "<A>"], ["2", "B"]], items: [],
    flows: [f], periods: [], adjustments: [], past: [],
    balances: {[today]: {"1": "2", "2": "0"}, [f.day]: {"1": "1", "2": "1"}}};
  root.dataset.sheet = JSON.stringify(state);
  const requests = [];
  const source = fs.readFileSync(path.join(__dirname, "../../planner/static/table.js"), "utf8");
  vm.runInNewContext(source, {
    location: {hash: ""},
    document: {querySelector: () => root, createElement: tag => new Element(tag), addEventListener() {}, getElementById: () => new Element("div")},
    window: {addEventListener(type, fn) { events[type] = fn; }},
    clearTimeout, setTimeout,
    ResizeObserver: class { observe() {} },
    crypto: require("node:crypto").webcrypto,
    async fetch(url, options) {
      const payload = JSON.parse(options.body);
      requests.push(payload);
      return {ok: true, json: async () => ({...state, moves: payload.moves, flows: [{...f, day: today}]})};
    }
  });
  const find = text => [...root.walk()].find(n => n.textContent === text);
  assert.ok(find("<A>→B") && find("1"));
  find("◀").onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests[0].action, "preview");
  assert.equal(requests[0].moves[0].day, today);
  assert.ok(Object.values(requests[0].moves[0]).every(v => typeof v === "string"));
  let warned = 0;
  const event = {preventDefault() { warned++; }};
  events.beforeunload(event);
  assert.equal(warned, 1);
  find("やめる").onclick();
  events.beforeunload(event);
  assert.equal(warned, 1);
  assert.equal(requests.length, 1);
});

test("days and ranges read like the calendar, with the year only where it changes", () => {
  const {short, range} = require("../../planner/static/table.js");
  assert.equal(short("2027-01-04"), "1/4（月）");
  assert.equal(short("2028-02-29"), "2/29（火）");
  assert.equal(range({start: "2026-12-31", end: "2026-12-31"}, "2026-12-27"), "12/31（木）");
  assert.equal(range({start: "2026-12-31", end: "2027-01-02"}, "2026-12-27"), "12/31（木）〜2027年1/2（土）");
  assert.equal(range({start: "2028-01-01", end: "2028-01-03"}, "2026-12-27"), "2028年1/1（土）〜1/3（月）");
});

test("an account that ended has no column until a day it was used is shown", () => {
  const {inUse} = require("../../planner/static/table.js");
  const accounts = [["1", "甲"], ["2", "乙"], ["3", "丙"]];
  const balances = {"2026-12-20": {1: "5", 2: "0", 3: "-4"}, "2026-12-27": {1: "5", 2: "0", 3: ""},
                    "2027-01-01": {1: "5", 2: "不明", 3: ""}};
  assert.deepEqual(inUse(accounts, balances, ["2026-12-27", "2027-01-01"]).map(a => a[0]), ["1", "2"]);
  assert.deepEqual(inUse(accounts, balances, Object.keys(balances)).map(a => a[0]), ["1", "2", "3"]);
});

test("save does not drop an amount that was typed but not tried yet", async () => {
  const vm = require("node:vm");
  const fs = require("node:fs");
  const path = require("node:path");
  class Node {
    constructor(tag) { Object.assign(this, {tag, kids: [], dataset: {}, attributes: {}, style: {setProperty() {}}}); }
    append(...nodes) { for (const node of nodes) { if (node instanceof Node) node.parent = this; this.kids.push(node); } }
    add(node) { const child = node instanceof Node ? node : new Node(node); this.append(child); return child; }
    replaceChildren(...nodes) { for (const node of this.kids) if (node instanceof Node) node.parent = null; this.kids = []; this.append(...nodes); }
    replaceWith(node) { this.parent.kids[this.parent.kids.indexOf(this)] = node; node.parent = this.parent; this.parent = null; }
    createTHead() { return this.add("thead"); }
    createTBody() { return this.add("tbody"); }
    insertRow() { return this.add("tr"); }
    insertCell() { return this.add("td"); }
    get rows() { return this.kids; }
    get childNodes() { return this.kids; }
    get isConnected() { let node = this; while (node.parent) node = node.parent; return node === root; }
    *walk() { yield this; for (const kid of this.kids) if (kid instanceof Node) yield* kid.walk(); }
    querySelector(wanted) {
      return [...this.walk()].find(n => wanted === ".sheet-error" ? n.className === "sheet-error" : n.tag === wanted.split(/[^a-z]/)[0]);
    }
    querySelectorAll(wanted) { return [...this.walk()].filter(n => wanted === "select" ? n.tag === "select" : n.dataset.row); }
    closest(wanted) {
      if (wanted === "#planner") return {dataset: {}};
      let node = this;
      while (node && !(wanted === "tr" ? node.tag === "tr" : node.dataset.row)) node = node.parent;
      return node;
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    getAttribute(name) { return this.attributes[name]; }
    hasAttribute(name) { return name in this.attributes; }
    removeAttribute(name) { delete this.attributes[name]; }
    getBoundingClientRect() { return {top: 0}; }
    requestSubmit() { this.onsubmit({preventDefault() {}}); }
    after(node) { const kids = this.parent.kids; kids.splice(kids.indexOf(this) + 1, 0, node); node.parent = this.parent; }
    remove() { const kids = this.parent.kids; kids.splice(kids.indexOf(this), 1); this.parent = null; }
    scrollTo() {}
    scrollIntoView() {}
    focus() {}
    select() {}
    addEventListener() {}
  }
  const root = new Node("section"), slot = new Node("div");
  const menu = {parentNode: {open: true}, focus() { this.focused = true; }};
  const today = "2026-11-24", day = "2026-11-25";
  let yen = "60000", fails = false;
  const state = () => ({today, last: "2026-12-31", snapshot: today + ":0", notice: "保存しました。", undo: "予定の変更（1件）",
    accounts: [["1", "甲"], ["2", "乙"]], items: [], periods: [], adjustments: [], past: [],
    flows: [{kind: "transfer", day, id: "7", account_id: "1", to_account_id: "2", yen, done: false}],
    balances: {[today]: {1: "2", 2: "0"}, [day]: {1: "1", 2: "1"}}});
  root.dataset.sheet = JSON.stringify(state());
  const requests = [];
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../planner/static/table.js"), "utf8"), {
    location: {hash: ""},
    document: {querySelector: () => root, createElement: tag => new Node(tag), addEventListener() {}, getElementById: id => ({"undo-menu": slot, "more-menu": menu})[id] || null},
    window: {addEventListener() {}}, crypto: require("node:crypto").webcrypto, setTimeout, clearTimeout,
    ResizeObserver: class { observe() {} }, htmx: {process() {}},
    Option: function (text, value) { return Object.assign(new Node("option"), {textContent: text, value}); },
    FormData: function (form) { return [...form.walk()].filter(n => n.name).map(n => [n.name, n.value || ""]); },
    fetch: async (url, options) => {
      const sent = JSON.parse(options.body);
      requests.push(sent);
      if (sent.moves) yen = sent.moves[0].yen;
      if (fails) return {ok: false, json: async () => "元に戻せませんでした。"};
      return {ok: true, json: async () => ({...state(), moves: sent.moves})};
    }
  });
  const all = () => [...root.walk()];
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const save = () => all().find(n => n.textContent === "保存");
  const undo = () => all().filter(n => n.id === "undo");
  assert.deepEqual([undo()[0].textContent, undo()[0].title, undo()[0].disabled], ["↶ 元に戻す", "戻す操作：予定の変更（1件）", false]);
  all().find(n => n.textContent === "▶").onclick();
  await wait(20);
  assert.match(undo()[0].title, /試しを保存するか/);
  assert.equal(undo()[0].disabled, true);
  all().find(n => n.id === "sheet-flow-7").onclick();
  all().find(n => n.name === "yen").value = "70000";
  save().onclick();
  await wait(20);
  assert.deepEqual(requests.map(r => [r.action, r.moves[0].yen]), [["preview", "60000"], ["preview", "70000"]]);
  assert.match(root.kids[2].textContent, /もう一度「保存」/);
  save().onclick();
  await wait(20);
  assert.deepEqual([requests[2].action, requests[2].moves[0].yen], ["save", "70000"]);
  // It stands above the table, once, and not in the menu.
  assert.deepEqual([undo().length, undo()[0].disabled, slot.kids.length], [1, false, 0]);
  undo()[0].onclick();
  await wait(20);
  assert.equal(requests[3].action, "undo");
  // What was told about a failure goes away with the next success.
  const told = () => all().filter(n => n.className === "sheet-error").map(n => n.textContent);
  for (fails of [true, false]) {
    undo()[0].onclick();
    await wait(20);
    assert.deepEqual(told(), fails ? ["元に戻せませんでした。"] : []);
  }
});
