"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../planner/static/planner.js"), "utf8");

function setup(tab = "/daily") {
  const handlers = new Map();
  const origin = "http://localhost:8896";
  const initial = tab + "?month=2026-11&span=3&days=moving&account=2";
  const snapshot = "2026-11-24:0";
  const planner = {dataset: {snapshot, selection: initial}, addEventListener() {}};
  const reload = {setAttribute(key, value) { this[key] = value; }};
  const notice = {hidden: true, querySelector: () => reload};
  const error = {hidden: false};
  const location = {origin, search: ""};
  const ids = new Map([["planner", planner], ["snapshot-notice", notice], ["daily-error", error], ["header-error", error], ["chart-error", error], ["edit-error", {hidden: true}]]);
  const document = {
    documentElement: {classList: new Set()},
    getElementById: id => ids.get(id),
    addEventListener: (type, handler) => handlers.set(type, handler),
  };
  const aborts = [];
  vm.runInNewContext(source, {URL, URLSearchParams, document, location,
    htmx: {trigger(elt, type) { if (type === "htmx:abort") aborts.push(elt); }},
    window: {addEventListener(type, handler) { handlers.set(type, handler); }, scrollTo() {}}});
  function dispatch(type, detail) {
    let prevented = false;
    handlers.get("htmx:" + type)({detail, preventDefault() { prevented = true; }});
    return prevented;
  }
  return {dispatch, location, notice, reload, error, ids, planner, handlers, aborts};
}

test("a retained link sends only its change on top of the current URL", () => {
  const {dispatch, location, error} = setup();
  location.search = "?month=2026-12&span=6&days=moving&account=3";
  const request = {
    elt: {dataset: {selectionKey: "days", selectionValue: "all", status: "daily"}},
    path: "/parts/daily?month=2026-11&span=3&days=all&account=2",
    parameters: {},
    headers: {},
  };
  assert.equal(dispatch("configRequest", request), false);
  assert.equal(request.path, "/parts/daily");
  assert.deepEqual(request.parameters, {month: "2026-12", span: "6", days: "all", account: "3"});
  assert.equal(request.headers["X-Planner-Snapshot"], "2026-11-24:0");
  assert.equal(error.hidden, true);
});

test("a newer month request and browser history reject older responses", () => {
  const {dispatch, handlers, planner, aborts} = setup();
  const request = (selectionKey, selectionValue, status) => ({
    elt: {dataset: {selectionKey, selectionValue, status}},
    path: "/parts/" + (status === "header" ? "month" : "daily"), parameters: {}, headers: {},
  });
  const month = request("month", "2026-12", "header");
  const days = request("days", "all", "daily");
  for (const outgoing of [month, days]) assert.equal(dispatch("configRequest", outgoing), false);
  const response = requestConfig => ({
    requestConfig, xhr: {getResponseHeader: () => planner.dataset.snapshot}, shouldSwap: false,
  });
  assert.equal(dispatch("beforeSwap", response(month)), true);
  assert.equal(dispatch("beforeSwap", response(days)), false);
  handlers.get("popstate")();
  assert.deepEqual(aborts, [planner]);
  assert.equal(dispatch("beforeSwap", response(days)), true);
});

test("a changed snapshot blocks swaps even when a second response still has the old snapshot", () => {
  const {dispatch, notice, ids} = setup();
  ids.set("last-edit", {hidden: false, setAttribute(attribute) { this[attribute] = true; }});
  const requestConfig = {elt: {dataset: {selectionKey: "month"}}};
  assert.equal(dispatch("beforeSwap", {
    requestConfig, xhr: {getResponseHeader: () => "2026-11-25:0"}, shouldSwap: false,
  }), true);
  assert.equal(notice.hidden, false);
  assert.equal(ids.get("last-edit").hidden, true);
  assert.equal(dispatch("beforeSwap", {
    requestConfig, xhr: {getResponseHeader: () => "2026-11-24:0"}, shouldSwap: true,
  }), true);
});

test("a save replaces the planner and rejects old responses from every region", () => {
  const {dispatch, location, ids, planner} = setup();
  location.search = "?month=2026-12&span=6&days=all&account=3";
  const request = dataset => ({
    elt: {dataset}, path: "/edit/1?span=3", parameters: {}, headers: {},
  });
  const chart = request({selectionKey: "span", selectionValue: "12", status: "chart"});
  const month = request({selectionKey: "month", selectionValue: "2027-01", status: "daily"});
  const editor = request({edit: ""});
  const post = {...request({edit: ""}), verb: "post"};
  for (const outgoing of [chart, month, editor, post]) {
    assert.equal(dispatch("configRequest", outgoing), false);
  }
  assert.equal(post.path, "/edit/1?month=2026-12&span=6&days=all&account=3");
  assert.equal(dispatch("configRequest", request({edit: ""})), true);

  const open = {open: true, dataset: {detailKey: "estimate"}};
  const scroll = {id: "candidate-scroll", scrollLeft: 5, scrollTop: 25};
  planner.querySelectorAll = selector => selector.startsWith("details") ? [open] : [scroll];
  const fresh = {dataset: {snapshot: "2026-11-24:1", selection: planner.dataset.selection}};
  const kept = {open: false, dataset: {detailKey: "estimate"}};
  const newScroll = {id: scroll.id, scrollTo(left, top) { this.position = [left, top]; }};
  fresh.querySelectorAll = selector => selector.startsWith("details") ? [kept] : [newScroll];
  const headers = {"X-Planner-Saved": "true", "X-Planner-Snapshot": fresh.dataset.snapshot};
  const saved = {requestConfig: post, xhr: {status: 200, getResponseHeader: key => headers[key]}};
  assert.equal(dispatch("beforeSwap", saved), false);
  assert.equal(saved.target, planner);
  ids.set("planner", fresh);
  dispatch("afterSwap", saved);
  dispatch("afterRequest", saved);
  assert.equal(kept.open, true);
  assert.deepEqual(newScroll.position, [5, 25]);

  for (const old of [chart, month, editor]) {
    assert.equal(dispatch("beforeSwap", {
      requestConfig: old, xhr: {getResponseHeader: () => "2026-11-24:0"}, shouldSwap: true,
    }), true);
  }
  assert.equal(ids.get("snapshot-notice").hidden, true);
});

test("422 and 409 editor fragments swap in place and a rejected source keeps the form", () => {
  const {dispatch, ids, notice, reload} = setup();
  const undo = {hidden: false, setAttribute(key) { this[key] = true; }};
  ids.set("last-edit", undo);
  for (const status of [422, 409, 403]) {
    const post = {
      elt: {dataset: {edit: ""}}, path: "/edit/1", verb: "post", parameters: {}, headers: {},
    };
    assert.equal(dispatch("configRequest", post), false);
    const response = {
      requestConfig: post,
      xhr: {status, getResponseHeader: name => {
        if (name === "X-Planner-Editor" && status !== 403) return "true";
        if (name === "X-Planner-Selection") return "/daily?month=2026-12&account=2&days=all&span=6";
        return null;
      }},
      shouldSwap: false,
    };
    assert.equal(dispatch("beforeSwap", response), false);
    assert.equal(response.shouldSwap, status !== 403);
    dispatch("afterRequest", response);
    assert.equal(ids.get("edit-error").hidden, status !== 403);
  }
  assert.equal(ids.get("edit-error").textContent, "更新元を確認できません。");
  assert.equal(notice.hidden, false);
  assert.equal(undo.hidden, true);
  assert.equal(reload.href, "/daily?month=2026-12&account=2&days=all&span=6");
});

test("tab, month, and edit links follow the current chart selection", () => {
  const {dispatch, location, ids, planner} = setup("/overview");
  const link = {href: location.origin + "/edit/undo/9?month=2026-11&span=3&days=moving&account=2"};
  const monthTab = {href: location.origin + "/daily?month=2026-11", dataset: {}};
  const monthLink = {href: location.origin + "/daily?month=2027-01", dataset: {monthLink: ""}};
  const outlookTab = {href: location.origin + "/", dataset: {}};
  const settingsTab = {href: location.origin + "/settings?month=2026-11", dataset: {}};
  planner.querySelectorAll = selector => {
    if (selector.includes("a[data-undo]")) return [link];
    if (selector.includes("a[data-tab]")) return [outlookTab, monthTab, monthLink, settingsTab];
    return [];
  };
  const chart = {id: "chart", querySelector: () => null};
  ids.set(chart.id, chart);
  const requestConfig = {elt: {dataset: {selectionKey: "span", status: "chart"}}};
  const xhr = {status: 200, getResponseHeader: () => "2026-11-24:0"};
  assert.equal(dispatch("beforeSwap", {requestConfig, xhr, target: chart, shouldSwap: true}), false);
  location.search = "?month=2026-12&span=6&days=all&account=3";
  dispatch("afterRequest", {requestConfig, xhr});
  assert.equal(link.href, "/edit/undo/9?month=2026-12&span=6&days=all&account=3&view=overview");
  assert.equal(outlookTab.href, "/?span=6&account=3");
  assert.equal(monthTab.href, "/daily?month=2026-12&span=6&days=all&account=3&view=month");
  assert.equal(monthLink.href, "/daily?month=2027-01&span=6&days=all&account=3&view=month");
  assert.equal(settingsTab.href, "/settings?month=2026-12&span=6&days=all&account=3");
});

test("changing flow kind hides and disables the fields that do not apply", () => {
  const {handlers} = setup();
  const sourcePrefix = {};
  const kind = {name: "kind", value: "transfer", closest: () => fields};
  const labels = ["item", "destination"].map(flowField => ({
    dataset: {flowField}, select: {}, querySelector() { return this.select; },
  }));
  const fields = {
    querySelector(selector) {
      return {"[name=forecast_on]": {value: "2026-11-24"}, "[name=kind]": kind,
        "[data-source-prefix]": sourcePrefix}[selector];
    },
    querySelectorAll: selector => selector === "[data-flow-field]" ? labels : [],
  };
  for (const value of ["transfer", "income", "expense"]) {
    kind.value = value;
    handlers.get("change")({target: kind});
    const transfer = value === "transfer";
    const hidden = [transfer, !transfer];
    assert.deepEqual(labels.map(label => label.hidden), hidden);
    assert.deepEqual(labels.map(label => label.select.disabled), hidden);
    assert.equal(sourcePrefix.hidden, !transfer);
  }
});

function modalSetup() {
  const events = new Map();
  const surface = (id) => ({
    id, hidden: false, isConnected: true, textContent: "", innerHTML: "<h2>内訳</h2>",
    listeners: {}, fields: [], dataset: {},
    addEventListener(type, handler) { this.listeners[type] = handler; },
    setAttribute(key, value) { this[key] = value; },
    focus(options) { document.activeElement = this; this.focusOptions = options; },
    querySelectorAll() { return this.fields; },
    querySelector() { return title; },
    getBoundingClientRect() { return {left: 10, top: 10, right: 90, bottom: 90}; },
  });
  const elements = new Map();
  for (const id of ["planner", "planner-dialog", "modal-content", "modal-title", "modal-error",
    "modal-back", "modal-close", "modal-discard", "discard-title", "discard-confirm", "discard-cancel",
    "snapshot-notice", "edit-error", "tab-content"]) elements.set(id, surface(id));
  const title = elements.get("modal-title");
  const content = elements.get("modal-content");
  const dialog = elements.get("planner-dialog");
  const planner = elements.get("planner");
  const document = {
    documentElement: {classList: new Set()},
    getElementById: id => elements.get(id),
    addEventListener: (type, handler) => events.set(type, handler),
  };
  const scrolls = [];
  Object.assign(dialog, {
    open: false, showModal() { this.open = true; }, close() { this.open = false; },
    contains(control) { return control.inside; },
  });
  Object.assign(planner, {
    classList: {add() {}},
    dataset: {snapshot: "2026-11-24:0", selection: "/daily?month=2026-11&days=all"},
  });
  const window = {scrollX: 12, scrollY: 30, scrollTo(...position) { scrolls.push(position); },
    addEventListener: (type, handler) => events.set(type, handler),
    removeEventListener: type => events.delete(type)};
  let reloads = 0;
  const location = {origin: "http://localhost:8896", search: "", reload() { reloads += 1; }};
  vm.runInNewContext(source, {URL, URLSearchParams, document, window, location,
    htmx: {process() {}, trigger() {}, swap(target, html) { target.innerHTML = html; }}});
  function dispatch(name, detail) {
    let prevented = false;
    events.get("htmx:" + name)({detail, preventDefault() { prevented = true; }});
    return prevented;
  }
  function request(id, {inside = false, verb = "get", path = "/edit/1", parameters = {}} = {}) {
    const elt = Object.assign(surface(id), {inside, dataset: {edit: ""}});
    elements.set(id, elt);
    const config = {elt, verb, path, headers: {}, parameters};
    assert.equal(dispatch("configRequest", config), false);
    assert.equal(config.headers["X-Planner-Modal"], "true");
    return config;
  }
  function respond(config, headers = {"X-Planner-Editor": "true"}, status = 200) {
    const xhr = {status, responseText: status === 200 ? "<h2>元の定期</h2>" : "", getResponseHeader: key => headers[key]};
    const detail = {requestConfig: config, xhr, shouldSwap: status === 200};
    const prevented = dispatch("beforeSwap", detail);
    if (!prevented && detail.shouldSwap) dispatch("afterSwap", detail);
    dispatch("afterRequest", detail);
    return {prevented, detail};
  }
  function navigate(search) {
    let stopped = false;
    location.search = search;
    events.get("popstate")({stopImmediatePropagation() { stopped = true; }});
    return stopped;
  }
  return {elements, document, dialog, content, title, scrolls, request, respond, dispatch, surface,
    navigate, reloads: () => reloads, pageExit() {
      let prevented = false;
      events.get("beforeunload")?.({preventDefault() { prevented = true; }});
      return prevented;
    }};
}

test("dirty modal asks before Escape or backdrop dismissal and restores focus and scroll", () => {
  const {elements, document, dialog, content, title, scrolls, request, respond} = modalSetup();
  const field = {name: "memo", value: "", checked: false};
  content.fields = [field];
  const opening = request("cell-2026-11-24-income");
  respond(opening);
  assert.equal(dialog.open, true);
  assert.equal(document.activeElement, title);
  field.value = "架空の下書き";
  let canceledNative = false;
  dialog.listeners.cancel({preventDefault() { canceledNative = true; }});
  assert.equal(canceledNative, true);
  assert.equal(dialog["aria-labelledby"], "discard-title");
  elements.get("discard-cancel").listeners.click();
  assert.equal(content.hidden, false);
  assert.equal(field.value, "架空の下書き");
  dialog.listeners.pointerdown({target: dialog});
  dialog.listeners.click({target: dialog, clientX: 5, clientY: 5});
  assert.equal(elements.get("modal-discard").hidden, false);
  elements.get("discard-confirm").listeners.click();
  assert.equal(dialog.open, false);
  assert.equal(document.activeElement, opening.elt);
  assert.deepEqual(opening.elt.focusOptions.preventScroll, true);
  assert.ok(scrolls.every(position => position[0] === 12 && position[1] === 30));
});

test("modal ignores older openings, guards double submission and focuses the replacement cell", () => {
  const {elements, document, dialog, surface, request, respond, dispatch} = modalSetup();
  const older = request("old-cell");
  const opening = request("cell-2026-11-24-expense");
  assert.equal(respond(older).prevented, true);
  assert.equal(dialog.open, false);
  respond(opening);
  const inner = request("row-detail", {inside: true, path: "/edit/recurrences/1"});
  assert.match(inner.path, /view=month/);
  respond(inner);
  assert.equal(elements.get("modal-back").hidden, false);
  elements.get("modal-back").listeners.click();

  const save = request("save", {inside: true, verb: "post"});
  assert.equal(dispatch("configRequest", {...save}), true);
  const replacement = surface(opening.elt.id);
  opening.elt.isConnected = false;
  elements.set(replacement.id, replacement);
  const {detail} = respond(save, {"X-Planner-Saved": "true", "X-Planner-Snapshot": "2026-11-24:1",
    "X-Planner-Selection": "/daily?month=2026-11&days=all"});
  assert.equal(detail.target.id, "tab-content");
  assert.equal(dialog.open, false);
  assert.equal(document.activeElement, replacement);
  // A save response can emit afterSwap from several swapped regions.
  dispatch("afterSwap", detail);
  assert.equal(dialog.open, false);
});

test("authorization errors keep the modal input and late inner responses stay closed", () => {
  const {elements, dialog, content, request, respond} = modalSetup();
  const fields = [{name: "memo", value: "初期値"}];
  content.fields = fields;
  respond(request("cell"));
  fields[0].value = "入力中";
  const post = request("save", {inside: true, verb: "post"});
  const {detail} = respond(post, {"X-Planner-Modal-Error": "true"}, 403);
  assert.equal(detail.shouldSwap, false);
  assert.equal(elements.get("modal-error").textContent, "更新元を確認できません。");
  assert.equal(fields[0].value, "入力中");
  fields[0].value = "初期値";
  const late = request("inner", {inside: true});
  elements.get("modal-close").listeners.click();
  assert.equal(dialog.open, false);
  assert.equal(respond(late).prevented, true);
  assert.equal(dialog.open, false);
});

test("a late recurrence response asks before replacing edits entered during the request", () => {
  const {elements, dialog, content, request, respond} = modalSetup();
  const field = {name: "memo", value: ""};
  content.fields = [field];
  respond(request("row"));
  const first = request("recurrence", {inside: true, path: "/edit/recurrences/1"});
  field.value = "応答待ちに入力";
  assert.equal(respond(first).prevented, true);
  assert.equal(dialog["aria-labelledby"], "discard-title");
  assert.equal(content.innerHTML, "<h2>内訳</h2>");
  elements.get("discard-cancel").listeners.click();
  assert.equal(dialog.open, true);
  assert.equal(field.value, "応答待ちに入力");

  field.value = "";
  const second = request("recurrence", {inside: true, path: "/edit/recurrences/1"});
  field.value = "新しい下書き";
  assert.equal(respond(second).prevented, true);
  elements.get("discard-confirm").listeners.click();
  assert.equal(content.innerHTML, "<h2>元の定期</h2>");
  assert.equal(dialog.open, true);
});

test("back and forward protect draft input, including while a save is pending", () => {
  const {elements, dialog, content, request, respond, dispatch, navigate, reloads, pageExit} = modalSetup();
  const field = {name: "memo", value: ""};
  content.fields = [field];
  respond(request("row"));
  field.value = "履歴を移動しても残る入力";
  assert.equal(pageExit(), true);
  assert.equal(navigate("?month=2026-10"), true);
  assert.equal(dialog["aria-labelledby"], "discard-title");
  elements.get("discard-cancel").listeners.click();
  assert.equal(dialog.open, true);
  assert.equal(reloads(), 0);

  const save = request("save", {inside: true, verb: "post", parameters: {op: "save_plan"}});
  assert.match(save.path, /month=2026-11/);
  dispatch("beforeSend", {requestConfig: save});
  assert.equal(content.inert, true);
  assert.equal(elements.get("modal-close").disabled, true);
  assert.equal(navigate("?month=2026-11"), true);
  assert.equal(dialog.open, true);
  respond(save, {}, 403);
  assert.equal(content.inert, false);
  assert.equal(elements.get("modal-close").disabled, false);
  assert.equal(field.value, "履歴を移動しても残る入力");

  assert.equal(navigate("?month=2026-10"), true);
  assert.equal(dialog["aria-labelledby"], "discard-title");
  elements.get("discard-confirm").listeners.click();
  assert.equal(dialog.open, false);
  assert.equal(reloads(), 1);
  assert.equal(pageExit(), false);
});
