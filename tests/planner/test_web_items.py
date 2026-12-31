import json
import re
import unittest
from contextlib import closing
from datetime import date
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from planner.web import create_app
from planner.web_items import uniform
from tests.planner.flow_fixture import adopt

TODAY = date(2026, 12, 27)
HOST = "http://127.0.0.1:8896"
SALARY, RENT, CARD, BONUS, SAVING = range(1, 6)


class Items(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "test.sqlite"
        with open_database(self.db, today=TODAY) as db, db:
            for i, name in enumerate(("架空甲", "架空乙"), 1):
                db.execute("""INSERT INTO accounts(id,code,name,active_from,planning,opening_on,opening_yen)
                              VALUES (?,?,?,'2026-01-01',1,'2026-12-01',1000000)""", (i, f"a{i}", name))
            for i, (name, kind) in enumerate((("給与", "income"), ("家賃", "expense"), ("カード1", "expense"),
                                              ("賞与", "income"), ("積立", "expense")), 1):
                db.execute("INSERT INTO items(id,code,name,kind,active_from) VALUES (?,?,?,?,'2026-01-01')",
                           (i, f"i{i}", name, kind))

    def add(self, *rows, origin="manual"):
        """item, day, amount"""
        with open_database(self.db, today=TODAY) as db, db:
            for item, day, yen in rows:
                kind = "income" if item in (SALARY, BONUS) else "expense"
                db.execute("""INSERT INTO flows(kind,item_id,account_id,forecast_on,forecast_yen,origin)
                              VALUES (?,?,1,?,?,?)""", (kind, item, day, yen, origin))
                set_months(db)

    def months(self, item, day, yen, years=(2027, 2028)):
        self.add(*((item, f"{y}-{m:02}-{day:02}", yen) for y in years for m in range(1, 13)))

    def client(self):
        app = create_app(self.db, today=TODAY)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=HOST, headers={"Origin": HOST})

    async def page(self):
        async with self.client() as client:
            page = await client.get("/items")
        self.assertEqual(page.status_code, 200)
        self.state = json.loads(unescape(re.search('data-items="([^"]+)"', page.text)[1]))
        return page.text

    async def send(self, action, status=200, **fields):
        async with self.client() as client:
            response = await client.post("/edit/items", json=dict(
                snapshot=self.state["snapshot"], key=uuid4().hex, action=action) | fields)
        self.assertEqual(response.status_code, status, response.text[:200])
        if status == 200 and action != "check":
            self.state = response.json()
        return response.json()

    async def rule(self, item, day="10", yen="70000", status=200, weekend="none", since="2026-12", **more):
        fields = dict(item=str(item), account="1", day=str(day), yen=str(yen), weekend=weekend, since=since) | more
        told = await self.send("check", status, then="rule", **fields)
        if status == 200:
            await self.send("rule", **fields)
        return told

    def column(self, item):
        found = [c for c in self.state["columns"] if c["item"] == str(item)]
        self.assertEqual(len(found), 1)
        return found[0]

    def cells(self, item, start="2026-12"):
        return {month: [(row["day"], int(row["yen"])) for row in rows if not row["off"]]
                for month, rows in self.column(item)["months"].items() if month >= start}

    def rows(self):
        with closing(__import__("sqlite3").connect(self.db)) as db:
            return db.execute("SELECT * FROM flows ORDER BY id").fetchall()

    def plan(self):
        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY, display_start=TODAY,
                         plan_end=data.plan_end)
        return {on: {a: cell.balance.yen for a, cell in cells.items()} for on, cells in plan.cells.items()}

    async def test_only_the_same_amount_on_the_same_day_becomes_a_rule(self):
        self.months(RENT, 10, 70000)
        self.months(CARD, 26, 60000)
        self.add((CARD, "2026-11-26", 1), (CARD, "2026-12-27", 3000))
        self.add((BONUS, "2027-06-30", 300000), (BONUS, "2028-06-30", 300000))
        self.add(*((SAVING, f"2027-{m:02}-05", 20000) for m in range(1, 7)))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET forecast_yen=61000 WHERE item_id=? AND forecast_on='2028-05-26'", (CARD,))
        before, rows = self.plan(), len(self.rows())
        adopt(self.db, TODAY)
        self.assertEqual(self.plan(), before)
        self.assertEqual(len(self.rows()), rows)
        self.assertEqual(adopt(self.db, TODAY), [])
        html = await self.page()
        self.assertEqual(self.state["undo"], "")
        self.assertLess(html.index(">収入・支出</a>"), html.index(">見通し</a>"))
        self.assertNotIn(">定期登録</a>", html)
        self.assertEqual((self.column(RENT)["rule"]["text"], self.column(RENT)["rule"]["yen"]), ("10日", "70000"))
        self.assertIsNone(self.column(CARD)["rule"])
        self.assertIsNone(self.column(BONUS)["rule"])
        self.assertIsNone(self.column(SAVING)["rule"])  # Its rows run out, and nobody said that it ends there.
        self.assertEqual(self.column(SAVING)["unset"], ["2026-12", *self.span("2027-07", "2028-12")])

    async def test_dates_moved_by_weekends(self):
        def rows(*days):
            self.add(*((SAVING, day, 500) for day in days))
            data = load_planner_data(self.db, today=TODAY)
            return uniform([f for f in data.flows if f.forecast_on > TODAY], SAVING, data.plan_end)

        rule = rows("2027-01-25", "2027-02-25", "2027-03-25", "2027-04-23", "2027-05-25", "2027-06-25", "2027-07-23")
        self.assertEqual((rule.anchor_on.day, rule.weekend, rule.end_on), (25, "previous", date(2027, 7, 31)))
        self.assertIsNone(rows("2027-08-26"))  # No rule says this.

    async def test_end_of_month_in_february(self):
        await self.page()
        await self.rule(RENT, "31")
        cells = self.cells(RENT)
        self.assertEqual(cells["2027-02"], [("2027-02-28", 70000)])
        self.assertEqual(cells["2028-02"], [("2028-02-29", 70000)])
        self.assertEqual(cells["2027-04"], [("2027-04-30", 70000)])
        self.assertEqual(cells["2026-12"], [("2026-12-31", 70000)])
        self.assertEqual(len(cells), 25)
        await self.rule(RENT, "end", 80000)
        self.assertEqual(self.cells(RENT)["2027-02"], [("2027-02-28", 80000)])

    async def test_one_month_stays_when_the_rule_changes(self):
        self.months(RENT, 10, 70000)
        self.add((RENT, "2026-11-10", 65000))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET actual_state='confirmed', actual_on='2026-11-11', actual_yen=65500"
                       " WHERE forecast_on='2026-11-10'")
        adopt(self.db, TODAY)
        await self.page()
        row = self.column(RENT)["months"]["2027-03"][0]
        await self.send("plan", id=row["id"], day="2027-03-12", yen="78000")
        gone = self.column(RENT)["months"]["2027-05"][0]
        await self.send("exclude", id=gone["id"])
        told = await self.send("check", then="rule", item="2", account="1", day="15", yen="72000", weekend="none")
        self.assertIn("22か月分が変わります", told["lines"][0])
        self.assertIn("個別に変更した 2か月（2027年3・5月）は変えません", " ".join(told["lines"]))
        before = self.rows()
        await self.send("rule", item="2", account="1", day="15", yen="72000", weekend="none")
        cells = self.cells(RENT, "2026-01")
        self.assertEqual(cells["2026-11"], [("2026-11-11", 65500)])
        self.assertEqual(cells["2027-03"], [("2027-03-12", 78000)])
        self.assertEqual(cells["2027-05"], [])
        self.assertEqual(cells["2027-04"], [("2027-04-15", 72000)])
        self.assertTrue(self.column(RENT)["months"]["2027-03"][0]["edited"])
        await self.send("undo")
        self.assertEqual([r[:-2] + r[-1:] for r in self.rows()], [r[:-2] + r[-1:] for r in before])  # All but the version.
        await self.send("again", id=gone["id"], day="2027-05-20", yen="1000")
        self.assertEqual(self.cells(RENT)["2027-05"], [("2027-05-20", 1000)])
        await self.send("again", id=gone["id"])
        self.assertEqual(self.cells(RENT)["2027-05"], [("2027-05-10", 70000)])
        self.assertFalse(self.column(RENT)["months"]["2027-05"][0]["edited"])

    async def test_today_and_the_past_are_never_changed(self):
        self.add((RENT, "2026-12-10", 1), (RENT, "2026-12-27", 2), (CARD, "2026-12-10", 5))
        await self.page()
        kept = self.rows()
        await self.rule(RENT, 28)
        await self.rule(CARD, 28)  # December is over for this item: its payment is still open, but late.
        self.assertEqual([r[:-2] + r[-1:] for r in self.rows()[:3]], [r[:-2] + r[-1:] for r in kept])
        self.assertEqual(len(self.cells(RENT)["2026-12"]), 2)
        self.assertEqual(self.cells(CARD)["2026-12"], [("2026-12-10", 5)])
        self.assertEqual(self.cells(CARD)["2027-01"], [("2027-01-28", 70000)])

    async def test_this_month_when_the_new_day_is_over(self):
        self.add((RENT, "2026-12-31", 300), (RENT, "2027-01-31", 300))
        await self.page()
        told = await self.rule(RENT, 5)
        self.assertIn("12月31日の 300円は、新しい日がもう過ぎているので、そのまま残します。", told["lines"])
        self.assertEqual(self.cells(RENT)["2026-12"], [("2026-12-31", 300)])
        self.assertEqual(self.cells(RENT)["2027-01"], [("2027-01-05", 70000)])

    async def test_different_amounts_become_one_and_come_back(self):
        self.add(*((CARD, f"2027-{m:02}-26", 50000 + m) for m in range(1, 13)))
        await self.page()
        self.assertIsNone(self.column(CARD)["rule"])
        before, plan = self.rows(), self.plan()
        told = await self.rule(CARD, 26, 55000)
        self.assertIn("50,001〜50,012円", " ".join(told["lines"]))
        self.assertEqual({v[0][1] for v in self.cells(CARD).values()}, {55000})
        self.assertEqual(len(self.cells(CARD)), 24 + 0)  # December 26 is over.
        self.assertEqual({len(v) for v in self.cells(CARD).values()}, {1})
        await self.send("undo")
        self.assertEqual([r[:-2] + r[-1:] for r in self.rows()], [r[:-2] + r[-1:] for r in before])
        self.assertEqual(self.plan(), plan)

    async def test_stop_and_start_again(self):
        self.months(RENT, 10, 70000)
        adopt(self.db, TODAY)
        await self.page()
        row = self.column(RENT)["months"]["2027-09"][0]
        await self.send("plan", id=row["id"], day="2027-09-10", yen="9")
        told = await self.send("check", then="stop", item="2", account="1", since="2027-07")
        self.assertIn("17か月分の予定がなくなります", " ".join(told["lines"]))
        self.assertIn("2027年9月", " ".join(told["lines"]))
        await self.send("stop", item="2", account="1", since="2027-07")
        self.assertEqual([m for m, rows in self.cells(RENT).items() if rows],
                         [f"2027-{m:02}" for m in (1, 2, 3, 4, 5, 6, 9)])
        self.assertEqual(self.column(RENT)["rule"]["end"], "2027-06")
        await self.send("rule", item="2", account="1", day="10", yen="71000", weekend="none", since="again")
        cells = self.cells(RENT)
        self.assertEqual(cells["2028-12"], [("2028-12-10", 71000)])
        self.assertEqual(cells["2027-09"], [("2027-09-10", 9)])
        self.assertEqual({len(v) for v in cells.values()}, {1})

    async def test_stop_an_item_without_a_rule(self):
        self.add(*((CARD, f"2027-{m:02}-26", 50000 + m) for m in range(1, 13)))
        await self.page()
        await self.send("stop", item="3", account="1", since="2027-04")
        self.assertEqual(sorted(self.cells(CARD)), ["2027-01", "2027-02", "2027-03"])
        await self.send("stop", 422, item="3", account="1", since="2028-04")

    async def test_a_payment_entered_while_stopped_is_not_doubled(self):
        await self.page()
        await self.rule(RENT, 10, 100, since="2027-01")
        await self.send("stop", item="2", account="1", since="2027-03")
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-03-12", yen="999")
        fields = dict(item="2", account="1", day="10", yen="100", weekend="none", since="again")
        told = await self.send("check", then="rule", **fields)
        self.assertIn("2027年3月", " ".join(told["lines"]))
        await self.send("rule", **fields)
        self.assertEqual(self.cells(RENT)["2027-03"], [("2027-03-12", 999)])
        self.assertEqual(self.cells(RENT)["2027-04"], [("2027-04-10", 100)])

    async def test_a_payment_entered_on_the_day_another_month_moves_to(self):
        """1 May 2027 is a Saturday, so that payment is made on 30 April. A row typed there belongs to April."""
        await self.page()
        await self.rule(RENT, 1, 100, weekend="previous", since="2027-01")
        await self.send("stop", item="2", account="1", since="2027-04")
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-04-30", yen="999")
        fields = dict(item="2", account="1", day="1", yen="100", weekend="previous", since="again")
        told = await self.send("check", then="rule", **fields)
        self.assertIn("2027年4月", " ".join(told["lines"]))
        await self.send("rule", **fields)
        self.assertEqual(self.cells(RENT)["2027-04"], [("2027-04-30", 999)])
        self.assertEqual(self.cells(RENT)["2027-05"], [("2027-04-30", 100)])

    async def test_every_changed_month_is_named(self):
        self.months(RENT, 10, 100)
        adopt(self.db, TODAY)
        await self.page()
        for month in ("2027-01", "2027-02", "2027-03", "2027-04", "2027-05", "2028-02"):
            row = self.column(RENT)["months"][month][0]
            await self.send("plan", id=row["id"], day=month + "-10", yen="999")
        await self.send("irregular", item="2", account="1")
        told = await self.send("check", then="stop", item="2", account="1", since="2027-01")
        self.assertIn("6か月（2027年1・2・3・4・5月、2028年2月）", " ".join(told["lines"]))

    async def test_missing_amounts_are_told_where_the_balance_is_judged(self):
        """Without an amount a month counts as 0 yen, so no page may say that the money is enough."""
        async def pages():
            async with self.client() as client:
                sheet, outlook = await client.get("/table"), await client.get("/")
            return json.loads(unescape(re.search('data-sheet="([^"]+)"', sheet.text)[1])), outlook.text

        self.months(RENT, 10, 100)  # Every month has an amount.
        self.add((RENT, "2026-12-10", 100))
        adopt(self.db, TODAY)
        sheet, outlook = await pages()
        self.assertIsNone(sheet["unset"])
        self.assertIn("月）まで不足はありません", outlook)
        self.assertNotIn("未定", outlook)

        self.add(*((CARD, f"2027-{m:02}-26", 50 + m) for m in range(1, 13)))
        self.add(*((SALARY, f"2027-{m:02}-25", 900 + m) for m in range(1, 13)))
        self.add((CARD, "2028-01-26", 60))
        sheet, outlook = await pages()
        text = "金額が未定の項目があります（2026年12月から、給与ほか1項目）。0円として計算しています。"
        self.assertEqual(sheet["unset"], text)
        self.assertEqual((sheet["unset_count"], sheet["periods"]), (2, []))
        self.assertIn(text, outlook)
        self.assertIn('href="/items"', outlook.split(text)[1][:80])
        self.assertNotIn('class="answer">計画末', outlook)
        self.assertIn("金額が決まっている分では、計画末（2028年12月）まで不足はありません", outlook)

        self.add((RENT, "2027-02-11", 5_000_000))  # A shortage does not hide it.
        sheet, outlook = await pages()
        self.assertTrue(sheet["periods"])
        self.assertEqual(sheet["unset"], text)
        self.assertIn(text, outlook)

    async def test_every_month_without_an_amount_is_told(self):
        """Nothing is guessed from the other months, whatever they look like."""
        self.months(CARD, 26, 5)
        self.add(*((SAVING, f"{m}-05", 5) for m in self.span("2026-09", "2027-04", "2027-01")))
        self.add((BONUS, "2027-06-30", 5), (BONUS, "2028-06-30", 5))
        self.add(*((RENT, f"2026-{m:02}-10", 5) for m in range(2, 13)))  # Nothing is planned any more.
        await self.page()
        self.assertEqual(self.column(CARD)["unset"], ["2026-12"])
        self.assertEqual(self.column(SAVING)["unset"], ["2027-01", *self.span("2027-05", "2028-12")])
        self.assertEqual(self.column(BONUS)["unset"], self.span("2026-12", "2028-12", "2027-06", "2028-06"))
        self.assertEqual((self.column(RENT)["unset"], self.column(RENT)["state"]), (self.span("2027-01", "2028-12"), "open"))
        self.assertEqual(self.column(SALARY)["unset"], [])  # Never used: "not decided yet".
        await self.send("plan", item_id="5", account_id="1", kind="expense", day="2027-08-05", yen="7")
        self.assertEqual(self.column(SAVING)["unset"], ["2027-01", *self.span("2027-05", "2028-12", "2027-08")])

    async def test_months_that_are_not_used(self):
        self.add((BONUS, "2026-12-10", 5), (BONUS, "2027-06-30", 5), (BONUS, "2028-06-30", 5))
        await self.page()
        plan, all_months = self.plan(), self.column(BONUS)["unset"]
        await self.send("unused", item="4", account="1", month="2027-03")
        self.assertEqual(self.column(BONUS)["unset"], [m for m in all_months if m != "2027-03"])
        self.assertNotIn("2027-03", self.column(BONUS)["months"])
        await self.send("unused", 422, item="4", account="1", month="2027-03")
        await self.send("unused", 422, item="4", account="1", month="2027-06")
        await self.send("unused", item="4", account="1")
        self.assertEqual(self.column(BONUS)["unset"], [])
        self.assertEqual(self.plan(), plan)
        self.assertEqual(sorted(self.cells(BONUS)), ["2026-12", "2027-06", "2028-06"])
        async with self.client() as client:
            self.assertIn("月）まで不足はありません", (await client.get("/")).text)
            for path in ("/table", "/daily", "/overview", "/recurrences", "/settings"):
                self.assertEqual((await client.get(path)).status_code, 200)
        self.assertEqual(self.state["undo"], "使わない月の指定（21件）")
        await self.send("undo")
        self.assertEqual(self.column(BONUS)["unset"], [m for m in all_months if m != "2027-03"])
        await self.send("plan", item_id="4", account_id="1", kind="income", day="2027-03-10", yen="9")  # Used after all.
        self.assertEqual(self.cells(BONUS)["2027-03"], [("2027-03-10", 9)])
        await self.rule(BONUS, 20, 30)  # A rule fills the months that were not used.
        cells = self.cells(BONUS)
        self.assertEqual({len(rows) for rows in cells.values()}, {1})
        self.assertEqual(len(cells), 25)

    async def test_the_last_month_when_the_item_or_the_account_ends(self):
        self.add((CARD, "2027-01-26", 5))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE items SET active_to='2027-03-15' WHERE id=?", (CARD,))
        await self.page()
        self.assertEqual(self.column(CARD)["unset"], ["2026-12", "2027-02", "2027-03"])
        await self.send("unused", item="3", account="1")
        self.assertEqual(self.column(CARD)["unset"], [])

    async def test_what_was_answered_before_the_start(self):
        """Not used any more when the plan starts, and a whole year left empty in the sheet: decided once, at the start."""
        self.add(*((CARD, f"2026-{m:02}-26", 50 + m) for m in range(1, 12)))
        self.add(*((SAVING, f"{m}-05", 50) for m in (*self.span("2026-01", "2026-12"), *self.span("2028-01", "2028-11"))))
        self.add((RENT, "2026-12-28", 5), (RENT, "2027-06-10", 5), *((RENT, f"{m}-10", 5) for m in self.span("2028-01", "2028-12")))
        plan = self.plan()
        adopt(self.db, TODAY)
        self.assertEqual((self.plan(), adopt(self.db, TODAY)), (plan, []))
        await self.page()
        self.assertEqual((self.column(CARD)["unset"], self.column(CARD)["state"]), ([], "idle"))
        self.assertEqual(self.column(SAVING)["unset"], ["2028-12"])
        waiting = self.span("2027-01", "2027-12", "2027-06")
        self.assertEqual(self.column(RENT)["unset"], waiting)
        row = self.column(RENT)["months"]["2027-06"][0]
        await self.send("plan", id=row["id"], day="2028-01-05", yen="5")  # The year was not empty in the sheet.
        self.assertEqual(self.column(RENT)["unset"], waiting)  # It is still the payment of June.
        async with self.client() as client:
            self.assertIn("終了・削除した行はありません", (await client.get("/settings")).text)

    async def test_a_rule_covers_only_its_own_months(self):
        with open_database(self.db, today=TODAY) as db, db:
            for start, end in (("2027-01-01", "2027-06-30"), ("2027-10-01", None)):
                db.execute("""INSERT INTO recurrences(item_id,account_id,start_on,end_on,cadence,anchor_on,day_rule,weekend,amount_yen,payday)
                              VALUES (2,1,?,?,'monthly','2000-01-10','anchor','none',5,0)""", (start, end))
        await self.page()
        self.assertEqual(self.column(RENT)["unset"], ["2026-12", "2027-07", "2027-08", "2027-09"])

    async def test_stop_a_rule_from_its_first_month(self):
        self.add(*((CARD, f"{m}-26", 50) for m in self.span("2026-12", "2028-12", "2027-03")))
        await self.page()
        await self.rule(CARD, 26, 100, since="2027-04")
        self.assertEqual(self.column(CARD)["unset"], ["2027-03"])
        await self.send("stop", item="3", account="1", since="2027-04")
        self.assertEqual(self.column(CARD)["unset"], ["2027-03"])

    async def test_a_rule_hides_no_month_that_was_told(self):
        self.add(*((CARD, f"{m}-26", 50) for m in self.span("2027-05", "2028-12")))
        await self.page()
        await self.rule(CARD, 26, 100, since="2027-05")
        self.assertEqual(self.column(CARD)["unset"], self.span("2026-12", "2027-04"))

    async def test_this_month_when_the_day_of_the_rule_is_over(self):
        self.months(RENT, 28, 5)
        await self.page()
        self.assertEqual(self.column(RENT)["unset"], ["2026-12"])
        await self.rule(RENT, 10, 100)
        self.assertEqual(self.column(RENT)["unset"], ["2026-12"])
        await self.send("irregular", item="2", account="1")
        self.assertEqual(self.column(RENT)["unset"], ["2026-12"])

    async def test_stop_a_new_item_from_this_month(self):
        await self.page()
        await self.rule(RENT, 26, 100, since="2027-05")
        self.assertEqual(self.column(RENT)["unset"], [])
        await self.send("stop", item="2", account="1", since="2026-12")
        self.assertEqual(self.column(RENT)["unset"], [])

    async def test_months_before_the_account_or_the_item_begins(self):
        self.add((CARD, "2027-06-26", 5), (SAVING, "2027-06-26", 5))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE items SET active_from='2027-04-10' WHERE id=?", (CARD,))
        await self.page()
        self.assertEqual(self.column(CARD)["unset"][:3], ["2027-04", "2027-05", "2027-07"])
        await self.send("unused", item="3", account="1")
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("DELETE FROM last_edit")
            db.execute("UPDATE accounts SET active_from='2027-04-10', opening_on='2027-04-10' WHERE id=1")
        await self.page()
        self.assertEqual(self.column(SAVING)["unset"][:3], ["2027-04", "2027-05", "2027-07"])
        await self.send("unused", item="5", account="1")
        self.assertEqual((self.column(CARD)["unset"], self.column(SAVING)["unset"]), ([], []))

    async def test_a_month_not_used_stays_beside_a_payment_moved_there(self):
        """1 May 2027 moves to 30 April, the day that the row of the month that is not used has."""
        self.add((RENT, "2026-12-28", 5))
        await self.page()
        await self.send("unused", item="2", account="1", month="2027-04")
        await self.rule(RENT, 1, 100, weekend="previous", since="2027-05")
        self.assertEqual(self.column(RENT)["unset"], ["2027-01", "2027-02", "2027-03"])
        self.assertEqual(self.cells(RENT)["2027-05"], [("2027-04-30", 100)])

    async def test_stop_decides_the_empty_months_after_it(self):
        self.add(*((CARD, f"{m}-26", 50) for m in self.span("2026-04", "2028-10", "2027-03", "2027-11")))
        await self.page()
        self.assertEqual(self.column(CARD)["unset"], ["2027-03", "2027-11", "2028-11", "2028-12"])
        fields = dict(item="3", account="1", since="2027-09")
        told = await self.send("check", then="stop", **fields)
        self.assertEqual(told["lines"][:2], ["13か月分の予定がなくなります。", "金額が未定の 3か月は、使わない月（－）になります。"])
        await self.send("stop", **fields)
        self.assertEqual(self.column(CARD)["unset"], ["2027-03"])  # Before the stop nothing changes.
        await self.send("undo")
        self.assertEqual(self.column(CARD)["unset"], ["2027-03", "2027-11", "2028-11", "2028-12"])
        await self.send("stop", item="3", account="1", since="2028-11")  # Only empty months.
        self.assertEqual(self.column(CARD)["unset"], ["2027-03", "2027-11"])
        await self.send("plan", item_id="3", account_id="1", kind="expense", day="2028-12-26", yen="7")
        self.assertEqual(self.column(CARD)["unset"], ["2027-03", "2027-11"])

    async def test_months_before_the_rule_still_wait(self):
        self.add(*((CARD, f"{m}-26", 50) for m in self.span("2027-01", "2028-12", "2027-03")))
        await self.page()
        await self.rule(CARD, 26, 100, since="2027-09")
        self.assertEqual(self.column(CARD)["unset"], ["2026-12", "2027-03"])
        await self.send("irregular", item="3", account="1")
        self.assertEqual(self.column(CARD)["unset"], ["2026-12", "2027-03"])
        await self.rule(RENT, 10, 100, since="2027-04")  # New from April: nothing was there before.
        self.assertEqual(self.column(RENT)["unset"], [])
        await self.send("stop", item="2", account="1", since="2028-01")
        self.assertEqual(self.column(RENT)["unset"], [])

    async def test_an_account_without_a_balance_yet(self):
        self.months(CARD, 26, 5, years=(2027,))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE accounts SET opening_on=NULL, opening_yen=NULL")
        await self.page()
        self.assertEqual(self.column(CARD)["unset"], ["2026-12", *self.span("2028-01", "2028-12")])

    async def test_payments_moved_into_the_next_month_are_adopted(self):
        """The 30th moved to the next weekday: 1 February, 1 March and 30 March 2027 are three months."""
        from planner.loading import Recurrence
        from planner.recurrences import occurrences
        rule = Recurrence(SAVING, 1, date(2027, 1, 1), None, "monthly", date(2000, 1, 30), "anchor", "next", 700, 0)
        self.add(*((SAVING, str(on), 700) for _, on in occurrences(rule, date(2028, 12, 31))))
        self.months(RENT, 10, 100)
        rows, plan = [row[:9] for row in self.rows()], self.plan()
        adopt(self.db, TODAY)
        self.assertEqual(self.plan(), plan)
        await self.page()
        self.assertEqual(self.column(RENT)["rule"]["yen"], "100")
        self.assertEqual(self.column(SAVING)["rule"]["yen"], "700")
        self.assertEqual(len(self.rows()), len(rows))

    async def test_rows_of_an_ended_rule_count_for_their_month(self):
        self.months(RENT, 10, 70)
        adopt(self.db, TODAY)
        await self.page()
        for month, action in (("2027-08", "plan"), ("2027-09", "exclude")):
            row = self.column(RENT)["months"][month][0]
            await self.send(action, id=row["id"], **({"day": "2027-08-10", "yen": "777"} if action == "plan" else {}))
        await self.send("stop", item="2", account="1", since="2026-12")
        told = await self.rule(RENT, 10, 100)
        self.assertIn("2か月（2027年8・9月）", " ".join(told["lines"]))
        cells = self.cells(RENT)
        self.assertEqual(cells["2027-08"], [("2027-08-10", 777)])
        self.assertFalse(cells.get("2027-09"))
        self.assertEqual(cells["2027-10"], [("2027-10-10", 100)])

    async def test_a_settled_row_of_an_ended_rule_counts_for_its_month(self):
        self.months(RENT, 10, 70)
        self.add((RENT, "2026-12-10", 70))
        with closing(__import__("sqlite3").connect(self.db)) as db, db:
            db.execute("UPDATE flows SET actual_state='confirmed', actual_on=forecast_on, actual_yen=70 "
                       "WHERE forecast_on='2026-12-10'")
        await self.page()
        await self.rule(RENT, 10, 80)
        await self.send("irregular", item="2", account="1")
        await self.rule(RENT, 30, 90)
        self.assertEqual(self.cells(RENT)["2026-12"], [("2026-12-10", 70)])

    async def test_a_row_before_the_first_month_stays(self):
        """1 May 2027 moves to 30 April, where another payment already is."""
        self.add((RENT, "2027-04-30", 555))
        await self.page()
        await self.rule(RENT, 1, 100, weekend="previous", since="2027-05")
        cells = self.cells(RENT)
        self.assertEqual(cells["2027-04"], [("2027-04-30", 555)])
        self.assertEqual(cells["2027-05"], [("2027-04-30", 100)])

    def span(self, first, last, *without):
        a, b = (int(name[:4]) * 12 + int(name[5:]) - 1 for name in (first, last))
        return [name for n in range(a, b + 1) if (name := f"{n // 12}-{n % 12 + 1:02}") not in without]

    async def test_the_undo_says_no_other_number_than_the_check(self):
        self.months(RENT, 10, 100)
        adopt(self.db, TODAY)
        await self.page()
        await self.rule(RENT, 10, 200)
        self.assertEqual(self.state["undo"], "毎月の金額の変更")

    async def test_stop_from_the_first_month(self):
        for day, weekend in ((1, "none"), (31, "none"), (1, "previous")):
            with self.subTest(day=day, weekend=weekend):
                await self.page()
                item = {(1, "none"): RENT, (31, "none"): CARD}.get((day, weekend), 1)
                await self.rule(item, day, 100, weekend=weekend, since="2027-05")
                before = self.cells(item)
                await self.send("stop", item=str(item), account="1", since="2027-05")
                self.assertFalse(any(self.cells(item).values()))
                await self.send("rule", item=str(item), account="1", day=str(day), yen="100", weekend=weekend,
                                since="again")
                self.assertEqual(self.cells(item), before)

    async def test_stop_and_start_again_after_amounts_for_each_month(self):
        self.months(RENT, 10, 100)
        adopt(self.db, TODAY)
        await self.page()
        row = self.column(RENT)["months"]["2027-02"][0]
        await self.send("plan", id=row["id"], day="2027-02-10", yen="999")
        await self.send("irregular", item="2", account="1")
        told = await self.send("check", then="stop", item="2", account="1", since="2027-01")
        self.assertIn("月ごとに変更した 1か月", " ".join(told["lines"]))
        await self.send("stop", item="2", account="1", since="2027-01")
        self.assertFalse(any(self.cells(RENT).values()))
        told = await self.rule(RENT, 10, 100, since="2027-01")
        self.assertIn("24か月分が変わります", " ".join(told["lines"]))
        self.assertEqual({v[0][1] for v in self.cells(RENT).values() if v}, {100})
        self.assertEqual(sum(map(len, self.cells(RENT).values())), 24)

    async def test_irregular_keeps_every_amount(self):
        self.months(RENT, 10, 70000)
        adopt(self.db, TODAY)
        await self.page()
        cells, plan = self.cells(RENT), self.plan()
        await self.send("irregular", item="2", account="1")
        self.assertEqual((self.cells(RENT), self.plan()), (cells, plan))
        self.assertIsNone(self.column(RENT)["rule"])
        await self.rule(RENT, 11, 5)  # And into one rule again, without a second row in any month.
        self.assertEqual({len(v) for v in self.cells(RENT).values()}, {1})
        self.assertEqual({v[0][1] for v in self.cells(RENT).values()}, {5})

    async def test_two_in_one_month_are_not_guessed(self):
        self.months(RENT, 10, 70000)
        self.add((RENT, "2027-08-20", 1))
        adopt(self.db, TODAY)
        await self.page()
        self.assertIsNone(self.column(RENT)["rule"])
        self.assertIn("2027年8月は2件以上あるので変えません", str(await self.rule(RENT)))
        await self.rule(RENT, yen=80000, align="1")
        self.assertEqual(self.cells(RENT)["2027-08"], [("2027-08-10", 70000), ("2027-08-20", 1)])
        await self.send("from", 422, **self.future("2027-08"))
        self.assertEqual(len(self.cells(RENT)["2027-08"]), 2)

    async def test_wrong_input(self):
        await self.page()
        rows = self.rows()
        for yen in ("", "0", "-5", "1.5", "あ", "9" * 30):
            await self.rule(RENT, yen=yen, status=422)
            await self.send("plan", 422 if yen != "0" else 200, item_id="3", account_id="1", kind="expense",
                            day="2027-01-05", yen=yen)
        await self.send("undo")
        for day in ("", "0", "32", "-1", "1.0"):
            await self.rule(RENT, day=day, status=422)
        await self.rule(RENT, since="2026-11", status=422)
        await self.rule(RENT, since="2029-01", status=422)
        await self.rule(99, status=422)
        await self.send("rule", 422, item="2", account="9", day="1", yen="1", weekend="none", since="2027-01")
        await self.send("nothing", 422)
        self.assertEqual(self.rows(), rows)

    async def test_old_page_and_repeat(self):
        await self.page()
        fields = dict(snapshot=self.state["snapshot"], key=uuid4().hex, action="rule", item="2", account="1",
                      day="10", yen="70000", weekend="none", since="2027-01")
        async with self.client() as client:
            self.assertEqual((await client.post("/edit/items", json=fields)).status_code, 200)
            rows = self.rows()
            self.assertEqual((await client.post("/edit/items", json=fields)).status_code, 200)  # The same request.
            self.assertEqual((await client.post("/edit/items", json=fields | {"key": uuid4().hex})).status_code, 409)
        self.assertEqual(self.rows(), rows)

    async def test_new_item(self):
        await self.page()
        await self.send("item", name="架空の保険", kind="expense")
        added = self.state["columns"][-1]
        self.assertEqual((added["name"], added["account"]), ("架空の保険", ""))
        await self.rule(added["item"], 5, 1200, since="2027-04")
        self.assertEqual(min(self.cells(added["item"])), "2027-04")
        self.assertEqual(self.column(added["item"])["account"], "1")
        await self.send("item", 422, name=" ", kind="expense")

    async def test_registered_rules_are_kept(self):
        """Stored rules include yearly entries and two for the same item."""
        with open_database(self.db, today=TODAY) as db, db:
            for item, cadence, day in ((SAVING, "yearly", "2020-03-31"), (RENT, "monthly", "2020-01-05"),
                                       (RENT, "monthly", "2020-01-20")):
                db.execute("""INSERT INTO recurrences(item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,amount_yen)
                              VALUES (?,1,'2026-12-01',?,?,'anchor','none',900)""", (item, cadence, day))
        await self.page()
        self.assertEqual(self.column(SAVING)["rule"]["text"], "3月31日")
        self.assertEqual(self.column(RENT)["rules"], 2)
        self.assertIn("2つ以上", await self.rule(RENT, status=422))
        await self.send("rule", item="5", account="1", day="30", yen="950", weekend="none")
        self.assertEqual(self.cells(SAVING), {"2027-03": [("2027-03-30", 950)], "2028-03": [("2028-03-30", 950)]})
        async with self.client() as client:
            self.assertEqual((await client.get("/recurrences")).status_code, 200)


    def tables(self):
        with closing(__import__("sqlite3").connect(self.db)) as db:
            db.row_factory = __import__("sqlite3").Row
            return [[{k: r[k] for k in r.keys() if k != "version"}
                     for r in db.execute(f"SELECT * FROM {table} ORDER BY id")]
                    for table in ("flows", "recurrences", "items")]

    def future(self, month, yen=200, day="15", weekend="none", **extra):
        return dict(item="2", account="1", month=month, day=day, weekend=weekend, yen=str(yen), **extra)

    async def test_an_erased_item_comes_back_from_every_page(self):
        """項目ごと消した後も、どの画面の「元に戻す」からも、名前を見て戻せる。"""
        self.months(RENT, 10, 500)
        await self.page()
        await self.rule(RENT, align="1")
        await self.send("clear", item=str(RENT), account="1")
        await self.send("delete", item=str(RENT), account="1")
        async with self.client() as client:
            for page in ("/", "/daily", "/recurrences", "/settings"):
                with self.subTest(page=page):
                    link = unescape(re.search(r'href="(/edit/undo/[^"#]+)"', (await client.get(page)).text)[1])
                    answer = await client.get(link)
                    self.assertEqual(answer.status_code, 200)
                    self.assertIn("家賃", answer.text)
            action = unescape(re.search(r'action="(/edit/undo/[^"]+)"', answer.text)[1])
            fields = dict(re.findall(r'name="(snapshot|key|confirmed)" value="([^"]+)"', answer.text))
            self.assertEqual((await client.post(action, data=fields)).status_code, 303)
        await self.page()
        self.assertTrue(self.column(RENT))

    async def reversible(self, action, **fields):
        before = self.tables()
        await self.send(action, **fields)
        await self.send("undo")
        self.assertEqual(before, self.tables())
        await self.send(action, **fields)

    async def test_sections(self):
        from planner import horizon
        self.add((RENT, "2026-11-11", 7), (RENT, "2027-02-10", 100))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET actual_state='none', actual_on='2026-12-26', actual_yen=0 WHERE forecast_on='2027-02-10'")
        await self.page()
        await self.rule(RENT, 10, 100)
        before = self.rows()
        await self.reversible("from", **self.future("2027-04"))
        self.assertEqual(before[:4], self.rows()[:4])
        self.assertEqual(len(before), len(self.rows()))
        self.assertEqual(self.cells(RENT)["2027-04"], [("2027-04-15", 200)])
        for n in (6, 8, 8):
            await self.send("from", **self.future(f"2027-{n:02}", n))
        sections = self.column(RENT)["sections"]
        self.assertEqual(len(sections), 4)
        await self.rule(RENT, 9, 33, id=sections[1]["id"])
        self.assertEqual([s["yen"] for s in self.column(RENT)["sections"]], ["100", "33", "6", "8"])
        f = self.future("2027-05")
        self.assertIn("2027年8月からの 8円", str(await self.send("check", then="from", **f)))
        await self.reversible("from", **f)
        self.assertEqual(len(self.column(RENT)["sections"]), 3)
        await self.send("irregular", item="2", account="1")
        self.assertFalse(self.column(RENT)["rules"])
        await self.send("undo")
        await self.rule(CARD)
        await self.send("from", **(self.future("2027-07") | dict(item="3")))
        await self.send("stop", item="3", account="1", since="2027-03")
        horizon.extend(self.db, date(2027, 12, 28))
        self.assertEqual([r["forecast_yen"] for r in self.tables()[0]
                          if r["forecast_on"].startswith("2029") and r["visibility"] == "visible"], [200]*12)

    async def test_keep(self):
        self.add((RENT, "2027-03-10", 7))
        await self.page()
        await self.send("stop", item="2", account="1", since="2028-09")
        f = self.future("2027-01")
        told = await self.send("check", then="from", **f)
        self.assertIn("2028年9月", str(told))
        await self.reversible("from", **f)
        self.assertEqual(self.cells(RENT)["2027-02"][0][1], 200)
        row = self.column(RENT)["months"]["2027-03"][0]
        self.assertTrue(row["edited"])
        await self.send("again", id=row["id"])
        self.assertEqual(self.cells(RENT)["2027-03"][0][1], 200)
        await self.send("undo")
        await self.send("exclude", id=self.column(RENT)["months"]["2027-04"][0]["id"])
        self.assertEqual((await self.send("check", then="from", **f))["kept"], 2)
        await self.reversible("from", align="1", **f)
        self.assertEqual(self.cells(RENT)["2028-12"], [("2028-12-15", 200)])

    async def test_crossings(self):
        await self.page()
        await self.rule(RENT, 31, 1, weekend="next")
        for day, weekend, month in [("1","previous","2027-03"), ("2","previous","2027-05"),
                                    ("end","next","2027-07"), ("30","next","2027-11"),
                                    ("31","next","2028-02"), ("29","previous","2028-02")]:
            await self.reversible("from", **self.future(month, 2, day, weekend))
            for m in self.span("2027-01", "2028-11"):
                self.assertEqual(len(self.cells(RENT)[m]), 1)
        self.assertEqual(self.cells(RENT)["2028-02"], [("2028-02-29", 2)])

    async def test_warning(self):
        self.add((RENT, "2027-02-01", 2000000), (RENT, "2027-02-02", 2))
        await self.page()
        before = self.tables()
        for f in [self.future("2027-02"), self.future("2026-12")]:
            await self.send("from", 422, **f)
        preview = await self.send("check", then="from", **self.future("2027-01", align="1"))
        self.assertIn("2027年2月は2件以上あるので変えません", str(preview))
        f = self.future("2027-01", 1100000)
        told = await self.send("check", then="from", **f)
        self.assertIn("17日", str(told))
        self.assertIn("-100,000円", str(told))
        self.assertEqual(before, self.tables())
        stale = self.state["snapshot"]
        await self.send("from", **f)
        await self.send("from", 409, snapshot=stale, **f)

    async def test_open_month_and_boundary(self):
        self.add((RENT, "2026-12-27", 5))
        await self.page()
        await self.send("from", 422, **self.future("2026-12", day="31"))
        await self.rule(RENT, 10, 10, since="2027-05")
        f = self.future("2027-03", day="end", weekend="next")
        await self.reversible("from", **f)
        self.assertEqual(self.column(RENT)["rule"]["start"], "2027-03")
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 200)])
        await self.send("from", **self.future("2027-06"))
        await self.rule(RENT, 20, 50, since="again", status=422)
        await self.send("exclude", id=self.column(RENT)["months"]["2027-07"][0]["id"])
        await self.reversible("from", **self.future("2027-07", 77))
        self.assertEqual(self.cells(RENT)["2027-07"], [("2027-07-15", 77)])

    async def test_december_in_january(self):
        from planner import horizon
        await self.page()
        await self.rule(RENT, 10, 100)
        await self.reversible("from", **self.future("2028-12", day="end", weekend="next"))
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 200)])
        horizon.extend(self.db, date(2027, 12, 28))
        paid = [r for r in self.tables()[0] if r["forecast_on"] == "2029-01-04"]
        self.assertEqual([r["occurrence_key"] for r in paid], ["2028-12"])

    async def test_a_payment_moved_over_the_end_of_the_plan_is_never_lost(self):
        """12月31日が休みで1月1日に動く払い。続けて変えても、年を追加しても、12月分がちょうど1件ある。"""
        from planner import horizon
        for name, steps in {
            "毎月の変更": [("rule", dict(day="end", weekend="next", yen="101"))],
            "続けて2回変更": [("rule", dict(day="end", weekend="next", yen="101")), ("rule", dict(day="end", weekend="next", yen="102"))],
            "途中から": [("from", dict(month="2028-12", day="end", weekend="next", yen="103")),
                       ("rule", dict(day="end", weekend="next", yen="104", last=True))],
            "戻す": [("rule", dict(day="end", weekend="next", yen="101")), ("rule", dict(day="10", weekend="none", yen="105"))],
        }.items():
            with self.subTest(name):
                self.setUp()
                await self.page()
                await self.rule(RENT, 10, 100, since="2027-01")
                for action, fields in steps:
                    if fields.pop("last", False):
                        fields["id"] = self.column(RENT)["sections"][-1]["id"]
                    await self.reversible(action, item="2", account="1", **fields)
                    self.assertEqual(len(self.cells(RENT)["2028-12"]), 1, fields)
                horizon.extend(self.db, date(2027, 12, 28))
                paid = [r for r in self.tables()[0] if r["item_id"] == RENT and r["visibility"] == "visible"]
                self.assertEqual(sorted(r["occurrence_key"] for r in paid),
                                 [f"{y}-{m:02}" for y in range(2027, 2031) for m in range(1, 13)])
                self.assertEqual({r["forecast_yen"] for r in paid if r["occurrence_key"] == "2028-12"}, {int(fields["yen"])})

    async def test_a_payment_moved_over_a_month_stays_in_its_month_without_the_rule(self):
        from planner import horizon
        await self.page()
        await self.rule(RENT, 10, 100, since="2027-01")
        await self.send("from", **self.future("2027-01", 100, "end", "next"))
        await self.reversible("irregular", item="2", account="1")
        for month in self.span("2027-01", "2028-12"):
            self.assertEqual(len(self.cells(RENT)[month]), 1, month)
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 100)])
        await self.rule(RENT, 15, 100, since="2027-01")
        horizon.extend(self.db, date(2027, 12, 28))
        paid = [r["occurrence_key"] for r in self.tables()[0] if r["visibility"] == "visible"]
        self.assertEqual(sorted(paid), [f"{y}-{m:02}" for y in range(2027, 2031) for m in range(1, 13)])

    async def test_the_end_of_an_item_is_told_when_it_is_taken_away(self):
        await self.page()
        await self.rule(RENT, 10, 100, since="2027-01")
        await self.send("stop", item="2", account="1", since="2027-07")
        told = await self.send("check", then="from", **self.future("2027-04"))
        self.assertIn("2027年7月から後は使わない月なので、変えません", str(told))
        told = await self.send("check", then="from", align="1", **self.future("2027-04"))
        self.assertIn("2027年7月から後の使わない月にも、予定が入ります", str(told))

    async def test_months_outside_the_period_of_the_item_are_told(self):
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE items SET active_to='2028-05-15' WHERE id=2")
        await self.page()
        await self.rule(RENT, 10, 100, since="2027-01")
        told = await self.send("check", then="from", **self.future("2028-03", 200, "end"))
        self.assertIn("期間の外になる 1か月（2028年5月）は、今のまま残します", str(told))
        await self.send("from", **self.future("2028-03", 200, "end"))
        self.assertEqual(self.cells(RENT)["2028-05"], [("2028-05-10", 100)])

    async def test_a_payment_lost_by_an_earlier_version_comes_back(self):
        from planner import horizon
        await self.page()
        await self.rule(RENT, "end", 100, weekend="next", since="2027-01")
        with open_database(self.db, today=TODAY) as db, db:  # A retired December occurrence.
            db.execute("UPDATE flows SET visibility='retired', forecast_on='2028-12-10' WHERE occurrence_key='2028-12'")
        horizon.extend(self.db, date(2027, 12, 28))
        await self.page()
        self.assertNotIn("2028-12", self.cells(RENT))
        await self.rule(RENT, "end", 110, weekend="next")
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 110)])

    async def blocked(self, **fields):
        result = await self.send("check", then="delete", **fields)
        self.assertIn(result["blocked"], await self.send("delete", 422, **fields))
        return result["blocked"]

    async def test_idle_end(self):
        from planner.web_master import review_edit
        from planner.store import save_operation
        self.add((RENT, "2026-12-10", 100), (RENT, str(TODAY), 50))
        await self.page()
        fields = dict(item="2", account="1")
        await self.send("unused", **fields)
        before, past = self.plan(), self.cells(RENT)
        lines = (await self.send("check", then="delete", **fields))["lines"]
        self.assertIn("もう使っていません", lines[0])
        self.assertIn("1件はまだ済み", "".join(lines))
        await self.reversible("delete", **fields)
        self.assertEqual(self.column(RENT)["state"], "ended")
        self.assertEqual((self.plan(), self.cells(RENT)), (before, past))
        for end, state in [("", "open"), ("2027-03-31", "open"), (str(TODAY), "ended")]:
            data = load_planner_data(self.db, today=TODAY)
            review = review_edit(data, TODAY, "item", RENT, dict(name="家賃", active_to=end))
            self.assertFalse(review.blockers)
            save_operation("row-item", [review.change], path=self.db, today=TODAY)
            await self.page()
            self.assertEqual(self.column(RENT)["state"], state)
            self.assertEqual((self.plan(), self.cells(RENT)), (before, past))

    async def test_last_year_and_zero(self):
        self.add((RENT, "2028-12-10", 123), (CARD, "2027-01-02", 0))
        await self.page()
        fields = dict(item="2", account="1")
        self.assertIn("2028年12月", await self.blocked(**fields))
        await self.reversible("clear", **fields)
        await self.reversible("delete", **fields)
        await self.reversible("delete", item="3", account="1")

    def test_months_in_a_row_are_one_span(self):
        from planner.web_items import _spans_text
        self.assertEqual(_spans_text({"2027-11", "2027-12", "2028-01", "2028-03"}), "2027年11月〜2028年1月、2028年3月")

    async def test_zero_and_unset_with_history(self):
        for yen in (None, 0):
            self.setUp()
            self.add((RENT, str(TODAY), 100))
            if yen is not None:
                self.add((RENT, "2027-02-01", yen))
            await self.page()
            before = self.plan()
            await self.reversible("delete", item="2", account="1")
            self.assertEqual(self.column(RENT)["state"], "ended")
            self.assertEqual(self.plan(), before)

    async def test_delete_column(self):
        await self.page()
        await self.reversible("delete", item="4", account="")
        await self.rule(RENT)
        fields = dict(item="2", account="1")
        await self.send("exclude", id=self.column(RENT)["months"]["2027-02"][0]["id"])
        await self.send("stop", since="2028-01", **fields)
        await self.blocked(**fields)
        await self.send("clear", **fields)
        old = self.state["snapshot"]
        told = await self.send("check", then="delete", **fields)
        self.assertIn("完全に削除", "".join(told["lines"]))
        await self.reversible("delete", **fields)
        await self.send("delete", 409, snapshot=old, **fields)
        flows, rules, items = self.tables()
        self.assertFalse(flows or rules or any(r["id"] == RENT for r in items))
        async with self.client() as client:
            for url in ("/", "/table", "/settings", "/history"):
                self.assertEqual((await client.get(url)).status_code, 200, url)

    async def test_delete_records(self):
        from planner import horizon
        self.add((RENT, "2026-12-10", 100))
        await self.page()
        balance = self.plan()[TODAY]
        await self.rule(RENT)
        await self.send("from", **self.future("2028-01"))
        for action, month in (("exclude", "2027-03"), ("plan", "2028-04")):
            await self.send(action, id=self.column(RENT)["months"][month][0]["id"], day=month+"-15", yen="777")
        fields = dict(item="2", account="1")
        self.assertIn("2028年", await self.blocked(**fields))
        await self.reversible("clear", **fields)
        self.assertEqual(self.column(RENT)["state"], "idle")
        await self.reversible("delete", **fields)
        self.assertEqual(self.column(RENT)["state"], "ended")
        self.assertEqual(balance, self.plan()[TODAY])
        horizon.extend(self.db, date(2027, 12, 28))
        await self.page()
        self.assertFalse(self.cells(RENT, "2027-01"))
        self.assertEqual(self.column(RENT)["state"], "ended")

    async def test_deleting_an_income_tells_the_days_below_zero(self):
        for since in ("", "2026-12"):
            self.setUp()
            self.add((RENT, "2027-02-10", 1500000), *([(SALARY, "2026-12-25", 1)] if since else []))
            await self.page()
            await self.rule(SALARY, 25, 600000, since="2027-01")
            told = (await self.send("check", then="clear", item="1", account="1"))["lines"]
            self.assertIn("架空甲で新しく0円を下回る日は", told[-2])
            self.assertIn("最初は2027年2月10日", told[-2])
            self.assertIn("元に戻す", told[-1])

    async def test_delete_shared(self):
        from planner.scenarios import save_scenario, ScenarioChange
        self.add((RENT, "2027-01-10", 100))
        await self.page()
        await self.rule(RENT, account="2")
        save_scenario(self.db, "架空試算", [ScenarioChange("stop", TODAY, item_id=RENT)], today=TODAY)
        await self.page()
        await self.blocked(item="2", account="1")
        await self.reversible("clear", item="2", account="1")
        await self.reversible("delete", item="2", account="1")
        self.assertEqual(self.column(RENT)["account"], "2")
        await self.send("clear", item="2", account="2")
        self.assertIn("架空試算", await self.send("delete", 422, item="2", account="2"))

    async def test_a_list_keeps_an_item_that_another_account_uses(self):
        """The end belongs to the item: it goes from the list when every account is done with it, and not before."""
        self.add((RENT, "2026-12-10", 100))
        await self.page()
        await self.send("unused", item="2", account="1")
        await self.rule(RENT, account="2", yen=700)
        first = lambda: next(c for c in self.state["columns"] if (c["item"], c["account"]) == ("2", "1"))
        self.assertEqual(first()["state"], "idle")
        told = await self.send("check", then="delete", item="2", account="1")
        self.assertTrue(told["shared"])
        self.assertFalse(told["cleanup"])
        self.assertIn("架空乙", await self.send("delete", 422, item="2", account="1"))
        await self.send("clear", item="2", account="2")
        before = self.plan()
        await self.reversible("delete", item="2", account="2")  # Without a record: this account only.
        self.assertEqual(first()["state"], "idle")
        await self.reversible("delete", item="2", account="1")
        self.assertEqual(first()["state"], "ended")
        self.assertEqual(self.plan(), before)

    async def test_an_end_that_was_set_for_another_reason_hides_nothing_in_use(self):
        """Settings can end items. What still has an amount, a rule or an open month stays in sight."""
        from planner.db import DatabaseError
        self.add((RENT, "2026-12-10", 100))
        def end(on):
            with open_database(self.db, today=TODAY) as db, db:
                db.execute("DELETE FROM last_edit")
                db.execute("UPDATE items SET active_to=? WHERE id=2", (on,))
        states, before = {}, self.plan()
        for on in (None, "2027-06-30", str(TODAY), "2026-12-15"):
            end(on)
            await self.page()
            states[on] = self.column(RENT)["state"]
            self.assertEqual(self.plan(), before)
            self.assertTrue(self.cells(RENT)["2026-12"])
        self.assertEqual(states, {None: "open", "2027-06-30": "open", str(TODAY): "ended", "2026-12-15": "ended"})
        end("2027-06-30")
        await self.page()
        await self.send("unused", item="2", account="1")
        self.assertEqual(self.column(RENT)["state"], "idle")  # Not yet over: it stays in the list.
        await self.rule(RENT, 10, 300)
        self.assertEqual(self.column(RENT)["state"], "open")
        self.assertEqual(sorted(m for m, c in self.cells(RENT).items() if (m+"-10", 300) in c), self.span("2027-01", "2027-06"))
        with self.assertRaises(DatabaseError):  # An amount after the end cannot be there at all, let alone be hidden.
            end(str(TODAY))
            self.plan()

    async def test_delete_card(self):
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE items SET category='card', card_code='fiction' WHERE id=3")
            db.execute("""INSERT INTO subscriptions
                (name,purpose,amount_yen,renewal_anchor,cadence,usage_frequency,card_item_id,active_from)
                VALUES ('架空','','50','2027-01-10','monthly','',3,'2026-12-01')""")
        await self.page()
        self.assertIn("サブスク", await self.send("check", 422, then="delete", item="3", account=""))

        self.add((CARD, "2027-01-10", 100), (CARD, "2027-02-10", 100))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET account_id=2 WHERE id=2")
            db.execute("""INSERT INTO subscription_billing (subscription_id,renewal_on,flow_id,amount_yen)
                          VALUES (1,'2027-01-10',1,50)""")
        await self.page()
        self.assertIn("サブスク", await self.send("delete", 422, item="3", account="1"))
        self.assertIn("サブスク", await self.send("clear", 422, item="3", account="1"))
        from planner.scenarios import save_scenario, ScenarioChange
        save_scenario(self.db, "行の試算", [ScenarioChange("stop", TODAY, flow_id=2)], today=TODAY)
        await self.page()
        before = self.tables()
        self.assertIn("行の試算", await self.send("check", 422, then="delete", item="3", account="2"))
        self.assertEqual(before, self.tables())

    async def test_delete_unset(self):
        self.add((RENT, "2026-12-10", 100), (RENT, "2027-01-10", 100), (RENT, "2027-04-10", 100))
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET actual_state='none', actual_on='2026-12-26', actual_yen=0 WHERE id=2")
        await self.page()
        fields = dict(item="2", account="1")
        await self.send("unused", month="2027-03", **fields)
        before = self.tables()[0][:2]
        told = await self.send("check", then="clear", **fields)
        self.assertEqual(told["records"], 2)
        self.assertIn("まだ済み", "".join(told["lines"]))
        await self.reversible("clear", **fields)
        self.assertEqual(self.tables()[0][:2], before)
        self.assertEqual(self.column(RENT)["state"], "idle")

    def note(self, **ids):
        """Give a row a reason, and more, by its number: _2="理由" or _2=("理由", "visibility='excluded'")."""
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("DELETE FROM last_edit")
            for id_, value in ids.items():
                memo, more = value if isinstance(value, tuple) else (value, "")
                db.execute(f"UPDATE flows SET memo=?{more and ', ' + more} WHERE id=?", (memo, id_[1:]))

    def paid(self, id_, on, yen):
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET actual_state='confirmed', actual_on=?, actual_yen=? WHERE id=?", (on, yen, id_))

    async def test_a_deletion_tells_every_row_and_reason_that_goes(self):
        for record in (True, False):
            self.setUp()
            self.add((RENT, "2027-01-10", 0), (RENT, "2027-02-10", 500), (RENT, "2027-03-10", 0), (RENT, "2027-04-10", 0),
                     *([(RENT, "2026-12-10", 200)] if record else []))
            self.note(_1="架空の理由一", _2=("架空の理由二", "visibility='excluded'"), _4="架空の理由三")
            await self.page()
            fields = dict(item="2", account="1")
            told = await self.send("check", then="delete", **fields)
            self.assertEqual(told["rows"], ["2027年1月：0円　理由：架空の理由一", "2027年2月：なし（元の金額 500円）　理由：架空の理由二",
                                            "2027年3月：0円", "2027年4月：0円　理由：架空の理由三"])
            self.assertIn("残高は変わりません", "".join(told["lines"]))
            before = self.plan()
            await self.reversible("delete", **fields)  # The reasons are among what "undo" has to bring back.
            self.assertEqual(self.plan(), before)

    async def test_a_deletion_tells_what_goes_from_another_account(self):
        self.add((RENT, "2026-12-10", 200), (RENT, "2026-12-11", 300))
        self.note(_2=("", "account_id=2"))
        await self.page()
        for account in "12":
            await self.send("unused", item="2", account=account)
        self.note(_30="架空の理由")
        await self.page()
        rows = (await self.send("check", then="delete", item="2", account="1"))["rows"]
        self.assertEqual(rows[0], "2027年1月〜2028年12月：なし × 24件")
        self.assertTrue(all(row.startswith("架空乙　") for row in rows[1:]))
        self.assertEqual(sum("理由：架空の理由" in row for row in rows), 1)

    async def test_a_deletion_leaves_no_reason_out_however_many(self):
        self.months(RENT, 10, 0)
        self.add((RENT, "2026-12-10", 200))
        self.note(**{f"_{n}": f"架空の理由{n}。" for n in range(1, 20)})
        await self.page()
        rows = (await self.send("check", then="delete", item="2", account="1"))["rows"]
        for n in range(1, 20):
            self.assertEqual(sum(f"架空の理由{n}。" in row for row in rows), 1)
        self.assertEqual(rows[-1], "2028年8月〜2028年12月：0円 × 5件")

    async def test_clearing_tells_every_amount_and_their_sum(self):
        self.add((RENT, "2026-12-10", 100))
        await self.page()
        await self.rule(RENT, 10, 70000, since="2027-01")
        await self.send("plan", id=self.column(RENT)["months"]["2027-03"][0]["id"], day="2027-03-15", yen="12345")
        await self.send("exclude", id=self.column(RENT)["months"]["2027-05"][0]["id"], day="2027-05-10")
        self.add((RENT, "2027-06-20", 999))
        self.note()
        await self.page()
        told = await self.send("check", then="clear", item="2", account="1")
        self.assertEqual(told["rows"][:4], ["2027年1月〜2027年2月：70,000円 × 2件", "2027年3月：12,345円", "2027年4月：70,000円",
                                            "2027年6月：70,000円"])
        self.assertIn("2027年6月：999円", told["rows"])
        listed = 0
        for row in told["rows"]:
            yen, times = re.search(r"：([0-9,]+)円(?: × ([0-9]+)件)?", row).groups()
            listed += int(yen.replace(",", "")) * int(times or 1)
        ahead = sum(int(row["yen"]) for rows in self.column(RENT)["months"].values() for row in rows
                    if not row["off"] and row["day"] > str(TODAY))
        self.assertEqual(listed, ahead)
        self.assertIn(f"合計 {ahead:,}円", "".join(told["lines"]))
        await self.reversible("clear", item="2", account="1")

    async def test_an_item_paid_ahead_can_be_deleted(self):
        """The day of the plan can come after the day it was paid. The end of the item waits for the last of them."""
        from planner import horizon
        fields = dict(item="2", account="1")
        for days, end in ((["2027-01-02"], "2027-01-02"), (["2027-01-02", "2027-03-31", "2026-12-31"], "2027-03-31")):
            self.setUp()
            self.add((RENT, "2026-12-10", 200), *((RENT, day, 500) for day in days), (RENT, "2027-02-10", 0),
                     (RENT, "2027-06-10", 700))
            self.paid(1, "2026-12-10", 200)
            for id_ in range(2, 2 + len(days)):
                self.paid(id_, "2026-12-26", 450)
            await self.page()
            await self.blocked(**fields)  # An amount is still planned after the last that was paid.
            await self.reversible("clear", **fields)
            before, settled = self.plan(), [row for row in self.tables()[0] if row["actual_on"]]
            await self.reversible("delete", **fields)
            self.assertEqual(self.tables()[2][RENT - 1]["active_to"], end)
            self.assertEqual([row for row in self.tables()[0] if row["actual_on"]], settled)
            self.assertEqual(self.plan(), before)
            column = self.column(RENT)
            self.assertEqual((column["state"], column["unset"]), ("ended", []))
            horizon.extend(self.db, date(2027, 7, 1))
            await self.page()
            self.assertEqual((self.column(RENT)["state"], self.column(RENT)["unset"]), ("ended", []))
            self.assertFalse(any(row["visibility"] == "visible" and row["forecast_on"] > end for row in self.tables()[0]
                                 if row["item_id"] == RENT))

    async def test_an_amount_after_the_years_that_are_shown_keeps_the_item_in_sight(self):
        self.add((RENT, "2029-03-01", 500), (RENT, "2029-02-10", 100))
        self.paid(1, "2026-12-26", 500)
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE items SET active_to='2029-03-01' WHERE id=2")
        await self.page()
        self.assertEqual(self.state["last"], "2028-12")
        await self.send("unused", item="2", account="1")
        self.assertEqual(self.column(RENT)["state"], "open")
        await self.blocked(item="2", account="1")

    async def test_an_item_is_in_use_whatever_years_are_shown(self):
        from planner import years
        for record in (True, False):
            self.setUp()
            self.add((RENT, "2028-06-10", 700), *([(RENT, "2026-12-10", 200)] if record else []))
            await self.page()
            await self.send("unused", item="2", account="1")
            for shown in (1, 2):
                years.write(self.db, years=shown)
                await self.page()
                self.assertEqual(self.state["last"], f"{2026 + shown}-12")
                self.assertEqual((self.column(RENT)["state"], self.column(RENT)["unset"]), ("open", []))
            years.write(self.db, years=1)
            await self.page()
            await self.reversible("clear", item="2", account="1")
            self.assertEqual(self.column(RENT)["state"], "idle")

    async def test_two_rows_of_one_month_are_told_apart(self):
        self.add(*((RENT, day, 100) for day in ("2027-01-05", "2027-01-20", "2027-02-05", "2027-03-05")))
        await self.page()
        told = await self.send("check", then="clear", item="2", account="1")
        self.assertEqual(told["rows"], ["2027年1月：100円 × 2件", "2027年2月〜2027年3月：100円 × 2件"])

    async def test_an_item_paid_ahead_stays_while_another_account_uses_it(self):
        self.add((RENT, "2027-01-02", 500), (RENT, "2027-05-10", 700))
        self.note(_2=("", "account_id=2"))
        self.paid(1, "2026-12-26", 500)
        await self.page()
        await self.send("unused", item="2", account="1")
        self.assertTrue((await self.send("check", then="delete", item="2", account="1"))["shared"])
        self.assertIn("架空乙", await self.send("delete", 422, item="2", account="1"))

    async def test_random_sections(self):
        import random
        self.add((RENT, "2026-12-10", 100))
        await self.page()
        await self.rule(RENT, 15, 1, since="2027-01")
        months = self.span("2027-01", "2028-12")
        model = dict.fromkeys(months, 1)
        special = {}
        from planner import web_table, web_items
        for n in range(2, 182):
            if (n - 2) % 6 == 0:
                rng = random.Random((n - 2) // 6)
            m = rng.choice(months)
            action = rng.choice(["from", "plan", "exclude", "stop", "rule", "undo", "clear"])
            if (n - 2) % 6 == 0:
                action, m = "from", months[0]
            elif not model.get(m) or (action == "undo" and not self.state["undo"]):
                action = "from"
            old = model.copy(), special.copy()
            fields = dict(item="2", account="1")
            if action == "from":
                fields = self.future(m, n, align="1")
                for k in months:
                    if k >= m:
                        model[k] = n
                        special.pop(k, None)
            elif action in ("plan", "exclude"):
                fields = dict(id=self.column(RENT)["months"][m][0]["id"])
                if action == "plan":
                    fields.update(day=m+"-15", yen=str(n))
                model[m] = special[m] = n if action == "plan" else None
            elif action in ("stop", "clear"):
                if action == "clear":
                    m = months[0]
                fields.update(since=m)
                for k in months:
                    if k >= m and action == "clear":
                        special.pop(k, None)
                    if k >= m and k not in special:
                        model[k] = None
            elif action == "rule":
                s = rng.choice(self.column(RENT)["sections"])
                fields.update(id=s["id"], day="15", weekend="none", yen=str(n))
                for k in months:
                    if s["start"] <= k <= (s["end"] or "9999") and k not in special:
                        model[k] = n
            else:
                model, special = previous
            previous = old
            payload = dict(action=action, key=uuid4().hex, snapshot=self.state["snapshot"], **fields)
            data = load_planner_data(self.db, today=TODAY)
            if action in ("plan", "exclude", "undo"):
                web_table.update(payload, data, TODAY, self.db, TODAY, None)
                self.state = web_items.view(self.db, TODAY)
            else:
                self.state = web_items.update(payload, data, TODAY, self.db, TODAY, None)
            cells = self.cells(RENT)
            self.assertEqual({k: [v for _, v in cells.get(k, [])] for k in months},
                             {k: [v] if v else [] for k, v in model.items()}, (n, action))

    async def test_each_date(self):
        await self.page()
        fields = dict(item="2", account="1", weekend="next", day="end")
        await self.send("each", **fields)
        col = self.column(RENT)
        self.assertEqual((col["rules"], col["months"]), (0, {}))
        self.assertEqual(col["suggestions"]["2026-12"], "2027-01-04")
        from planner.recurrences import payments
        data = load_planner_data(self.db, today=TODAY)
        self.assertFalse(payments(data, next(iter(data.recurrences.values()))[0]))
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-01-04", yen="500", each_month="2026-12")
        self.assertEqual(self.cells(RENT), {"2026-12": [("2027-01-04", 500)]})
        await self.send("each", **dict(fields, day=""))
        self.assertFalse(self.column(RENT)["each"])

    async def test_weekend_dates(self):
        from datetime import timedelta
        days = []
        for year in (2027, 2028):
            for m in range(1, 13):
                on = date(year, m, 1)
                days.append(str(on + timedelta(days=7 - on.weekday() if on.weekday() >= 5 else 0)))
        self.add(*[(RENT, d, 100) for d in days])
        adopt(self.db, TODAY)
        await self.page()
        self.assertEqual(self.column(RENT)["rule"]["weekend"], "next")
        self.assertEqual([v[0][0] for v in self.cells(RENT).values()], days)

    async def test_an_old_income_on_the_first_goes_on(self):
        """The first of January is moved out of the plan by the new days, but that does not end the item."""
        from datetime import timedelta
        from planner import horizon
        from planner.loading import whole
        from planner.recurrences import discrepancies, row_month
        days = []
        for year in (2027, 2028):
            for month in range(1, 13):
                on = date(year, month, 1)
                days.append(str(on - timedelta(days=max(0, on.weekday() - 4))))
        self.add(*((SALARY, day, 900) for day in days))
        adopt(self.db, TODAY)
        await self.page()
        rule = self.column(SALARY)["rule"]
        self.assertEqual((rule["day"], rule["weekend"], rule["end"]), ("1", "previous", ""))
        self.assertEqual([r[0] for v in self.cells(SALARY).values() for r in v], days)

        def paid():
            """What is paid for each month, and the balance at the end of 2029."""
            data = whole(load_planner_data(self.db, today=TODAY))
            self.assertFalse(discrepancies(data, date(2028, 12, 31), {(SALARY, 1)}))
            plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY, display_start=TODAY,
                             plan_end=date(2029, 12, 31))
            rows = sorted((row_month(data, r), r.forecast_yen) for r in data.flows if r.visibility == "visible")
            return rows, plan.cells[date(2029, 12, 31)][1].balance.yen

        months = [(f"{y}-{m:02}", 900) for y in (2027, 2028, 2029) for m in range(1, 13)]
        self.assertEqual(paid(), (months[:24], 1000000 + 24 * 900))
        group, = (await self.send("check", then="adjust"))["groups"]
        self.assertEqual(group["way"], "前の営業日")
        await self.send("adjust")
        self.assertEqual(paid(), (months[:24], 1000000 + 24 * 900))
        self.assertEqual(self.cells(SALARY)["2028-01"], [("2027-12-30", 900)])
        horizon.extend(self.db, date(2027, 1, 4))  # Adds 2029: its January is paid in December 2028.
        self.assertEqual(paid(), (months, 1000000 + 36 * 900))

    async def test_adjust_all(self):
        self.add((RENT, "2026-12-31", 100), (RENT, "2027-01-31", 100),
                 (CARD, "2027-01-01", 200), (SALARY, "2027-01-01", 300),
                 (BONUS, "2026-12-25", 1000),
                 (CARD, "2027-02-02", 210), (SALARY, "2027-02-02", 310))
        await self.page()
        before = self.rows()
        preview = await self.send("check", then="adjust")
        self.assertEqual((preview["count"], preview["skipped"]), (4, []))  # The month is kept, so a day may leave it.
        self.assertIn("2026年12月31日（木） → 2027年1月4日（月）", str(preview))
        self.assertEqual(before, self.rows())
        copies = list(self.root.glob("backups/*.sqlite"))
        old = self.state["snapshot"]
        await self.send("adjust")
        self.assertGreater(len(list(self.root.glob("backups/*.sqlite"))), len(copies))
        self.assertEqual(self.cells(RENT)["2026-12"], [("2027-01-04", 100)])
        self.assertEqual(self.cells(CARD)["2027-01"], [("2027-01-04", 200)])
        self.assertEqual(self.cells(SALARY)["2027-01"], [("2026-12-30", 300)])
        await self.send("adjust", 409, snapshot=old)
        await self.send("undo")
        self.assertEqual([r[:-2] + r[-1:] for r in self.rows()], [r[:-2] + r[-1:] for r in before])  # Undo advances row versions.
        self.assertFalse(load_planner_data(self.db, today=TODAY).recurrences)

    async def test_adjust_also_offers_rules_that_keep_the_day(self):
        """Existing rules can keep the day. The user can leave out an item where that is meant."""
        await self.page()
        await self.rule(RENT, "31", 700, weekend="none", since="2027-01")
        await self.rule(CARD, "31", 50, weekend="none", since="2027-01")
        await self.rule(SALARY, "1", 9000, weekend="none", since="2027-02")
        before, kept = self.rows(), self.cells(CARD)
        told = await self.send("check", then="adjust")
        self.assertEqual([(g["title"], g["way"]) for g in told["groups"]],
                         [("給与（架空甲）", "前の営業日"), ("家賃（架空甲）", "後の営業日"), ("カード1（架空甲）", "後の営業日")])
        self.assertEqual(told["count"], sum(len(g["days"]) for g in told["groups"]))
        chosen = ",".join(g["id"] for g in told["groups"] if not g["title"].startswith("カード1"))
        part = await self.send("check", then="adjust", items=chosen)
        self.assertEqual([g["title"] for g in part["groups"]], [g["title"] for g in told["groups"]])
        self.assertEqual(part["count"], sum(len(g["days"]) for g in told["groups"][:2]))
        self.assertEqual(self.rows(), before)
        await self.send("adjust", items=chosen)
        self.assertEqual((self.column(RENT)["rule"]["weekend"], self.column(SALARY)["rule"]["weekend"],
                          self.column(CARD)["rule"]["weekend"]), ("next", "previous", "none"))
        self.assertEqual(self.cells(CARD), kept)
        self.assertEqual(self.cells(RENT)["2027-12"], [("2028-01-04", 700)])
        self.assertEqual(self.cells(SALARY)["2027-05"], [("2027-04-30", 9000)])
        from planner.recurrences import discrepancies
        self.assertFalse(discrepancies(load_planner_data(self.db, today=TODAY), TODAY, {(1, 1), (2, 1), (3, 1)}))
        self.assertEqual([g["title"] for g in (await self.send("check", then="adjust"))["groups"]], ["カード1（架空甲）"])
        await self.send("undo")
        self.assertEqual([r[:-2] + r[-1:] for r in self.rows()], [r[:-2] + r[-1:] for r in before])
        await self.send("adjust", 422, items="")

    async def test_adjust_keeps_the_months_without_a_rule(self):
        """It needed a rule to stay in its month before. Now the row says its month, and the next year goes on the same."""
        from planner import horizon
        self.add(*((CARD, str(date(y + m // 12, m % 12 + 1, 1) - date.resolution), 700) for y in (2027, 2028) for m in range(1, 13)))
        await self.page()
        group, = (await self.send("check", then="adjust"))["groups"]
        self.assertEqual(group["notes"], [])
        await self.send("adjust")
        self.assertIsNone(self.column(CARD)["rule"])
        months = self.span("2027-01", "2028-12")
        self.assertEqual([len(self.cells(CARD)[m]) for m in months], [1] * 24)
        self.assertEqual(self.cells(CARD)["2028-12"], [("2029-01-04", 700)])
        horizon.extend(self.db, date(2028, 1, 4))
        await self.page()
        paid = [(r["month"], r["forecast_on"]) for r in self.tables()[0] if r["item_id"] == CARD and "2028-11" < r["month"] < "2030"]
        self.assertEqual([m for m, _ in paid], ["2028-12", *self.span("2029-01", "2029-12")])
        self.assertEqual((paid[0][1], paid[3][1], paid[-1][1]), ("2029-01-04", "2029-04-02", "2030-01-04"))

    async def test_adjust_names_the_way_of_the_rule(self):
        await self.page()
        await self.rule(SALARY, "1", 500, weekend="next", since="2027-01")
        with open_database(self.db, today=TODAY) as db, db:  # As before the update: only weekends were avoided.
            db.execute("UPDATE flows SET forecast_on='2027-01-01' WHERE occurrence_key='2027-01'")
            db.execute("DELETE FROM last_edit")
        await self.page()
        group, = (await self.send("check", then="adjust"))["groups"]
        self.assertEqual((group["way"], group["days"], group["notes"]),
                         ("後の営業日", ["2027年1月1日（金） → 2027年1月4日（月）"], []))
        await self.send("adjust")
        self.assertEqual(self.column(SALARY)["rule"]["weekend"], "next")

    async def test_adjust_names_both_ways_of_one_item(self):
        await self.page()
        await self.rule(RENT, "31", 500, weekend="previous", since="2027-01")
        await self.send("from", item="2", account="1", month="2027-06", day="31", yen="600", weekend="none")
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET forecast_on='2027-01-31' WHERE occurrence_key='2027-01'")
            db.execute("DELETE FROM last_edit")
        await self.page()
        group, = (await self.send("check", then="adjust"))["groups"]
        self.assertEqual(group["way"], "前の営業日・後の営業日")
        self.assertIn("2027年1月31日（日） → 2027年1月29日（金）（前の営業日）", group["days"])
        self.assertIn("2027年7月31日（土） → 2027年8月2日（月）（後の営業日）", group["days"])
        self.assertEqual(len(group["notes"]), 1)

    async def test_adjust_warning(self):
        self.add((RENT, "2027-01-05", 1200000))
        await self.page()
        self.assertEqual((await self.send("check", then="adjust"))["count"], 0)
        await self.rule(RENT, "11", 1200000, weekend="previous", since="2027-01")
        with open_database(self.db, today=TODAY) as db, db:
            db.execute("UPDATE flows SET forecast_on='2027-01-11' WHERE occurrence_key='2027-01'")
            db.execute("UPDATE flows SET forecast_on='2027-02-11',forecast_edited=1 WHERE occurrence_key='2027-02'")
        result = await self.send("check", then="adjust")
        self.assertEqual(result["count"], 1)
        self.assertIn("架空甲", result["lines"][0])
        self.assertIn("-200,000円", result["lines"][0])
        await self.send("adjust")
        self.assertEqual(self.cells(RENT)["2027-02"], [("2027-02-11", 1200000)])

    async def test_business_help(self):
        await self.page()
        script = (Path(__file__).parents[2] / "planner/static/items.js").read_text(encoding="utf-8")
        self.assertIn("休みの日＝土日・祝日・12/31〜1/3", script)
        self.assertNotIn("平日", script)

    async def test_each_then_regular(self):
        await self.page()
        await self.send("each", item="2", account="1", day="end", weekend="next")
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-01-04",
                        yen="500", each_month="2026-12")
        await self.send("from", item="2", account="1", month="2027-01", day="end", weekend="next", yen="400")
        from planner.recurrences import discrepancies
        data = load_planner_data(self.db, today=TODAY)
        self.assertFalse(discrepancies(data, TODAY, {(2, 1)}))
        self.assertEqual(self.cells(RENT)["2026-12"], [("2027-01-04", 500)])

    async def test_from_a_month_on_for_an_item_that_was_never_used(self):
        for base in (False, True):
            self.setUp()
            await self.page()
            if base:
                await self.send("each", item="2", account="1", day="10", weekend="next")
            await self.send("from", item="2", account="1", month="2027-02", day="10", weekend="none", yen="400")
            self.assertEqual([*self.cells(RENT)], [f"{y}-{m:02}" for y in (2027, 2028) for m in range(1, 13)][1:])
            self.assertIsNone(self.column(RENT)["rule"]["end"] or None)

    async def test_one_off_notice(self):
        await self.page()
        result = await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-01-01", yen="500")
        self.assertIn("休みの日", result["notice"])
        self.assertEqual(self.cells(RENT)["2027-01"], [("2027-01-01", 500)])

    async def test_each_last_and_stop(self):
        await self.page()
        await self.send("each", item="2", account="1", day="end", weekend="next")
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2029-01-04",
                        yen="500", each_month="2028-12")
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 500)])
        await self.send("stop", item="2", account="1", since="2028-12")
        self.assertFalse(self.cells(RENT).get("2028-12"))
        await self.send("undo")
        self.assertEqual(self.cells(RENT)["2028-12"], [("2029-01-04", 500)])

    async def test_adjust_requires_backup(self):
        from unittest.mock import patch
        from planner.db import DatabaseError
        self.add((RENT, "2027-01-01", 300), (RENT, "2027-02-02", 310))
        await self.page()
        before = self.rows()
        with patch("planner.web_items.make_backup", side_effect=DatabaseError()) as backup:
            preview = await self.send("check", then="adjust")
            self.assertEqual(preview["count"], 1)
            backup.assert_not_called()
            await self.send("adjust", 422)
            backup.assert_called_once()
        self.assertEqual(before, self.rows())

    async def test_adjust_keeps_one_off_and_edited_each(self):
        await self.page()
        await self.send("each", item="2", account="1", day="1", weekend="next")
        await self.send("plan", item_id="2", account_id="1", kind="expense", day="2027-01-05",
                        yen="500", each_month="2027-01")
        await self.send("plan", item_id="3", account_id="1", kind="expense", day="2027-01-01", yen="50")
        self.assertEqual((await self.send("check", then="adjust"))["count"], 0)

    async def test_align_without_changes(self):
        await self.page()
        await self.rule(RENT, since="2027-01")
        fields = dict(item="2", account="1", day="10", weekend="none", yen="70000", align="1")
        self.assertIn("変わる所はありません", str(await self.send("check", then="rule", **fields)))
        self.assertEqual(await self.send("rule", 422, **fields), "変更がありません。")


if __name__ == "__main__":
    unittest.main()
