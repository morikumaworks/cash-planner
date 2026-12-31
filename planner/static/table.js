"use strict";

function guard(event, moves) {
  if (!moves.length) return;
  event.preventDefault();
  event.returnValue = true;
}

function short(day) {
  const d = new Date(day);
  return (d.getUTCMonth() + 1) + "/" + d.getUTCDate() + "（" + "日月火水木金土"[d.getUTCDay()] + "）";
}

function range(period, today) {
  const year = day => day.slice(0, 4) === today.slice(0, 4) ? "" : day.slice(0, 4) + "年";
  const start = year(period.start) + short(period.start);
  if (period.start === period.end) return start;
  return start + "〜" + (period.start.slice(0, 4) === period.end.slice(0, 4) ? "" : period.end.slice(0, 4) + "年") +
    short(period.end);
}

function single(fn) {
  let busy = false;
  return async (...args) => {
    if (busy) return;
    busy = true;
    try { await fn(...args); } finally { busy = false; }
  };
}

function inUse(accounts, balances, days) {
  return accounts.filter(([id]) => days.some(day => balances[day]?.[id]));
}

if (typeof module !== "undefined") module.exports = {guard, inUse, range, short, single};
else {
  let active;
  function mount() {
    const root = document.querySelector("#sheet");
    if (!root || active === root) return;
    active = root;
    startSheet(root);
  }
  mount();
  document.addEventListener("htmx:afterSwap", mount);
}

function startSheet(root) {
  let saved = JSON.parse(root.dataset.sheet);
  let view = saved;
  let moves = [];
  let past = false;
  let mounted = false;
  let proposing = false;
  const extra = new Set();
  let names;
  let items;
  const money = s => /^-?\d+$/.test(s) ? BigInt(s).toLocaleString("ja-JP") : s;
  const kinds = {transfer: "移動", income: "収入", expense: "支出"};
  const today = saved.today;
  const key = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  const el = (tag, text = "", cls = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = cls;
    return node;
  };
  const button = (label, click, cls) => {
    const b = el("button", label, cls);
    b.type = "button";
    b.onclick = () => click(b);
    return b;
  };
  const status = el("div");
  status.setAttribute("role", "status");
  const top = el("div");
  const scroll = el("div", "", "table-scroll");
  const bottom = el("div");
  root.replaceChildren(top, scroll, status, bottom);
  const fit = () => {
    const above = scroll.getBoundingClientRect().top + window.scrollY;
    scroll.style.height = Math.max(240, window.innerHeight - above - status.offsetHeight - bottom.offsetHeight - 14) + "px";
    const head = scroll.querySelector("thead");
    if (head) scroll.style.setProperty("--head", head.offsetHeight + "px");
  };
  const sizes = new ResizeObserver(fit);
  sizes.observe(top);
  sizes.observe(status);
  window.addEventListener("resize", () => { if (root.isConnected) fit(); });
  window.addEventListener("beforeunload", event => {
    if (root.isConnected) guard(event, proposing ? [true] : moves);
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted && root.isConnected) {
      moves = [];
      location.reload();
    }
  });

  let fading;
  function say(text) {
    clearTimeout(fading);
    status.textContent = text;
    if (text === "保存しました。") fading = setTimeout(() => { status.textContent = ""; }, 3000);
  }

  function error(node, message) {
    root.querySelector(".sheet-error")?.remove();
    const note = el("div", message, "sheet-error");
    note.setAttribute("role", "alert");
    node.after(note);
  }

  async function post(action, fields) {
    const response = await fetch("/edit/table", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...fields, action, snapshot: saved.snapshot, key: key()})
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result === "string" ? result : "入力を確認してください。");
    return result;
  }

  const send = single(async (node, action, fields = {}, focusId) => {
    const day = node.closest("tr")?.id;
    const target = focusId || node.closest("[data-row]")?.dataset.row;
    proposing = action === "preview";
    root.setAttribute("aria-busy", "true");
    try {
      if (action === "cancel") {
        moves = [];
        view = saved;
      } else if (action === "preview") {
        say("");
        view = await post(action, fields);
        moves = view.moves;
      } else {
        const result = await post(action, fields);
        saved = view = result;
        say(result.notice);
        root.closest("#planner").dataset.snapshot = saved.snapshot;
        if (action === "save") moves = [];
        if (action === "exclude") moves = moves.filter(m => m.id !== fields.id);
        if (moves.length) {
          try { view = await post("preview", {moves}); }
          catch {
            say(status.textContent + " 移動を再計算できません。保存済みの残高です。画面を読み直してください。");
          }
        }
      }
      render(target, day);
    } catch (ex) {
      error(node, ex instanceof TypeError || ex instanceof SyntaxError ?
        "結果を確認できません。画面を読み直してください。" : ex.message);
    } finally {
      proposing = false;
      root.removeAttribute("aria-busy");
    }
  });

  function preview(node, move, remove = false) {
    const next = moves.filter(m => m.id !== move.id);
    if (!remove) next.push(move);
    send(node, "preview", {moves: next}, move.id);
  }

  function shift(node, f, step) {
    const d = new Date(f.day);
    d.setUTCDate(d.getUTCDate() + step);
    const {id, account_id, to_account_id, yen} = f;
    preview(node, {id, account_id, to_account_id, yen, day: d.toISOString().slice(0, 10)});
  }

  function edit(box, f, fresh = false) {
    const original = saved.flows.find(row => row.id === f.id);
    const transfer = f.kind === "transfer";
    const adjust = f.kind === "adjust";
    const trial = transfer && (original ? original.day > today : fresh ? f.day > today : true);
    root.querySelector("form")?.dispatchEvent(new Event("cancel-edit"));
    const form = el("form");
    form.autocomplete = "off";
    if (!fresh && !trial && !adjust) form.append(el("b", items.get(f.item_id) || route(f)), el("small", "この1回だけ変更します"));
    const prior = [...box.childNodes];
    form.addEventListener("cancel-edit", () => box.replaceChildren(...prior));
    function select(name, label, choices) {
      const input = el("select");
      input.name = name;
      input.setAttribute("aria-label", label);
      input.add(new Option(label, ""));
      for (const [id, text] of choices) input.add(new Option(text, id, false, id === f[name]));
      form.append(input);
    }
    if (fresh || trial) {
      if (!transfer) select("item_id", "項目", saved.items.filter(row => row[2] === f.kind));
      const accounts = inUse(saved.accounts, saved.balances, [f.day]);
      select("account_id", transfer ? "出す口座" : "口座", accounts);
      if (transfer) select("to_account_id", "入れる口座", accounts);
    }
    const amount = el("input");
    amount.name = "yen";
    if (adjust) form.append("銀行の額");
    amount.value = f.yen || "";
    amount.inputMode = adjust ? "text" : "numeric";
    amount.setAttribute("aria-label", adjust ? "銀行の額" : "金額");
    form.append(amount);
    if (!adjust && !fresh) {
      const date = el("input");
      date.type = "date";
      date.name = "day";
      date.value = f.day;
      date.setAttribute("aria-label", "日付");
      form.append(date);
    }
    if (adjust) {
      const due = saved.flows.filter(row => !row.done && row.day <= today && row.yen !== "0" &&
        [row.account_id, row.to_account_id].includes(f.account_id));
      if (due.length) form.append(el("small", "この額に、もう入っていますか？"));
      for (const row of due) {
        const label = el("label", (items.get(row.item_id) || route(row)) + " " + money(row.yen) + " ");
        const input = el("select");
        input.name = "paid-" + row.id;
        input.required = true;
        for (const [text, value] of [["選んでください", ""], ["もう入っている", "yes"], ["まだ", "no"]]) {
          input.add(new Option(text, value));
        }
        label.append(input);
        form.append(label);
      }
    }
    const submit = el("button", trial ? "試す" : "保存", "primary");
    submit.type = "submit";
    form.append(submit, button("やめる", () => render(f.id, box.closest("tr").id)));
    if (original) {
      if (!f.done) form.append(button("この予定を削除", b => send(b, "exclude", {id: f.id}), "remove"));
      if (moves.length) {
        const details = button("くわしく");
        details.disabled = true;
        details.title = "試しを保存するか、やめると使えます";
        form.append(details);
      } else {
        const link = el("a", "くわしく");
        link.href = "/edit/" + f.id + root.dataset.suffix;
        link.id = "sheet-flow-" + f.id;
        link.dataset.edit = "";
        link.setAttribute("hx-get", link.getAttribute("href"));
        link.setAttribute("hx-target", "#modal-content");
        link.setAttribute("hx-swap", "innerHTML show:none settle:0ms");
        link.setAttribute("hx-push-url", "false");
        form.append(link);
      }
    }
    if (trial) {
      form.onchange = () => {
        setTimeout(() => {
          if (!form.isConnected || !amount.value || root.hasAttribute("aria-busy")) return;
          if ([...form.querySelectorAll("select")].every(field => field.value)) form.requestSubmit();
        }, 150);
      };
    }
    form.onsubmit = event => {
      event.preventDefault();
      const fields = {day: f.day, kind: f.kind, ...Object.fromEntries(new FormData(form))};
      if (trial) return preview(form, {...fields, id: f.id || "new-" + key()});
      const actual = f.done || (fresh ? f.day < today : f.day <= today);
      if (adjust) fields.account_id = f.account_id;
      else if (!fresh) fields.id = f.id;
      send(form, adjust ? "adjust" : actual ? "actual" : "plan", fields);
    };
    form.onkeydown = event => {
      if (event.key === "Escape") render(f.id, box.closest("tr").id);
    };
    box.replaceChildren(form);
    htmx.process(form);
    (form.querySelector("select") || amount).focus();
    if (!fresh) { amount.focus(); amount.select(); }
  }

  const route = f => names.get(f.account_id) + "→" + names.get(f.to_account_id);

  function entry(f) {
    const box = el("div");
    box.dataset.row = f.id;
    const transfer = f.kind === "transfer";
    const main = button("", () => edit(box, f), transfer ? "move" : "entry");
    const label = el("span", (f.done ? "✓ " : "") + (transfer ? route(f) : items.get(f.item_id)));
    if (!transfer) label.append(el("small", "（" + names.get(f.account_id) + "）"));
    if (f.month) label.append(el("small", " " + Number(f.month.slice(5)) + "月分"));
    main.append(label, " ", el("span", money(f.yen), "yen"));
    main.id = "sheet-flow-" + f.id;
    box.append(main);
    const trial = moves.some(m => m.id === f.id);
    if (transfer && (trial || f.day > today)) {
      const step = el("span", "", "step");
      const earlier = button("◀", b => shift(b, f, -1));
      const later = button("▶", b => shift(b, f, 1));
      earlier.setAttribute("aria-label", "1日前へ");
      later.setAttribute("aria-label", "1日後へ");
      step.append(earlier, "1日", later);
      box.append(step);
    } else if (!f.done && f.day <= today && f.yen !== "0") {
      const same = button("同じ", b => send(b, "as_planned", {id: f.id}));
      same.title = "予定と同じ額で済んだことにします";
      box.append(same);
    }
    if (trial) {
      const from = saved.flows.find(old => old.id === f.id);
      const note = el("div", "", "note");
      if (from && from.day !== f.day) note.append(el("small", short(from.day) + "から動かした "));
      note.append(button("この試しを外す", b => preview(b, f, true)));
      box.className = "changed";
      box.append(note);
    }
    return box;
  }

  function jump(day) {
    extra.add(day);
    render(null, day);
    document.getElementById(day)?.scrollIntoView({block: "center"});
  }

  // What explains the page is there when it is asked for, and stays as it was over a save.
  let asked = false;
  document.addEventListener("click", function away(event) {
    if (!root.isConnected) return document.removeEventListener("click", away);  // Another table took its place.
    const box = root.querySelector(".help");
    if (box?.open && !box.contains(event.target)) box.open = false;
  });
  function help(lines) {
    const box = el("details", "", "help");
    box.open = asked;
    box.ontoggle = () => { if (box.isConnected) asked = box.open; };
    const mark = el("summary", "？");
    mark.setAttribute("aria-label", "使い方");
    mark.title = "使い方";
    const list = el("ul");
    for (const line of lines) list.append(el("li", line));
    box.append(mark, list);
    box.onkeydown = event => {
      if (event.key !== "Escape" || !box.open) return;
      box.open = false;
      mark.focus();
    };
    return box;
  }

  function summary() {
    const undo = button("↶ 元に戻す", () => send(top, "undo", {}, "undo"), "undo");
    undo.id = "undo";
    undo.title = moves.length ? "試しを保存するか、やめると使えます" : saved.undo ? "戻す操作：" + saved.undo : "戻せる操作はありません";
    undo.disabled = !!moves.length || !saved.undo;
    top.replaceChildren();
    const until = saved.last.slice(0, 4) + "年" + Number(saved.last.slice(5, 7)) + "月まで";
    const said = p => names.get(p.account) + "が " + range(p, today) + " に" +
      (p.start === p.end ? " " : "最大 ") + money(p.short) + "円足りない ";
    const none = !view.periods.length;
    const safe = (view.unknown ? "分かる範囲では、" : "") + "0円を下回る日はありません（" + until + "）";
    const block = el(none ? "span" : "div", (moves.length ? "試しの結果　" : "") + (none ? safe :
      "0円を下回る所：" + view.periods.length + "か所"), none ? "safe" : "bad");
    for (const p of view.periods.slice(0, 3)) {
      const line = el("span", said(p), "short");
      line.append(button("その日へ", () => jump(p.start)));
      block.append(line);
    }
    if (view.periods.length > 3) block.append("ほか " + (view.periods.length - 3) + "か所");
    if (moves.length) block.append(el("small", "（変える前は " + saved.periods.length + "か所）"));
    if (saved.unset) {
      const line = none ? block : el("div", saved.unset + " ");
      const link = el("a", none ? "未定" + saved.unset_count + "項目" : "収入・支出で入れる");
      link.href = "/items";
      if (none) {
        link.title = saved.unset + "押すと「収入・支出」で入れられます。";
        line.append("・", link);
      } else {
        line.append(link);
        block.append(line);
      }
    }
    if (!none) top.append(block);
    if (view.unknown) top.append("残高が不明の口座があり、すべては調べられません。");
    if (moves.length) {
      const banner = el("div", "", "changed trying");
      const choice = el("span", "", "choice");
      choice.append(button("やめる", b => send(b, "cancel")), button("保存", b => {
        const open = root.querySelector("form");  // An amount typed but not tried yet must not be dropped.
        if (!open) return send(b, "save", {moves});
        open.requestSubmit();
        say("入力中の額を試しに入れました。よければ、もう一度「保存」を押してください。");
      }, "primary"));
      banner.append(choice, el("b", "試しています（まだ保存していません）"));
      for (const m of moves) {
        const from = saved.flows.find(f => f.id === m.id);
        const now = view.flows.find(f => f.id === m.id) || m;
        banner.append(el("span", "移動 " + route(now) + " " +
          (from && from.yen !== now.yen ? money(from.yen) + "円→" : "") + money(now.yen) + "円：" +
          (from ? from.day === now.day ? short(now.day) : short(from.day) + " → " + short(now.day) :
            short(now.day) + "（新しい移動）")));
      }
      if (view.gone) {
        const line = el("div", "0円を下回る所　");
        const gone = view.gone.map(p => names.get(p.account) + " " + range(p, today)).join("、") || "なし";
        const added = view.added.map(p => said(p).trim()).join("、") || "なし";
        line.append(el("span", "なくなった：" + gone, view.gone.length ? "fixed" : ""), "　｜　",
          el("span", "増えた：" + added, view.added.length ? "worse" : ""));
        banner.append(line);
      }
      top.append(banner);
    }
    const hint = el("div", "", "hint");
    hint.append(undo, button(past ? "過ぎた日を閉じる" : "過ぎた日を見る", () => { past = !past; render(); }), help([
      "予定は、押すと変更できます。「＋」で追加できます。",
      "今日の残高が銀行と違うときは、その数字を押して銀行の額を入力します。",
      "今日の残高は、今日の予定も動いた後の額です。予定と同じ額で済んだら「同じ」を押します。",
      "予定のない日は、表の下で日付を選んで「日を追加」を押すと、その日の行が増えます。",
      "「未定」は、金額が決まっていない項目です。0円として計算しています。"
    ]));
    const due = saved.flows.some(f => !f.done && f.day === today && f.yen !== "0");
    if (none) hint.append(block);
    if (saved.past.length) hint.append((none ? "　／　" : " ") + "過ぎた日（" + saved.past.length + "件）　額が違うものを修正してから ",
      button("残りは予定どおり", b => send(b, "bulk", {ids: saved.past}), "primary"));
    else if (due) hint.append((none ? "　／　" : " ") + "今日の予定は、済んだら「同じ」を押します");
    top.append(hint);
  }

  function render(target, day) {
    root.querySelector(".sheet-error")?.remove();
    const {scrollLeft, scrollTop} = scroll;
    const oldTop = day && document.getElementById(day)?.getBoundingClientRect().top;
    names = new Map(saved.accounts);
    items = new Map(saved.items.map(([id, name]) => [id, name]));
    summary();
    const groups = new Map();
    for (const f of view.flows) {
      if (!groups.has(f.day)) groups.set(f.day, []);
      groups.get(f.day).push(f);
    }
    const days = [...new Set([today, ...groups.keys(), ...view.adjustments, ...extra])].sort().filter(d =>
      view.balances[d] && (d >= today || past || extra.has(d) || groups.get(d)?.some(f => !f.done)));
    const shown = inUse(saved.accounts, view.balances, days);
    const table = el("table");
    table.style.setProperty("--count", shown.length);
    const head = table.createTHead().insertRow();
    head.append(el("th", "日付"));
    const balances = el("th", "", "balances");
    const heads = el("div", "", "funds");
    for (const [, name] of shown) heads.append(el("span", name));
    balances.append(heads);
    head.append(balances);
    for (const label of Object.values(kinds)) head.append(el("th", label));
    const body = table.createTBody();
    let before = "";
    for (const d of days) {
      const rows = groups.get(d) || [];
      if (d.slice(0, 7) !== before.slice(0, 7)) {
        const line = body.insertRow();
        line.className = before && d.slice(0, 4) !== before.slice(0, 4) ? "month-line year" : "month-line";
        const name = el("th");
        name.colSpan = 2 + Object.keys(kinds).length;
        name.scope = "colgroup";
        name.append(el("span", d.slice(0, 4) + "年" + Number(d.slice(5, 7)) + "月"));
        line.append(name);
      }
      before = d;
      const tr = body.insertRow();
      tr.id = d;
      tr.tabIndex = -1;
      if (d === today) tr.className = "today";
      const date = el("th");
      date.append(short(d) + (d === today ? " 今日" : ""));
      tr.append(date);
      const cell = tr.insertCell();
      cell.className = "balances";
      const funds = el("div", "", "funds");
      cell.append(funds);
      for (const [id] of shown) {
        const yen = view.balances[d][id];
        const before = view.before?.[d][id];
        const box = el("span");
        box.dataset.name = names.get(id);
        if (before !== undefined && before !== yen) {
          box.className = "changed";
          box.append(el("del", money(before)));
        }
        if (d === today && /^-?\d+$/.test(yen)) {
          box.append(button(money(yen), () => edit(box, {day: d, kind: "adjust", account_id: id, yen})));
        } else box.append(money(yen));
        if (yen.startsWith("-")) {
          box.classList.add("negative");
          box.append(el("span", "0円を下回る", "sr-only"));
        }
        funds.append(box);
      }
      for (const kind of Object.keys(kinds)) {
        const td = el("div", "", "cell");
        const list = el("div", "", "list");
        td.append(list);
        tr.insertCell().append(td);
        for (const f of rows) {
          if (f.kind === kind && (!f.done || d >= today || past || extra.has(d))) list.append(entry(f));
        }
        const box = el("div");
        const add = button("＋", () => edit(box, {day: d, kind}, true), "add");
        box.className = "adding";
        add.setAttribute("aria-label", short(d) + " " + kinds[kind] + "を追加");
        box.append(add);
        td.append(box);
      }
    }
    scroll.replaceChildren(table);
    fit();
    scroll.scrollTo(scrollLeft, scrollTop);
    const row = target && [...body.querySelectorAll("[data-row]")].find(n => n.dataset.row === target);
    const near = day && ([...body.rows].find(r => r.id >= day) || body.lastElementChild);
    const next = row?.querySelector("button") || near?.querySelector("button") || body.querySelector("tr[id]");
    if (target === "undo") return top.querySelector("#undo:not(:disabled), #undo + button")?.focus({preventScroll: true});
    if (!target && !day && mounted) {
      top.querySelector("button:not(:disabled)")?.focus({preventScroll: true});
    }
    if (target || day) {
      if (oldTop && next) scroll.scrollTop += next.getBoundingClientRect().top - oldTop;
      next?.focus({preventScroll: true});
      next?.scrollIntoView({block: "nearest", inline: "nearest"});
    }
  }

  const date = el("input");
  date.autocomplete = "off";
  date.type = "date";
  date.setAttribute("aria-label", "追加する日");
  bottom.append(date, button("＋ 日を追加", b => {
    if (!saved.balances[date.value]) return error(b, "計画内の日付を入力してください。");
    jump(date.value);
  }));
  root.onkeydown = event => {
    if (event.repeat && event.key === "Enter") event.preventDefault();
    if (event.target.closest("form") || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    const row = event.target.closest("tr");
    if (!row) return;
    event.preventDefault();
    let next = row;
    do next = event.key === "ArrowUp" ? next.previousElementSibling : next.nextElementSibling;
    while (next && !next.id);  // Over the line of a month.
    next?.focus();
  };
  render();
  mounted = true;
}
