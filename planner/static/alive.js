"use strict";
// Tell the application which windows are there, and the user when the application is not. See planner/closing.py.
(() => {
  if (!window.SharedWorker) return;  // Then nobody is counted and the application goes on, as it always did.
  const page = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  const run = document.currentScript.dataset.run;  // The start of the application that this page belongs to.
  let number = 0, leaving = false;
  const say = state => navigator.sendBeacon("/alive", JSON.stringify({page, number: ++number, state}));
  const now = () => say(document.visibilityState === "hidden" ? "hidden" : "shown");
  now();
  // A page that closes is hidden only after "pagehide". That must not count as a page asleep in the background.
  document.addEventListener("visibilitychange", () => { if (!leaving) now(); });
  window.addEventListener("pagehide", () => { leaving = true; say("closed"); });
  window.addEventListener("pageshow", event => { if (event.persisted) { leaving = false; now(); } });

  const texts = {
    gone: "アプリは終わっています。デスクトップの「資金計画（公開版）」から開き直してください。この画面で入力の途中だった内容は、保存されていません。",
    new: "アプリが開き直されました。この画面は古いので、読み直してください。"
  };
  const note = document.createElement("div");
  note.className = "app-gone";
  note.setAttribute("role", "alert");
  const worker = new SharedWorker("/static/alive_worker.js");
  // Held as long as this page exists.
  navigator.locks.request(page, () => { worker.port.postMessage(page); return new Promise(() => {}); });
  worker.port.onmessage = event => {
    note.remove();
    if (window.plannerStopped) return;
    if (event.data === run) return;
    note.textContent = texts[event.data === "gone" ? "gone" : "new"] + " ";
    if (event.data !== "gone") {
      const again = document.createElement("button");
      again.type = "button";
      again.textContent = "読み直す";
      again.onclick = () => location.reload();
      note.append(again);
    }
    document.body.prepend(note);
  };
})();
