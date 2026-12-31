"use strict";

function adjustment(kind, rule) {
  return rule?.weekend ?? (kind === "income" ? "previous" : "next");
}

function yearMonth(month) {
  return month.slice(0, 4) + "年" + Number(month.slice(5)) + "月";
}

function section(column, month) {
  return column.sections.find(r => r.start <= month && (!r.end || month <= r.end));
}

function futureFields(column, month, yen, day, weekend, align) {
  return {item: column.item, account: column.account, month, yen, day, weekend, ...(align ? {align: "1"} : {})};
}

function switchScope(all, one, many) {
  if (all) many.value = one.value;
  else one.value = many.value;
}

// The day alone would mislead where a holiday moved it into another month.
function dayOf(day, month) {
  return day.slice(0, 7) === month ? Number(day.slice(8)) + "日" : Number(day.slice(5, 7)) + "/" + Number(day.slice(8));
}

// What a rule pays in a month, and how it is told in one line.
function rate(rule, month) {
  const own = rule?.extra?.[Number(month.slice(5))];
  if (rule?.mode === "=") return own;
  return rule && own ? String(BigInt(rule.yen) + BigInt(own)) : rule?.yen;
}

function priceText(rule) {
  const money = yen => BigInt(yen).toLocaleString("ja-JP");
  const months = Object.keys(rule.extra || {}).map(Number).sort((a, b) => a - b);
  if (rule.mode === "+") return money(rule.yen) + " ＋" + months.join("・") + "月";
  if (rule.mode !== "=") return money(rule.yen);
  const yens = new Set(Object.values(rule.extra));
  return yens.size === 1 ? money([...yens][0]) : "月ごとの金額";
}

function total(base, extra) {
  const [a, b] = [base, extra].map(text => String(text).replaceAll(",", "").trim());
  return /^[0-9]+$/.test(a) && /^[0-9]*$/.test(b) ? (BigInt(a) + BigInt(b || 0)).toLocaleString("ja-JP") : "－";
}

if (typeof module !== "undefined") module.exports = {rate, priceText, total, adjustment, dayOf, yearMonth, section, futureFields, switchScope};
else {
  let active;
  const mount = () => {
    const root = document.querySelector("#items");
    if (!root || active === root) return;
    active = root;
    startItems(root);
  };
  mount();
  document.addEventListener("htmx:afterSwap", mount);
}

function startItems(root) {
  const days = [...Array.from({length: 31}, (_, i) => [String(i + 1), i + 1 + "日"]), ["end", "末日"]];
  const ways = [["none", "そのままの日"], ["previous", "前の営業日"], ["next", "後の営業日"]];
  let view = JSON.parse(root.dataset.items);
  let past = false;
  let busy = false;
  let idle = false;
  const money = text => BigInt(text).toLocaleString("ja-JP");
  const key = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  const el = (tag, text = "", cls = "") => {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = cls;
    return node;
  };
  const button = (text, click, cls = "") => {
    const node = el("button", text, cls);
    node.type = "button";
    node.onclick = () => click(node);
    return node;
  };
  const status = el("div");
  status.setAttribute("role", "status");
  const top = el("div");
  const scroll = el("div", "", "table-scroll");
  const panel = el("dialog", "", "panel");
  let dirty = false;
  panel.oninput = () => { dirty = true; };
  panel.onclose = () => { dirty = false; };
  window.addEventListener("beforeunload", event => {
    if (root.isConnected && panel.open && dirty) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  root.replaceChildren(top, scroll, status, panel);

  const fit = () => {
    const above = scroll.getBoundingClientRect().top + window.scrollY;
    const links = document.querySelector(".items-links")?.offsetHeight || 0;
    scroll.style.maxHeight = Math.max(240, window.innerHeight - above - status.offsetHeight - links - 20) + "px";
    const head = scroll.querySelector("thead");
    if (head) scroll.style.setProperty("--head", head.offsetHeight + "px");
  };
  const sizes = new ResizeObserver(fit);
  sizes.observe(top);
  sizes.observe(status);
  window.addEventListener("resize", () => { if (root.isConnected) fit(); });

  let fading;
  function say(text) {
    clearTimeout(fading);
    status.textContent = text;
    if (text === "保存しました。") fading = setTimeout(() => { status.textContent = ""; }, 3000);
  }

  function fail(node, message) {
    root.querySelector(".items-error")?.remove();
    const note = el("p", message, "items-error");
    note.setAttribute("role", "alert");
    node.append(note);
    note.scrollIntoView({block: "nearest"});
  }

  async function post(fields) {
    const response = await fetch("/edit/items", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({snapshot: view.snapshot, ...fields, key: key()})
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result === "string" ? result : "入力を確認してください。");
    return result;
  }

  // Answers the result, or null after showing why it failed.
  async function send(fields, node) {
    if (busy) return null;
    busy = true;
    root.setAttribute("aria-busy", "true");
    try {
      return await post(fields);
    } catch (ex) {
      fail(node, ex instanceof TypeError || ex instanceof SyntaxError
        ? "通信できませんでした。画面を読み直して、保存されたか確認してください。" : ex.message);
      return null;
    } finally {
      busy = false;
      root.removeAttribute("aria-busy");
    }
  }

  async function save(fields, node, focus) {
    const result = await send(fields, node);
    if (!result) return false;
    view = result;
    root.closest("#planner").dataset.snapshot = view.snapshot;
    panel.close();
    say(view.notice);
    render();
    (document.getElementById(focus) || top.querySelector("button:not(:disabled)"))?.focus({preventScroll: true});
    return true;
  }

  function field(label, node) {
    const wrap = el("label", label + " ");
    wrap.append(node);
    return wrap;
  }

  function input(name, value, type = "text") {
    const node = el("input");
    node.name = name;
    node.type = type;
    node.value = value;
    node.autocomplete = "off";
    node.required = true;
    if (name === "yen") node.inputMode = "numeric";
    return node;
  }

  function choose(name, options, value) {
    const node = el("select");
    node.name = name;
    for (const [id, text] of options) node.add(new Option(text, id, false, id === value));
    return node;
  }

  function ahead() {
    return view.months.filter(month => month >= view.this_month).map(month => [month, yearMonth(month)]);
  }

  function open(title, lead) {
    panel.replaceChildren();
    const head = el("div", "", "panel-head");
    head.append(el("h2", title), button("閉じる", () => panel.close()));
    panel.append(head);
    if (lead) panel.append(el("p", lead, "hint"));
    if (!panel.open) panel.showModal();
  }

  const id = (column, month) => "items-" + column.item + "-" + column.account + "-" + month;
  const title = column => column.name + (column.account_name ? "（" + column.account_name + "）" : "");

  // What is about to change, and every row that goes with its amount and reason.
  function tell(node, result) {
    for (const line of result.lines) node.append(el("p", line));
    if (!result.rows?.length) return;
    const list = el("ul", "", "gone");
    list.tabIndex = 0;
    list.setAttribute("aria-label", "なくなる行");
    for (const row of result.rows) list.append(el("li", row));
    node.append(list);
  }

  async function deleteItem(column) {
    open(title(column));
    const answer = el("div", "", "told");
    panel.append(answer);
    const fields = {item: column.item, account: column.account};
    const result = await send({...fields, action: "check", then: "delete"}, answer);
    if (!result) return;
    const again = () => {  // The amounts are gone: go on with the item that was to be deleted.
      const now = view.columns.find(other => other.item === column.item && other.account === column.account);
      if (now) return deleteItem(now);
    };
    // Take every amount to come out of the item at once.
    const empty = async () => {
      answer.replaceChildren();
      const told = await send({...fields, action: "check", then: "clear"}, answer);
      if (!told) return;
      tell(answer, told);
      const go = button("この内容で保存", async () => {
        if (await save({...fields, action: "clear"}, answer, id(column, "rule"))) await again();
      }, "remove");
      answer.append(go);
      go.focus();
    };
    if (result.blocked) {
      answer.append(el("p", "これからの月に金額が入っているので、削除できません（" + result.blocked + "）。"),
        el("p", "先に金額をなくすと、削除できます。"), button("これからの金額をまとめてなくす", empty));
      return;
    }
    tell(answer, result);
    if (result.shared) {
      if (result.cleanup) answer.append(button("これからの予定をまとめてなくす", empty));
      return;
    }
    const go = button("削除", () => save({...fields, action: "delete"}, answer, id(column, "rule")), "remove");
    answer.append(go);
    go.focus();
  }

  // Three ways to say the amount: every month, more in some months, only in some months.
  function pricing(rule, yen, changed, told) {
    const box = el("div", "", "pricing");
    const kinds = el("div", "", "kinds");
    const lead = el("p", "", "w");
    const grid = el("div", "", "months");
    const table = el("table", "", "sum");
    const own = {"+": new Map(), "=": new Map()};
    for (const [month, value] of Object.entries(rule?.extra || {})) own[rule.mode].set(Number(month), value);
    const last = {"+": "", "=": ""};
    for (const kind in own) last[kind] = [...own[kind].values()].at(-1) || "";
    let mode = rule?.mode || "";
    for (const [value, text] of [["", "毎月同じ"], ["+", "毎月同じ＋決めた月だけ加算"], ["=", "決めた月だけ"]]) {
      const node = input("mode", value, "radio");
      node.required = false;
      node.checked = value === mode;
      node.onchange = () => { mode = value; draw(); };
      kinds.append(before(node, text));
    }
    const buttons = Array.from({length: 12}, (_, i) => i + 1).map(month => button(month + "月", () => {
      if (!own[mode].delete(month)) own[mode].set(month, last[mode]);
      dirty = true;
      changed();
      draw();
    }, "m"));
    grid.append(...buttons);
    let sums = [];
    const refresh = () => { for (const sum of sums) sum(); };
    yen.oninput = refresh;
    function draw() {
      yen.disabled = mode === "=";
      told(mode);
      lead.hidden = grid.hidden = table.hidden = !mode;
      table.replaceChildren();
      sums = [];
      if (!mode) return;
      lead.textContent = mode === "+" ? "加算する月（いくつでも選べます）" : "入れる月（いくつでも選べます）";
      buttons.forEach((node, i) => {
        node.setAttribute("aria-pressed", String(own[mode].has(i + 1)));
      });
      if (!own[mode].size) return;
      const head = table.insertRow();
      for (const text of mode === "+" ? ["月", "毎月分", "加算", "合計"] : ["月", "金額"]) head.append(el("th", text));
      for (const month of [...own[mode].keys()].sort((a, b) => a - b)) {
        const row = table.insertRow();
        const amount = input("m" + month, own[mode].get(month));
        amount.inputMode = "numeric";
        amount.required = mode === "=";
        amount.setAttribute("aria-label", month + "月の" + (mode === "+" ? "加算" : "金額"));
        const base = el("td"), all = el("b"), cell = el("td"), sum = el("td");
        cell.append(amount);
        sum.append(all);
        const show = () => {
          base.textContent = total(yen.value, "");
          all.textContent = total(yen.value, amount.value);
        };
        amount.oninput = () => {
          own[mode].set(month, amount.value);
          last[mode] = amount.value;
          show();
        };
        row.append(el("td", month + "月"), ...(mode === "+" ? [base, cell, sum] : [cell]));
        if (mode === "+") { sums.push(show); show(); }
      }
    }
    box.append(lead, grid, table);
    return {kinds, box, draw};
  }

  // The amount and the day of every month.
  function editRule(column, rule = column.rule) {
    const usual = rule && rule.yearly ? "毎年の日と金額を決めます。違う年だけ、表で変更します。"
      : "毎月の日と金額を決めます。違う月だけ、表で変更します。";
    const lead = el("p", usual, "hint");
    open(title(column));
    panel.append(lead);
    const remove = button("この項目を削除", () => deleteItem(column), "remove");
    if (column.rules > 1 && !rule) {
      panel.append(el("p", "この項目には決まりが2つ以上あります。下の「決まりの一覧」で変更してください。"), remove);
      return;
    }
    const base = {item: column.item, account: column.account};
    const form = el("form");
    if (column.sections.length > 1) {
      const periods = choose("period", column.sections.map((r, i) =>
        [r.id, (i ? yearMonth(r.start) + "から" : yearMonth(r.end) + "まで") + "：" + r.text + " " + priceText(r)]), rule.id);
      periods.onchange = () => editRule(column, column.sections.find(r => r.id === periods.value));
      panel.append(field("期間", periods));
      base.id = rule.id;
    }
    const day = choose("day", [["", "選んでください"], ...days], rule ? rule.day : "");
    day.required = true;
    if (!column.account) {
      const account = choose("account", [["", "選んでください"], ...view.accounts], "");
      account.required = true;
      form.append(field("口座", account));
    }
    const yen = input("yen", rule && rule.mode !== "=" ? rule.yen : "");
    const when = el("label"), word = el("span", rule && rule.yearly ? "毎年 " + rule.month + "月の " : "毎月 ");
    when.append(word, day);
    const price = field("金額", yen);
    const prices = rule && rule.yearly ? null : pricing(rule, yen, () => form.oninput(), mode => {
      price.hidden = mode === "=";
      word.textContent = mode === "=" ? "日 " : "毎月 ";
      lead.textContent = mode === "=" ? "決めた月の日と金額を決めます。ほかの月は「－」（予定なし）になります。" : usual;
    });
    if (prices) form.append(prices.kinds);
    form.append(when, price, field("休みの日のとき", choose("weekend", ways, adjustment(column.kind, rule))));
    if (prices) {
      form.append(prices.box);
      prices.draw();
    }
    if (!rule) form.append(field("始める月", choose("since", ahead(), view.this_month)));
    else if (rule.end && rule.id === column.sections.at(-1).id) {
      form.append(field("終わり", choose("since", [["", yearMonth(rule.end) + "まで"], ["again", "決めない（続ける）"]], "")));
    }
    form.append(submit("確認"));
    const answer = el("div", "", "told");
    const align = input("align", "1", "checkbox");
    align.required = false;
    align.onchange = () => form.requestSubmit();
    let turn = 0;
    form.oninput = () => {
      turn++;
      answer.replaceChildren();
    };
    form.onsubmit = async event => {
      event.preventDefault();
      form.oninput();
      const mine = turn;
      const fields = {...base, ...Object.fromEntries(new FormData(form)), ...(align.checked ? {align: "1"} : {})};
      const result = await send({...fields, action: "check", then: "rule"}, answer);
      if (!result || mine !== turn) return;
      for (const line of result.lines) answer.append(el("p", line));
      if (result.kept || align.checked) {
        const option = el("p");
        option.append(before(align, "変えない月も、この設定にそろえる"));
        answer.append(option);
      }
      const go = button("この内容で保存", () => save({...fields, action: "rule"}, answer, id(column, "rule")), "primary");
      answer.append(go);
      go.focus();
    };
    if (column.bundle) {
      const told = el("div", "", "told");
      told.append(el("p", "今ある予定は、決めた月だけ金額が違う1つの設定にまとめられます。"),
        button("この設定にまとめ直す", async () => {
          told.replaceChildren();
          const result = await send({...base, action: "check", then: "bundle"}, told);
          if (!result) return;
          tell(told, result);
          const go = button("この内容で保存", () => save({...base, action: "bundle"}, told, id(column, "rule")), "primary");
          told.append(go);
          go.focus();
        }));
      panel.append(told);
    }
    if (!rule) {
      const each = el("form");
      const when = choose("day", [["", "基準日なし"], ...days], column.each?.day || "");
      const way = choose("weekend", ways, adjustment(column.kind, column.each));
      if (!column.account) each.append(field("口座", choose("account", [["", "選んでください"], ...view.accounts], "")));
      each.append(field("基準日", when), field("休みの日のとき", way), submit("基準日を保存"));
      each.onsubmit = event => {
        event.preventDefault();
        save({...base, ...Object.fromEntries(new FormData(each)), action: "each"}, each, id(column, "rule"));
      };
      panel.append(form, answer, el("p", "金額が毎回違うときは、日だけを決めておけます。月に金額を入れるとき、その日が初めから入ります。", "hint"), each, remove);
    } else panel.append(form, answer, remove);

    if (column.unset.length) {
      const waiting = el("div", "", "told");
      waiting.append(el("p", "金額が未定の月が " + column.unset.length + "か月あります（" + yearMonth(column.unset[0]) + "から）。"),
        button("未定の月を全部、使わない（－）にする", () => save({...base, action: "unused"}, waiting, id(column, "rule"))),
        el("small", " 金額のある月は変えません"));
      panel.append(waiting);
    }
    const more = el("details");
    more.append(el("summary", "この項目を停止・ほかの設定"));
    if (column.account && column.state === "open") {
      const stopping = el("form");
      stopping.append(field("この項目を", choose("since", ahead(), view.this_month)), " から停止 ", submit("確認"));
      const told = el("div", "", "told");
      stopping.oninput = () => told.replaceChildren();
      stopping.onsubmit = async event => {
        event.preventDefault();
        const fields = {...base, ...Object.fromEntries(new FormData(stopping))};
        told.replaceChildren();
        const result = await send({...fields, action: "check", then: "stop"}, told);
        if (!result || !same(stopping, fields)) return;
        for (const line of result.lines) told.append(el("p", line));
        told.append(button("停止", () => save({...fields, action: "stop"}, told, id(column, "rule")), "remove"));
      };
      more.append(stopping, told);
    }
    if (rule && !rule.yearly) {
      const loose = el("div", "", "told");
      loose.append(button("毎回違う項目にする", () => save({...base, action: "irregular"}, loose, id(column, "rule"))),
        el("small", " 今ある月の金額はそのまま残ります。"));
      more.append(loose);
    }
    const link = el("a", "名前・種類を変える");
    link.href = "/edit/master/item/" + column.item + root.dataset.suffix;
    more.append(link);
    panel.append(more);
    day.focus();
  }

  // What was asked for a moment ago is not offered any more once the form says something else.
  function same(form, fields) {
    return [...new FormData(form)].every(([name, value]) => fields[name] === value);
  }

  function submit(text) {
    const node = el("button", text, "primary");
    return node;
  }

  function editRow(column, month, entry, parent) {
    const form = el("form");
    const settled = entry ? entry.done || entry.due : month < view.this_month;
    const suggested = entry ? entry.day : column.rule ? date(month, column.rule.day)
      : column.suggestions?.[month] || date(month, lastDay(column));
    const day = input("day", suggested, "date");
    const yen = input("yen", entry ? entry.yen : "");
    form.append(field(settled ? "動いた日" : "日", day), field(settled ? "実際の金額" : "金額", yen),
      submit(entry && entry.off ? "この月に入れる" : "保存"));
    const focus = id(column, month);
    form.onsubmit = event => {
      event.preventDefault();
      const fields = Object.fromEntries(new FormData(form));
      if (entry && entry.off) return save({...fields, id: entry.id, action: "again"}, form, focus);
      if (!entry) fields.month = month;
      const actual = entry ? settled : fields.day <= view.today;
      return save({...fields, ...(entry ? {id: entry.id} : {item_id: column.item, account_id: column.account, kind: column.kind}),
        action: actual ? "actual" : "plan"}, form, focus);
    };
    if (!entry && column.unset.includes(month)) {
      form.append(button("この月は使わない（－）",
        () => save({item: column.item, account: column.account, month, action: "unused"}, form, focus)));
    }
    if (entry && !entry.done && !entry.off) {
      if (entry.due) form.append(button("予定と同じ", () => save({id: entry.id, action: "as_planned"}, form, focus)));
      form.append(button(entry.linked ? "この月はなし" : "この予定を削除",
        () => save({id: entry.id, action: "exclude"}, form, focus), "remove"));
    }
    if (entry && !entry.done && !entry.due && (entry.edited || entry.off) && column.rule) {
      form.append(button(column.rule.yearly ? "毎年の金額に戻す" : "毎月の金額に戻す",
        () => save({id: entry.id, action: "again"}, form, focus)));
    }
    parent.append(form);
    if (entry && entry.free) parent.append(monthOf(column, month, entry));
    return yen;
  }

  function monthChoice(entry, value) {
    // The months around the day it is paid. The month it counts for now is always there.
    const at = Number(entry.day.slice(0, 4)) * 12 + Number(entry.day.slice(5, 7)) - 1;
    const near = [-2, -1, 0, 1, 2].map(n => Math.floor((at + n) / 12) + "-" + String((at + n) % 12 + 1).padStart(2, "0"));
    return choose("month", [...new Set([...near, value, entry.month || value])].sort().map(m => [m, yearMonth(m) + "の分"]), value);
  }

  // A payment without a rule says itself for which month it is. Changing that moves no day and no balance.
  function monthOf(column, month, entry) {
    const box = el("details");
    box.open = entry.day.slice(0, 7) !== month;
    box.append(el("summary", "何月の分：" + Number(month.slice(5)) + "月"));
    const form = el("form");
    form.append(field("何月の分", monthChoice(entry, month)), submit("月を変更"), el("p", "日付・金額・残高は変わりません。", "hint"));
    form.onsubmit = event => {
      event.preventDefault();
      const to = new FormData(form).get("month");
      save({action: "months", moves: entry.id + ":" + to}, form, id(column, to));
    };
    box.append(form);
    return box;
  }

  // Payments that may count for another month than they are meant for.
  function checkMonths() {
    open("何月の分かを確認", "支払いが翌月や前の月へ動いた予定です。変わるのは「何月の分」だけで、日付・金額・残高は変わりません。");
    const snapshot = view.snapshot;
    const answer = el("div", "", "told");
    const rows = view.doubtful.map(entry => {
      const box = input("row", entry.id, "checkbox");
      box.required = false;
      box.checked = entry.sure;
      const month = monthChoice(entry, entry.to);
      box.onchange = month.onchange = () => answer.replaceChildren();
      const line = el("p");
      line.append(before(box, entry.title + " " + Number(entry.day.slice(5, 7)) + "/" + Number(entry.day.slice(8)) + " " + money(entry.yen)
        + "円：いま" + yearMonth(entry.month) + "の分 → "), month);
      panel.append(line);
      return {entry, box, month};
    });
    const chosen = () => rows.filter(row => row.box.checked);
    panel.append(button("確認", async () => {
      const moves = chosen().map(row => row.entry.id + ":" + row.month.value).join(",");
      const result = await send({action: "check", then: "months", snapshot, moves}, answer);
      if (!result || !panel.open || moves !== chosen().map(row => row.entry.id + ":" + row.month.value).join(",")) return;
      answer.replaceChildren(...result.lines.map(line => el("p", line)),
        el("p", "控えを取ってから変更します。「元に戻す」で全部戻せます。", "hint"),
        button(result.count + "件を変更", () => save({action: "months", snapshot, moves}, answer), "primary"));
    }, "primary"), " ", button("選んだ予定は、このままでよい",
      () => save({action: "months_seen", snapshot, ids: chosen().map(row => row.entry.id).join(",")}, answer)), answer);
  }

  function date(month, day) {
    const last = new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5)), 0)).getUTCDate();
    return month + "-" + String(day === "end" ? last : Math.min(last, Number(day))).padStart(2, "0");
  }

  function lastDay(column) {
    const days = Object.values(column.months).flat().map(entry => entry.day);
    return days.length ? days.sort().at(-1).slice(8) : "1";
  }

  function editMonth(column, month) {
    const entries = column.months[month] || [];
    const rule = section(column, month);
    const local = {...column, rule};
    open(title(column) + " " + yearMonth(month), "");
    const one = el("div");
    const extra = rule?.mode === "+" && rule.extra[Number(month.slice(5))];
    if (extra && entries.length === 1 && entries[0].linked && !entries[0].edited && !entries[0].off
        && entries[0].yen === rate(rule, month)) {
      const parts = el("p", "毎月分 " + money(rule.yen) + "円 ＋ 加算 " + money(extra) + "円 ＝ ");
      parts.append(el("b", money(entries[0].yen) + "円"));
      panel.append(parts);
    }
    for (const entry of entries) {
      if (!entry.off && entry.day.slice(0, 7) !== month) {
        panel.append(el("p", Number(month.slice(5)) + "月分（" + dayOf(entry.day, month) + (column.kind === "income" ? "に入金）" : "に支払い）")));
      }
    }
    if (rule) one.append(el("p", "この月だけ変更します。毎月の金額は変わりません。", "hint"));
    const fields = entries.map(entry => editRow(local, month, entry, one));
    if (!entries.length) fields.push(editRow(local, month, null, one));
    else if (!column.rule) {
      const more = el("details");
      more.append(el("summary", "この月に もう1件追加"));
      editRow(local, month, null, more);
      one.append(more);
    }
    if (month >= view.this_month && !entries.some(r => r.done || r.due)
        && !column.rule?.yearly && (column.rule || !column.rules)) {
      future(column, month, entries[0], rule, one, fields[0]);
    }
    panel.append(one);
    fields[0]?.focus();
    fields[0]?.select();
  }

  function before(node, text) {
    const label = el("label");
    label.append(node, " " + text);
    return label;
  }

  function future(column, month, entry, rule, one, amount) {
    const single = input("scope", "one", "radio");
    const all = input("scope", "from", "radio");
    single.checked = true;
    const many = el("div");
    many.hidden = true;
    const scope = el("div", "", "scope");
    scope.append(before(single, "この月だけ"), before(all, "この月以降も同じ"));
    panel.append(scope, many);
    const form = el("form");
    const guess = entry && entry.day !== date(month, "end") ? String(Number(entry.day.slice(8))) : "";
    const day = choose("day", [["", "選んでください"], ...days], rule?.day || guess);
    day.required = true;
    const weekend = choose("weekend", ways,
      adjustment(column.kind, rule));
    const yen = input("yen", "");
    const align = input("align", "1", "checkbox");
    align.required = false;
    align.onchange = () => form.requestSubmit();
    const answer = el("div", "", "told");
    // In a month with an amount added, the user says which of the two changes.
    const number = Number(month.slice(5));
    const extra = rule?.mode === "+" ? rule.extra[number] : undefined;
    let part;
    if (extra) {
      const parts = el("div", "", "scope");
      for (const [value, text, now] of [["base", "毎月分を変更", rule.yen], ["extra", "加算（毎年" + number + "月）を変更", extra]]) {
        const node = input("part", value, "radio");
        node.onchange = () => {
          part = value;
          yen.value = now;
          yen.required = value === "base";
        };
        parts.append(before(node, text));
      }
      form.append(parts);
    } else if (rule?.mode === "=") {
      form.append(el("p", "毎年 " + number + "月の金額が変わります。ほかの月の金額は変わりません。日は、ほかの月も変わります。", "hint"));
    }
    form.append(field(rule?.mode === "=" ? "日" : "毎月の日", day), field("金額", yen), field("休みの日のとき", weekend), submit("確認"));
    many.append(form, answer);
    let revision = 0;
    form.oninput = () => {
      revision++;
      answer.replaceChildren();
    };
    single.onchange = all.onchange = () => {
      if (!extra) switchScope(all.checked, amount, yen);
      one.hidden = all.checked;
      many.hidden = !all.checked;
      form.oninput();
    };
    form.onsubmit = async event => {
      event.preventDefault();
      form.oninput();
      const current = revision;
      const fields = {...futureFields(column, month, yen.value, day.value, weekend.value, align.checked), ...(part ? {part} : {})};
      const result = await send({...fields, action: "check", then: "from"}, answer);
      if (!result || revision !== current) return;
      for (const line of result.lines) answer.append(el("p", line));
      if (result.kept || result.limited || align.checked) {
        const option = el("p");
        option.append(before(align, "変えない月も、同じ日と金額にする"));
        answer.append(option);
      }
      const go = button("この内容で保存", () => save({...fields, action: "from"}, answer, id(column, month)), "primary");
      answer.append(go);
      go.focus();
    };
  }

  function addItem() {
    open("項目を追加", "名前を決めると列が増えます。続けて、毎月の日と金額を決めます。");
    const form = el("form");
    form.append(field("名前", input("name", "")), field("種類", choose("kind", [["income", "収入"], ["expense", "支出"]], "expense")),
      submit("追加"));
    form.onsubmit = async event => {
      event.preventDefault();
      const known = new Set(view.columns.map(column => column.item));
      await save({...Object.fromEntries(new FormData(form)), action: "item"}, form);
      const added = view.columns.find(column => !known.has(column.item));
      if (added) editRule(added);
    };
    panel.append(form);
    form.querySelector("input").focus();
  }

  function monthCell(cell, column, month) {
    const entries = column.months[month] || [];
    cell.className = month === view.this_month ? "now" : "";
    if (!column.account) {
      cell.append(el("span", month < view.this_month ? "" : "－", "none"));
      return;
    }
    const node = button("", () => editMonth(column, month), "month");
    node.id = id(column, month);
    const live = entries.filter(entry => !entry.off);
    const where = title(column) + " " + yearMonth(month) + " ";
    if (live.length) {
      const total = live.reduce((sum, entry) => sum + BigInt(entry.yen), 0n);
      const regular = live.length === 1 && live[0].linked && !live[0].edited && live[0].yen === rate(section(column, month), month);
      const changed = live.some(entry => entry.edited);
      const done = live.every(entry => entry.done);
      node.append(el("small", regular ? "" : live.length > 1 ? live.length + "回" : dayOf(live[0].day, month)),
        el("span", total.toLocaleString("ja-JP"), "yen"));
      if (changed) {
        node.classList.add("changed");
        node.append(el("small", "変", "mark"));
      }
      if (done) node.classList.add("done");
      if (live.some(entry => entry.due)) node.append(el("small", "確認", "mark"));
      node.setAttribute("aria-label", where + total.toLocaleString("ja-JP") + "円" + (changed ? " この月だけ変更した" : "") +
        (done ? " 済み" : ""));
    } else {
      const text = entries.length ? "なし" : column.unset.includes(month) ? "未定" : "－";
      node.append(el("span", text, text === "未定" ? "unset" : "none"));
      if (entries.length) node.classList.add("changed");
      node.setAttribute("aria-label", where + (text === "－" ? "予定なし" : text));
    }
    cell.append(node);
  }

  // What explains the page is there when it is asked for, and stays as it was over a save.
  let asked = false;
  document.addEventListener("click", function away(event) {
    if (!root.isConnected) return document.removeEventListener("click", away);  // Another table took its place.
    const box = root.querySelector(".help");
    if (box?.open && !box.contains(event.target)) box.open = false;
  });
  async function adjust() {
    open("営業日にまとめて変更");
    const snapshot = view.snapshot;
    const first = await send({action: "check", then: "adjust"}, panel);
    if (!first || !panel.open) return;
    const answer = el("div");
    const boxes = first.groups.map(group => {
      const box = input("item", group.id, "checkbox");
      box.required = false;
      box.checked = true;
      box.onchange = () => check();
      const days = el("details");
      days.append(el("summary", group.days.length + "件の日付を見る"));
      const list = el("ul", "", "gone");
      list.append(...group.days.map(line => el("li", line)));
      days.append(list);
      panel.append(before(box, group.title + "：" + group.way + "に"), days);
      panel.append(...group.notes.map(line => el("p", line, "hint")));
      return box;
    });
    if (first.skipped.length) {
      const list = el("ul", "", "gone");
      list.append(...first.skipped.map(line => el("li", line)));
      panel.append(el("p", "変更しない予定"), list);
    }
    panel.append(answer);
    let turn = 0;
    const chosen = () => boxes.filter(box => box.checked).map(box => box.value).join(",");
    const show = result => {
      answer.replaceChildren(...result.lines.map(line => el("p", line)));
      if (!result.count) return answer.append(el("p", boxes.length ? "変更する項目を選んでください。" : "変更する予定はありません。"));
      answer.append(el("p", "控えを取ってから変更します。「元に戻す」で全部戻せます。", "hint"),
        button(result.count + "件を変更", () => save({action: "adjust", snapshot, items: chosen()}, answer), "primary"));
    };
    const check = async () => {
      const mine = ++turn;
      answer.replaceChildren();  // Nothing can be saved until the answer for this choice is here.
      for (const box of boxes) box.disabled = true;
      const result = await send({action: "check", then: "adjust", snapshot, items: chosen()}, answer);
      for (const box of boxes) box.disabled = false;
      if (result && mine === turn && panel.open) show(result);
    };
    show(first);
  }

  function help(lines) {
    lines.push("休みの日＝土日・祝日・12/31〜1/3。初めは、収入が前の営業日、支出が後の営業日です",
      "「営業日にまとめて変更」は、休みの日に当たる先の予定を、日付を見てから変更します");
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

  function render() {
    top.replaceChildren();
    const undo = button("↶ 元に戻す", () => save({action: "undo"}, top), "undo");
    undo.title = view.undo ? "戻す操作：" + view.undo : "戻せる操作はありません";
    undo.disabled = !view.undo;
    const hint = el("div", "", "hint");
    hint.append(undo);
    if (view.months[0] < view.this_month) {
      hint.append(button(past ? "過ぎた月を閉じる" : "過ぎた月を見る", () => { past = !past; render(); }));
    }
    const quiet = view.columns.filter(column => column.state === "idle");  // One that has ended is in the settings.
    if (quiet.length) {
      hint.append(button(idle ? "使っていない項目を閉じる" : "使っていない項目 " + quiet.length + "件",
        () => { idle = !idle; render(); }));
    }
    hint.append(button("＋ 項目を追加", addItem), button("営業日にまとめて変更", adjust));
    top.append(hint);
    if (view.doubtful.length) {
      const news = el("p", "何月の分かを確認する予定が " + view.doubtful.length + "件あります ");
      news.append(button("確認", checkMonths));
      top.append(news);
    }

    const columns = view.columns.filter(column => column.state === "open" || (idle && column.state === "idle"));
    const months = view.months.filter(month => past || month >= view.this_month);
    const table = el("table");
    const head = table.createTHead();
    const groups = head.insertRow();
    groups.append(el("th", ""));
    for (const [kind, name] of [["income", "収入"], ["expense", "支出"]]) {
      const count = columns.filter(column => column.kind === kind).length;
      if (!count) continue;
      const cell = el("th", name, "group " + kind);
      cell.colSpan = count;
      cell.scope = "colgroup";
      groups.append(cell);
    }
    const names = head.insertRow();
    const rules = head.insertRow();
    names.append(el("th", "項目"));
    rules.append(el("th", "毎月"));
    let before;
    for (const column of columns) {
      const first = before && before !== column.kind ? "first" : "";
      before = column.kind;
      const name = el("th", "", first + (column.state === "idle" ? " idle" : ""));
      const heading = button(column.name, () => editRule(column), "name");
      name.scope = "col";
      heading.append(el("small", column.account_name));
      name.append(heading);
      if (column.state === "idle") name.append(el("small", "使っていない", "unused"));
      names.append(name);
      const cell = el("td", "", "rule " + first + (column.state === "idle" ? " idle" : ""));
      const node = button("", () => editRule(column), "every");
      node.id = id(column, "rule");
      const rule = column.rule;
      if (rule) {
        node.append(el("span", (rule.yearly ? "毎年" : "") + rule.text), el("b", rule.mode === "=" ? priceText(rule) : money(rule.yen), "yen"));
        if (rule.mode === "+") node.append(el("small", "＋" + priceText(rule).split("＋")[1]));
        if (rule.weekend !== "none") node.append(el("small", rule.weekend === "previous" ? "休みの日は前の営業日" : "休みの日は後の営業日"));
        if (view.months.some(month => month > view.this_month && month < rule.start)) node.append(el("small", yearMonth(rule.start) + "から"));
        const next = column.sections[1];
        if (next) node.append(el("small", yearMonth(next.start) + "から " + priceText(next)));
        else if (rule.end) node.append(el("small", yearMonth(rule.end) + "まで"));
      } else {
        if (column.each) node.append(el("small", "基準日 " + column.each.text));
        node.append(el("span", column.rules > 1 ? "決まり" + column.rules + "つ" : column.state !== "open" ? "予定なし"
          : column.account ? "毎回違う" : "まだ決めていない", "loose"));
      }
      node.setAttribute("aria-label", title(column) + " " + node.textContent + " 決める");
      cell.append(node);
      rules.append(cell);
    }
    const body = table.createTBody();
    for (const month of months) {
      if (month.endsWith("-01") || month === months[0]) {
        const line = body.insertRow();
        line.className = "year-line";
        const name = el("th");
        name.colSpan = columns.length + 1;
        name.scope = "colgroup";
        name.append(el("span", month.slice(0, 4) + "年"));
        line.append(name);
      }
      const row = body.insertRow();
      const label = el("th", Number(month.slice(5)) + "月");
      label.scope = "row";
      if (month === view.this_month) label.append(el("small", " 今月"));
      row.append(label);
      let last;
      for (const column of columns) {
        const cell = row.insertCell();
        monthCell(cell, column, month);
        if (column.state === "idle") cell.classList.add("idle");
        if (last && last !== column.kind) cell.classList.add("first");
        last = column.kind;
      }
    }
    const from = [scroll.scrollLeft, scroll.scrollTop];
    scroll.replaceChildren(table);
    [scroll.scrollLeft, scroll.scrollTop] = from;
    if (!columns.length) scroll.replaceChildren(el("p", "項目がまだありません。「＋ 項目を追加」から始めます。"));
    const notes = ["上の「毎月」を決めると、先の月の全部に入ります。違う月だけ、その月を押して変更します"];
    notes.push("ある月から後を変えるときは、その月を押して「この月以降も同じ」を選びます");
    notes.push("ボーナス払いのように年に数回だけ違うときは、上の「毎月」で「決めた月だけ加算」か「決めた月だけ」を選びます");
    if (scroll.querySelector(".unset")) notes.push("未定：金額が決まっていない月。残高では0円として計算します。使わない月は、押して「－」にします");
    const marks = [...scroll.querySelectorAll(".mark")].map(node => node.textContent);
    notes.push("－：予定のない月");
    if ([...scroll.querySelectorAll("td")].some(cell => cell.textContent === "なし")) notes.push("なし：その月だけ削除した");
    if (scroll.querySelector(".done")) notes.push("薄い数字：済み");
    if (marks.includes("変")) notes.push("変：その月だけ変更した");
    if (marks.includes("確認")) notes.push("確認：今日までの予定。押して、済みにするか実際の金額を入れます");
    hint.append(help(notes));
    fit();
  }
  render();
}
