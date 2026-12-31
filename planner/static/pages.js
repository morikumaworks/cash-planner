"use strict";
// Every move replaces the page instead of adding one to the history of the window. Chrome lets a page close its
// window only while that history holds a single page, so "アプリを終了" depends on this. There is no way back.
(() => {
  history.pushState = history.replaceState;  // For htmx.
  // Once the user has answered, the browser is not to ask again. Chrome calls these handlers in the order they were
  // added, so this file comes before the others.
  let answered = false;
  window.addEventListener("beforeunload", event => { if (answered) event.stopImmediatePropagation(); });
  // Whoever goes on here after all, because the move was broken off, is asked again the next time.
  for (const type of ["keydown", "pointerdown", "input"]) document.addEventListener(type, () => { answered = false; });
  const named = () => document.getElementById(decodeURIComponent(location.hash.slice(1)));
  window.addEventListener("load", () => {
    if (history.scrollRestoration === "manual") named()?.scrollIntoView();  // See go().
    history.scrollRestoration = "auto";
  });

  const here = () => location.href.split("#")[0];
  function go(url) {
    url = new URL(url, location.href);
    if (!url.hash || url.href.split("#")[0] !== here()) return location.replace(url);
    // The same page with a "#" would only scroll and go on showing the state from before the save.
    history.replaceState(null, "", url);
    history.scrollRestoration = "manual";
    location.reload();
  }

  // An answer to a form is kept under /shown/. A page of the application itself goes by its own address, so that
  // loading it again shows what holds now. Any other answer, such as an error, stays there and is shown again.
  const home = document.querySelector("[data-home], #planner")?.dataset;
  if (location.pathname.startsWith("/shown/") && home) history.replaceState(null, "", home.home || home.selection);

  const value = field => field.type === "checkbox" || field.type === "radio" ? field.checked : field.value;
  const first = new Map();  // What a field held when the user came to it.
  document.addEventListener("focusin", ({target}) => {
    if (target.matches("input, select, textarea") && !first.has(target)) first.set(target, value(target));
  });
  function changed(field) {
    if (!field.matches("input, select, textarea") || field.type === "hidden" || field.disabled) return false;
    if (field.type === "checkbox" || field.type === "radio") return field.checked !== field.defaultChecked;
    if (field.tagName !== "SELECT") return field.value !== field.defaultValue;
    const own = [...field.options].findIndex(option => option.defaultSelected);
    return field.selectedIndex !== Math.max(own, 0);
  }
  // What was typed and would be lost. What is in the form that is being sent is not.
  function typed(sent) {
    for (const [field, before] of first) {
      // The forms of the server know their first values themselves.
      // A dialog that was closed keeps its fields, but the user has given them up.
      if (field.isConnected && field.form?.getAttribute("method") !== "post" && value(field) !== before &&
          field.checkVisibility()) return true;
    }
    return [...document.querySelectorAll('form[method="post"]')]
      .some(form => form !== sent && [...form.elements].some(changed));
  }
  // The pages themselves know what else is not saved.
  const held = () => !window.dispatchEvent(new Event("beforeunload", {cancelable: true}));

  function mayLeave(sent) {
    if (!typed(sent) && !held()) return true;
    answered = confirm("この画面に、保存していない入力がほかにあります。進むと、その入力は消えます。進みますか？");
    return answered;
  }

  function tell(form, text) {
    form.parentNode.querySelector(".send-failed")?.remove();
    const note = document.createElement("p");
    note.className = "send-failed";
    note.setAttribute("role", "alert");
    note.textContent = text;
    form.after(note);
  }

  let sending = false, next;  // The page that is on its way.
  let pressed = [], last = [];  // The form, its button, and what every field held: of this press, and as last sent.
  const fieldValues = () => JSON.stringify([...document.querySelectorAll("input, select, textarea")].map(value));
  async function post(form, submitter) {
    [last, next] = [pressed, null];  // Only what was sent counts, and only once its answer is here.
    const url = new URL(submitter?.hasAttribute("formaction") ? submitter.formAction : form.action, location.href);
    const fields = new URLSearchParams();
    for (const [name, field] of new FormData(form, submitter)) fields.append(name, field.name ?? field);
    return [url, await fetch(url, {method: "POST", body: fields, headers: {"X-Planner-Page": "true"}})];
  }

  async function send(form, submitter) {
    if (!new URL(form.action).pathname.startsWith("/edit/download/") && !mayLeave(form)) return;
    const [url, response] = await post(form, submitter);
    next = response.headers.get("X-Planner-Location");
    if (next) {
      if (next.startsWith("/shown/")) next += url.hash;
      return go(next);
    }
    const name = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition"))?.[1];
    if (!response.ok || !name) throw new Error();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  }

  let ended = false;
  async function end(form) {
    const lost = "保存していない入力があります。終了すると、その入力は消えます。終了しますか？";
    const asked = typed() || held();
    if (asked && !confirm(lost)) return;
    const [, response] = await post(form, null);
    next = response.headers.get("X-Planner-Location");
    if (next) return go(next);
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    ended = answered = true;
    window.plannerStopped = true;  // For alive.js.
    window.close();
    // Still here only if the window held other pages before the application, or in another browser than Chrome.
    document.title = page.title;
    document.body.replaceWith(page.body);
  }

  // On the window, after every handler of the page itself has had its turn.
  window.addEventListener("click", event => {
    const link = event.target.closest?.("a[href]");
    if (event.defaultPrevented || event.button || event.ctrlKey || event.shiftKey || event.altKey || event.metaKey ||
        !link || link.target || link.hasAttribute("download") || link.origin !== location.origin) return;
    event.preventDefault();
    if (mayLeave()) location.replace(link.href);
  });
  window.addEventListener("submit", async event => {
    const form = event.target;
    if (event.defaultPrevented) return;
    event.preventDefault();
    if (form.method !== "post") {
      const url = new URL(form.action);
      url.search = new URLSearchParams(new FormData(form, event.submitter));
      if (mayLeave(form)) location.replace(url);
      return;
    }
    if (sending) return;
    // The page can still be pressed until the next one is there. The very same is not sent again. Whatever else is
    // pressed, or was typed since, goes the usual way, which asks before anything typed is lost.
    pressed = [form, event.submitter, fieldValues()];
    if (next && pressed.every((part, number) => part === last[number])) {
      if (mayLeave(form)) go(next);
      return;
    }
    sending = true;
    form.setAttribute("aria-busy", "true");
    try {
      await (form.classList.contains("stop") ? end(form) : send(form, event.submitter));
    } catch {
      tell(form, "結果を確認できませんでした。画面を読み直して、内容を確認してください。");
    } finally {
      sending = false;
      form.removeAttribute("aria-busy");
      if (!next && !ended) answered = false;  // The page stays, so the next move is asked about again.
    }
  });
})();

document.addEventListener("change", event => {
  const item = event.target;
  if (item.name !== "item_id" || !item.selectedOptions?.[0]?.dataset.kind) return;
  const way = item.form?.elements.weekend;
  if (way) way.value = item.selectedOptions[0].dataset.kind === "income" ? "previous" : "next";
});
