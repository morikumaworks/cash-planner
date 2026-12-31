"use strict";

let planner = document.getElementById("planner");
let snapshotNotice = document.getElementById("snapshot-notice");
const swaps = new WeakMap();
const appliedEditorResponses = new WeakSet();
const requestGenerations = new WeakMap();
const editorInputs = new WeakMap();
const latestRegionRequests = new Map();
let generation = 0;
let requestNumber = 0;
let latestEditor = null;
let posting = null;
let saving = false;
let savedView = null;

const dialog = document.getElementById("planner-dialog");
const modalContent = document.getElementById("modal-content");
const modalError = document.getElementById("modal-error");
const discard = document.getElementById("modal-discard");
const back = document.getElementById("modal-back");
let opener = null;
let openerPath = null;
let modalSelection = null;
let baseline = "";
let carriedInput = false;
let discardAction = null;
let discardFocus = null;
let backdropDown = false;
let deferredHistory = false;
const modalHistory = [];

if (dialog?.showModal && typeof htmx !== "undefined") planner.classList.add("modal-ready");

function inputValues() {
  return JSON.stringify(Array.from(modalContent.querySelectorAll(
    "input:not([type=hidden]), select, textarea"
  ), field => [field.name, field.value, field.checked]));
}

function dirty() {
  return carriedInput || inputValues() !== baseline;
}

function focusModal() {
  dialog.scrollTop = 0;
  const title = modalContent.querySelector("#modal-title");
  dialog.setAttribute("aria-labelledby", title ? "modal-title" : "modal-close");
  (title || document.getElementById("modal-close")).focus({preventScroll: true});
}

function hideDiscard() {
  discard.hidden = true;
  modalContent.hidden = false;
  modalError.hidden = !modalError.textContent;
  back.hidden = modalHistory.length === 0;
  dialog.setAttribute("aria-labelledby", modalContent.querySelector("#modal-title") ? "modal-title" : "modal-close");
}

function confirmDiscard(action, changedSinceRequest = false) {
  if (!changedSinceRequest && !dirty()) {
    action();
    return;
  }
  if (discardAction) return;
  discardAction = action;
  discardFocus = document.activeElement;
  discard.hidden = false;
  modalContent.hidden = modalError.hidden = back.hidden = true;
  dialog.setAttribute("aria-labelledby", "discard-title");
  document.getElementById("discard-title").focus({preventScroll: true});
}

function closeModal() {
  latestEditor = null;
  modalHistory.length = 0;
  carriedInput = false;
  discardAction = discardFocus = null;
  const left = window.scrollX;
  const top = window.scrollY;
  dialog.close();
  window.removeEventListener("beforeunload", guardPageExit);
  modalContent.innerHTML = '<h2 id="modal-title" tabindex="-1">読み込み中</h2>';
  modalError.textContent = "";
  hideDiscard();
  const replacement = opener?.id ? document.getElementById(opener.id) :
    openerPath && Array.from(planner.querySelectorAll("a[data-edit]")).find(link => link.pathname === openerPath);
  const target = replacement || (opener?.isConnected && opener) ||
    document.getElementById("days-moving") || document.getElementById("tab-content");
  target?.focus({preventScroll: true});
  window.scrollTo(left, top);
  opener = openerPath = modalSelection = null;
  if (deferredHistory) location.reload();
}

function requestClose() {
  if (!posting) confirmDiscard(closeModal);
}

function guardPageExit(event) {
  if (saving || dirty()) {
    event.preventDefault();
    event.returnValue = true;
  }
}

function openModal() {
  if (!dialog.open) {
    const left = window.scrollX;
    const top = window.scrollY;
    dialog.showModal();
    window.addEventListener("beforeunload", guardPageExit);
    window.scrollTo(left, top);
  }
}

if (dialog) {
  document.getElementById("modal-close").addEventListener("click", requestClose);
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    requestClose();
  });
  dialog.addEventListener("pointerdown", event => { backdropDown = event.target === dialog; });
  dialog.addEventListener("click", event => {
    if (backdropDown && event.target === dialog) {
      const rect = dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX >= rect.right ||
          event.clientY < rect.top || event.clientY >= rect.bottom) requestClose();
    }
    backdropDown = false;
  });
  document.getElementById("discard-confirm").addEventListener("click", () => {
    const action = discardAction;
    discardAction = discardFocus = null;
    carriedInput = false;
    baseline = inputValues();
    hideDiscard();
    action?.();
  });
  document.getElementById("discard-cancel").addEventListener("click", () => {
    const focus = discardFocus;
    discardAction = discardFocus = null;
    hideDiscard();
    focus?.focus({preventScroll: true});
  });
  back.addEventListener("click", () => {
    if (posting) return;
    confirmDiscard(() => {
      latestEditor = null;
      modalContent.innerHTML = modalHistory.pop();
      htmx.process(modalContent);
      modalError.textContent = "";
      carriedInput = false;
      baseline = inputValues();
      hideDiscard();
      focusModal();
    });
  });
}

function isEditor(control) {
  return control.dataset.edit !== undefined;
}

function currentTab() {
  return new URL(planner.dataset.selection, location.origin).pathname;
}

function editSelection(selection) {
  const params = new URLSearchParams(selection);
  const tab = currentTab();
  if (tab !== "/daily") params.set("view", tab.slice(1) || "forecast");
  // The period of the outlook is not part of an edit.
  params.delete("from");
  params.delete("to");
  return params;
}

function regionFor(control) {
  return control.dataset.status === "chart" ? "chart" : "month";
}

function staleRegion(request) {
  return requestGenerations.has(request) &&
    (requestGenerations.get(request) !== generation ||
     latestRegionRequests.get(regionFor(request.elt)) !== request);
}

function currentSelection() {
  const selection = new URL(planner.dataset.selection, location.origin).searchParams;
  if (deferredHistory && modalSelection) return new URLSearchParams(modalSelection);
  for (const [key, value] of new URLSearchParams(location.search)) {
    selection.set(key, value);
  }
  return selection;
}

function scrollRegions() {
  return Array.from(planner.querySelectorAll(".table-scroll"));
}

function scrollKey(element) {
  return element.id || element.getAttribute("aria-labelledby") || element.getAttribute("aria-label");
}

function withChoice(selection, control) {
  const params = new URLSearchParams(selection);
  params.set(control.dataset.selectionKey, control.dataset.selectionValue);
  return params;
}

function errorFor(control) {
  return document.getElementById(control.dataset.status + "-error");
}

document.addEventListener("htmx:configRequest", event => {
  const {elt, parameters, headers} = event.detail;
  if (!elt.dataset.selectionKey && !isEditor(elt)) return;
  if (posting) {
    event.preventDefault();
    return;
  }
  headers["X-Planner-Request"] = String(++requestNumber);
  if (isEditor(elt)) {
    const selection = currentSelection();
    const params = editSelection(selection);
    const path = event.detail.path.split("?")[0];
    if (currentTab() === "/daily" && path.startsWith("/edit/recurrences/")) params.set("view", "month");
    event.detail.path = path + "?" + params;
    headers["X-Planner-Snapshot"] = planner.dataset.snapshot;
    if (dialog?.showModal) {
      const inside = dialog.contains(elt);
      if (inside && event.detail.verb === "get" && dirty()) {
        event.preventDefault();
        confirmDiscard(() => htmx.trigger(elt, "click"));
        return;
      }
      if (!inside && !dialog.open) {
        modalSelection = selection;
        if (event.detail.verb === "get") generation += 1;
        opener = event.detail.triggeringEvent?.submitter ||
          (elt.tagName === "FORM" ? document.activeElement : elt);
        openerPath = opener?.pathname;
      }
      if (inside) editorInputs.set(event.detail, inputValues());
      headers["X-Planner-Modal"] = "true";
      modalError.textContent = "";
      modalError.hidden = true;
    }
    requestGenerations.set(event.detail, generation);
    latestEditor = event.detail;
    document.getElementById("edit-error").hidden = true;
    if (event.detail.verb === "post") {
      // A save owns the displayed selection until its response is applied.
      generation += 1;
      posting = event.detail;
      saving = parameters?.step === "save" || parameters?.op === "save_plan" ||
        path.startsWith("/edit/undo/");
    }
    return;
  }
  if (dialog?.open || !snapshotNotice.hidden) {
    event.preventDefault();
    return;
  }
  if (dialog) latestEditor = null;
  requestGenerations.set(event.detail, generation);
  latestRegionRequests.set(regionFor(elt), event.detail);
  // A retained region can contain links rendered before another selection changed.
  event.detail.path = event.detail.path.split("?")[0];
  for (const [key, value] of withChoice(currentSelection(), elt)) parameters[key] = value;
  headers["X-Planner-Snapshot"] = planner.dataset.snapshot;
  errorFor(elt).hidden = true;
});

function showSnapshotNotice(selection = currentTab() + "?" + currentSelection()) {
  snapshotNotice.querySelector("a").href = selection;
  snapshotNotice.hidden = false;
  document.getElementById("last-edit")?.setAttribute("hidden", "");
}

function setModalBusy(busy) {
  if (!dialog) return;
  modalContent.inert = busy;
  back.disabled = busy;
  document.getElementById("modal-close").disabled = busy;
}

function finishPosting(request) {
  if (request !== posting) return;
  posting = null;
  saving = false;
  setModalBusy(false);
}

function prepareEditorSwap(request, xhr) {
  if (dialog?.open) {
    if (xhr.status === 409) {
      modalHistory.length = 0;
      carriedInput = false;
    } else if (request.verb === "get") {
      if (xhr.status === 200) modalHistory.push(modalContent.innerHTML);
      carriedInput = false;
    } else {
      carriedInput = dirty();
    }
  }
  if (xhr.status === 409) showSnapshotNotice(xhr.getResponseHeader("X-Planner-Selection") || undefined);
}

function finishModalSwap() {
  baseline = inputValues();
  hideDiscard();
  openModal();
  focusModal();
}

document.addEventListener("htmx:beforeSend", event => {
  if (event.detail.requestConfig === posting && saving) setModalBusy(true);
});

document.addEventListener("htmx:beforeSwap", event => {
  const {xhr, requestConfig, target, shouldSwap} = event.detail;
  const {elt} = requestConfig;
  if (isEditor(elt)) {
    if (requestConfig !== latestEditor ||
        (requestConfig !== posting && requestGenerations.get(requestConfig) !== generation)) {
      event.preventDefault();
      return;
    }
    if (xhr.getResponseHeader("X-Planner-Saved") === "true" && requestConfig === posting) {
      const [shownDay, shownRevision] = planner.dataset.snapshot.split(":");
      const [savedDay, savedRevision] = xhr.getResponseHeader("X-Planner-Snapshot").split(":");
      if (requestGenerations.get(requestConfig) + 1 !== generation ||
          savedDay < shownDay || (savedDay === shownDay && BigInt(savedRevision) < BigInt(shownRevision))) {
        event.preventDefault();
        window.removeEventListener("beforeunload", guardPageExit);
        location.reload();
        return;
      }
      savedView = {
        details: new Set(Array.from(planner.querySelectorAll("details[open][data-detail-key]"),
                                    detail => detail.dataset.detailKey)),
        scrolls: new Map(scrollRegions().map(element =>
          [scrollKey(element), [element.scrollLeft, element.scrollTop]])),
        left: window.scrollX,
        top: window.scrollY,
      };
      event.detail.target = dialog ? document.getElementById("tab-content") : planner;
      if (dialog) event.detail.swapOverride = "outerHTML show:none settle:0ms";
    } else if (xhr.getResponseHeader("X-Planner-Editor") === "true") {
      if (dialog?.open && discardAction) {
        event.preventDefault();
        return;
      }
      if (dialog?.open && editorInputs.has(requestConfig) &&
          editorInputs.get(requestConfig) !== inputValues()) {
        event.preventDefault();
        confirmDiscard(() => {
          if (latestEditor !== requestConfig) return;
          prepareEditorSwap(requestConfig, xhr);
          htmx.swap(modalContent, xhr.responseText, {swapStyle: "innerHTML", settleDelay: 0});
          finishModalSwap();
        }, true);
        return;
      }
      prepareEditorSwap(requestConfig, xhr);
      if (!shouldSwap) {
        event.detail.shouldSwap = true;
        event.detail.isError = false;
      }
    }
    return;
  }
  if (!elt.dataset.selectionKey) return;
  if (dialog?.open || posting || staleRegion(requestConfig)) {
    event.preventDefault();
    return;
  }
  const snapshot = xhr.getResponseHeader("X-Planner-Snapshot");
  if (snapshot && snapshot !== planner.dataset.snapshot) {
    event.preventDefault();
    showSnapshotNotice();
    return;
  }
  if (!snapshotNotice.hidden) {
    event.preventDefault();
    return;
  }
  if (!shouldSwap) return;
  const scroller = target.querySelector(".table-scroll");
  swaps.set(xhr, {
    focus: document.activeElement === elt ? elt.id : null,
    left: window.scrollX,
    top: window.scrollY,
    tableLeft: scroller?.scrollLeft,
    tableTop: scroller?.scrollTop,
    targetId: target.id,
  });
});

document.addEventListener("htmx:afterSwap", event => {
  const {xhr, requestConfig} = event.detail;
  if (!requestConfig || requestConfig !== latestEditor || appliedEditorResponses.has(xhr)) return;
  appliedEditorResponses.add(xhr);
  if (requestConfig === posting) setModalBusy(false);
  if (savedView && xhr.getResponseHeader("X-Planner-Saved") === "true") {
    if (dialog) {
      planner.dataset.snapshot = xhr.getResponseHeader("X-Planner-Snapshot");
      planner.dataset.selection = xhr.getResponseHeader("X-Planner-Selection");
      snapshotNotice.hidden = true;
      updateTabLinks(new URL(planner.dataset.selection, location.origin).searchParams);
      deferredHistory = false;
      closeModal();
    } else {
      planner = document.getElementById("planner");
      snapshotNotice = document.getElementById("snapshot-notice");
    }
    for (const detail of planner.querySelectorAll("details[data-detail-key]")) {
      detail.open = savedView.details.has(detail.dataset.detailKey);
    }
    for (const element of scrollRegions()) {
      const scroll = savedView.scrolls.get(scrollKey(element));
      if (scroll) element.scrollTo(...scroll);
    }
    window.scrollTo(savedView.left, savedView.top);
    savedView = null;
  } else if (dialog) {
    finishModalSwap();
  } else {
    document.getElementById("editor").scrollIntoView({block: "nearest"});
  }
});

document.addEventListener("htmx:afterRequest", event => {
  const {requestConfig, xhr} = event.detail;
  const {elt} = requestConfig;
  if (isEditor(elt)) {
    finishPosting(requestConfig);
    if (latestEditor === requestConfig && xhr.status !== 200 &&
        xhr.getResponseHeader("X-Planner-Editor") !== "true") {
      if (xhr.status === 409) showSnapshotNotice();
      const notice = dialog ? modalError : document.getElementById("edit-error");
      notice.textContent = xhr.status === 403 ? "更新元を確認できません。" :
        xhr.status === 409 ? "業務日またはデータが変わりました。画面を再読み込みしてください。" :
        xhr.status === 422 ? "入力内容を確認してください。" :
        "操作結果を確認できませんでした。同じ内容で再送するか、一覧を再表示してください。";
      if (dialog && xhr.getResponseHeader("X-Planner-Modal-Error") === "true" && xhr.responseText) {
        const errorPage = new DOMParser().parseFromString(xhr.responseText, "text/html");
        notice.textContent = errorPage.body.textContent.trim() || notice.textContent;
      }
      notice.hidden = false;
      if (dialog && !dialog.open) {
        modalContent.querySelector("#modal-title").textContent = "操作を確認できませんでした";
        baseline = inputValues();
        openModal();
        focusModal();
      }
    }
    return;
  }
  if (!elt.dataset.selectionKey) return;
  if (dialog?.open || posting || staleRegion(requestConfig)) return;
  const swap = swaps.get(xhr);
  if (!swap) {
    if (xhr.status >= 400 && snapshotNotice.hidden) showError(elt);
    return;
  }
  swaps.delete(xhr);
  const statuses = elt.dataset.status === "chart" ? ["chart"] : ["header", "daily"];
  for (const status of statuses) {
    const notice = document.getElementById(status + "-error");
    if (notice) notice.hidden = true;
  }
  const selection = currentSelection();
  for (const control of planner.querySelectorAll("a[data-selection-key]")) {
    const url = new URL(control.href);
    url.search = withChoice(selection, control);
    control.href = url.pathname + url.search + url.hash;
  }
  for (const control of planner.querySelectorAll("a[data-edit], a[data-undo], a[data-recurrence-edit]")) {
    const url = new URL(control.href);
    const params = editSelection(selection);
    if (control.hasAttribute?.("data-recurrence-edit") && currentTab() === "/daily") params.set("view", "month");
    url.search = params;
    control.href = url.pathname + url.search + url.hash;
  }
  updateTabLinks(selection);
  const scroller = document.getElementById(swap.targetId).querySelector(".table-scroll");
  if (scroller && swap.tableLeft !== undefined) {
    scroller.scrollTo(swap.tableLeft, swap.tableTop);
  }
  if (swap.focus) document.getElementById(swap.focus)?.focus({preventScroll: true});
  window.scrollTo(swap.left, swap.top);
});

// A save from the menu replaces what the menu holds. The result is told on the page itself.
document.addEventListener("htmx:oobAfterSwap", event => {
  if (event.detail.target?.id === "undo-menu") document.getElementById("more-menu").parentNode.open = false;
});

function updateTabLinks(selection) {
  for (const link of planner.querySelectorAll("a[data-tab], a[data-month-link]")) {
    const url = new URL(link.href);
    const params = new URLSearchParams(selection);
    const span = params.get("span");
    if (url.pathname === "/") {
      for (const key of ["month", "days", "view"]) params.delete(key);
    } else if (url.pathname === "/daily" && (params.has("account") || (span && span !== "3"))) {
      params.set("view", "month");
    } else {
      params.delete("view");
      if (url.pathname === "/daily") params.delete("span");
    }
    if (link.dataset.monthLink !== undefined) params.set("month", url.searchParams.get("month"));
    url.search = params;
    link.href = url.pathname + url.search;
  }
}

function showError(control) {
  const error = errorFor(control);
  error.querySelector("button").dataset.retry = control.id;
  error.hidden = false;
}

document.addEventListener("htmx:onLoadError", event => {
  finishPosting(event.detail.requestConfig);
});

for (const type of ["htmx:sendError", "htmx:timeout"]) {
  document.addEventListener(type, event => {
    const control = event.detail.requestConfig.elt;
    if (control.dataset.selectionKey && snapshotNotice.hidden) showError(control);
  });
}

document.addEventListener("click", event => {
  const button = event.target.closest("button[data-retry]");
  if (!button) return;
  const control = document.getElementById(button.dataset.retry);
  if (control?.dataset.selectionKey) {
    control.focus({preventScroll: true});
    htmx.trigger(control, "click");
  }
});

window.addEventListener("popstate", event => {
  if (dialog?.open && (posting || dirty() || discardAction)) {
    // HTMX may reload on a history miss, so hold the page before its history handler runs.
    event.stopImmediatePropagation();
    deferredHistory = true;
    if (discardAction) {
      discardAction = closeModal;
    } else if (!saving && dirty()) {
      latestEditor = null;
      confirmDiscard(closeModal);
    }
    return;
  }
  const heldHistory = deferredHistory;
  deferredHistory = false;
  generation += 1;
  if (dialog?.open) closeModal();
  if (heldHistory) {
    event.stopImmediatePropagation();
    location.reload();
    return;
  }
  htmx.trigger(planner, "htmx:abort");
  const chart = document.getElementById("chart");
  if (chart) htmx.trigger(chart, "htmx:abort");
}, {capture: true});

document.addEventListener("htmx:historyCacheHit", event => {
  // An older HTMX version on the same origin may have left cached markup.
  event.preventDefault();
  location.reload();
});

document.addEventListener("change", event => {
  const fields = event.target.closest("[data-plan-fields]");
  if (!fields || !["forecast_on", "kind"].includes(event.target.name)) return;
  const day = fields.querySelector("[name=forecast_on]").value;
  const kind = fields.querySelector("[name=kind]").value;
  for (const label of fields.querySelectorAll("[data-flow-field]")) {
    const field = label.dataset.flowField;
    label.hidden = (field === "destination" && kind !== "transfer") ||
                   (field === "item" && kind === "transfer");
    label.querySelector("select").disabled = label.hidden;
  }
  fields.querySelector("[data-source-prefix]").hidden = kind !== "transfer";
  for (const option of fields.querySelectorAll("option[data-start]")) {
    const {start, end, kind: itemKind} = option.dataset;
    const available = day && day >= start && (!end || day <= end) &&
                      (!itemKind || itemKind === kind);
    option.disabled = option.hidden = !available;
  }
  for (const select of fields.querySelectorAll("select")) {
    if (select.selectedOptions[0]?.disabled) select.value = "";
  }
});
