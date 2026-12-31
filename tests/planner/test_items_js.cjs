const test = require("node:test");
const assert = require("node:assert/strict");
const {rate, priceText, total, adjustment, dayOf, section, futureFields, switchScope} = require("../../planner/static/items.js");

test("月の選択と確認", () => {
  const column = {item:"2", account:"1", sections:[{start:"2027-01",end:"2027-03"}, {start:"2027-04",end:""}]};
  assert.equal(section(column,"2027-04"), column.sections[1]);
  const one = {value:"123"}, many = {};
  switchScope(true, one, many);
  assert.equal(many.value, "123");
  many.value = "456";
  switchScope(false, one, many);
  assert.equal(one.value, "456");
  assert.deepEqual(futureFields(column,"2027-04",many.value,"end","next",true),
    {item:"2",account:"1",month:"2027-04",yen:"456",day:"end",weekend:"next",align:"1"});
});

test("月を開き、範囲を切り替え、確認した内容を保存する", async () => {
  const fs = require("node:fs");
  const vm = require("node:vm");
  const sent = [];
  let blocked = true;  // Amounts are still to come.
  const nodes = [];
  function element(tag) {
    const node = {
      tag, children: [], style: {}, dataset: {}, classList: {add() {}},
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      add(option) { if (option.selected) this.value = option.value; },
      setAttribute() {}, removeAttribute() {}, focus() {}, select() {}, close() {}, showModal() {},
      querySelector() {}, querySelectorAll() { return []; }, closest() { return root; },
      getBoundingClientRect() { return {top: 0}; },
      createTHead() { return this; }, createTBody() { return this; },
      insertRow() { return element("tr"); }, insertCell() { return element("td"); }
    };
    nodes.push(node);
    return node;
  }
  const root = element("main");
  const rule = {id:"1", start:"2027-04", end:"", day:"end", weekend:"next", yen:"50"};
  const column = {item:"2", account:"1", name:"架空", records:true, state:"open", kind:"expense", unset:[],
    rule, rules:1, sections:[rule], months:{"2027-04":[{day:"2027-04-30", yen:"50", linked:true}]}};
  const view = {columns:[column], doubtful:[], months:["2027-04"], this_month:"2027-04", snapshot:"v1"};
  root.dataset.items = JSON.stringify(view);
  vm.runInNewContext(fs.readFileSync(require.resolve("../../planner/static/items.js"), "utf8"), {
    document: {createElement:element, addEventListener() {}, querySelector:s => s === "#items" ? root : null,
      getElementById:() => root},
    window: {addEventListener() {}}, ResizeObserver: class { observe() {} },
    Option: class { constructor(text, value, _, selected) { Object.assign(this, {value, selected}); } },
    crypto:require("node:crypto").webcrypto, clearTimeout,
    async fetch(_, request) {
      const body = JSON.parse(request.body);
      sent.push(body);
      return {ok:true, json:async () => body.action !== "check" ? view
        : body.then === "delete" && blocked ? {blocked:"2027年4月"} : {kept:1, lines:["確認"]}};
    }
  });
  nodes.find(n => n.className === "month").onclick();
  const [single, all] = nodes.filter(n => n.type === "radio");
  const [one, many] = nodes.filter(n => n.name === "yen");
  assert.equal(single.checked, true);
  one.value = "900";
  all.checked = true;
  all.onchange();
  assert.equal(many.value, "900");
  const form = nodes.filter(n => n.tag === "form").at(-1);
  const check = () => form.onsubmit({preventDefault() {}});
  await check();
  assert.equal(sent[0].then, "from");
  assert.equal(sent[0].align, undefined);
  const answer = nodes.find(n => n.className === "told");
  const align = nodes.find(n => n.name === "align");
  const offered = () => answer.children.some(n => n.children?.some(label => label.children.includes(align)));
  assert.equal(offered(), true);  // Right under the months that stay.
  align.checked = true;
  form.oninput();
  assert.equal(answer.children.length, 0);
  await check();
  await answer.children.at(-1).onclick();
  assert.deepEqual(sent.map(b => b.action), ["check","check","from"]);
  const {key, snapshot, action, ...fields} = sent.at(-1);
  assert.deepEqual(fields, futureFields(column,"2027-04","900","end","next",true));
  nodes.find(n => n.tag === "button" && n.textContent === "架空").onclick();
  await nodes.find(n => n.textContent === "この項目を削除").onclick();
  assert.equal(sent.at(-1).then, "delete");
  assert.equal(nodes.some(n => n.textContent === "削除"), false);  // Nothing can be deleted while amounts are to come.
  await nodes.find(n => n.textContent === "これからの金額をまとめてなくす").onclick();
  assert.equal(sent.at(-1).then, "clear");
  blocked = false;
  await nodes.filter(n => n.textContent === "この内容で保存").at(-1).onclick();
  assert.deepEqual(sent.slice(-2).map(b => b.then || b.action), ["clear", "delete"]);  // It goes on with the deletion.
  await nodes.filter(n => n.textContent === "削除").at(-1).onclick();
  assert.equal(sent.at(-1).since, undefined);
  assert.equal(sent.at(-1).action, "delete");
  assert.equal(sent.at(-1).account, "1");

  Object.assign(column, {records:false, account:"", rules:0, rule:null, sections:[], months:{}});
  view.accounts = [["1", "架空甲"]];
  nodes.filter(n => n.tag === "button" && n.textContent === "架空").at(-1).onclick();
  await nodes.filter(n => n.textContent === "この項目を削除").at(-1).onclick();
  assert.equal(sent.at(-1).account, "");
  assert.equal(sent.at(-1).since, undefined);
});

test("新しい決まりと保存済みの調整", () => {
  assert.equal(adjustment("income"), "previous");
  assert.equal(adjustment("expense"), "next");
  assert.equal(adjustment("expense", {weekend: "none"}), "none");
});

test("ほかの月へ動いた日は、月も出す", () => {
  assert.equal(dayOf("2027-12-26", "2027-12"), "26日");
  assert.equal(dayOf("2028-01-04", "2027-12"), "1/4");
});

test("年に数回だけ違う金額", () => {
  const more = {mode:"+", yen:"40000", extra:{"1":"30000","7":"50000"}};
  const only = {mode:"=", yen:"300000", extra:{"6":"300000","12":"350000"}};
  assert.deepEqual(["2027-01","2027-02","2028-07"].map(m => rate(more, m)), ["70000","40000","90000"]);
  assert.deepEqual(["2027-06","2027-07","2027-12"].map(m => rate(only, m)), ["300000",undefined,"350000"]);
  assert.equal(rate({yen:"5"}, "2027-01"), "5");
  assert.equal(rate(undefined, "2027-01"), undefined);
  assert.equal(priceText(more), "40,000 ＋1・7月");
  assert.equal(priceText(only), "月ごとの金額");
  assert.equal(priceText({...only, extra:{"6":"5","12":"5"}}), "5");
  assert.equal(total("40,000", "30000"), "70,000");
  assert.equal(total("40,000", ""), "40,000");
  assert.equal(total("40,000", "x"), "－");
});
