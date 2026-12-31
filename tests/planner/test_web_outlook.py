"""The first page answers when, where, and how much money runs short."""

from datetime import date, timedelta
from html import unescape
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from planner.seed import seed_database
from planner.web import create_app
from planner.web_outlook import shortage_runs
from tests.planner.test_web_edit import hidden_fields


TODAY = date(2026, 11, 24)
BASE_URL = "http://127.0.0.1:8896"


class OutlookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.number = 0

    def client(self, today=TODAY):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.db, today=today)), base_url=BASE_URL)

    def populate(self, accounts, flows=(), *, route=False, plan_end="2027-03"):
        """accounts: (name, opening, floor, planning); flows: (kind, account, day, yen)."""
        self.number += 1
        self.db = self.root / f"fictional{self.number}.sqlite"
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE settings SET plan_end_month = ?, round_unit_yen = 1", (plan_end,))
            for index, (name, opening, floor, planning) in enumerate(accounts):
                db.execute("""INSERT INTO accounts (code, name, active_from, planning, floor_yen, opening_on, opening_yen)
                              VALUES (?, ?, '2026-11-01', ?, ?, ?, ?)""",
                           (f"a{index}", name, planning, floor, None if opening is None else "2026-11-01", opening))
            db.executemany("INSERT INTO items (code, name, kind, active_from) VALUES (?, ?, ?, '2026-11-01')",
                           [("in", "入金", "income"), ("out", "出金", "expense")])
            db.executemany(
                "INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen) VALUES (?, ?, ?, ?, ?)",
                [(kind, 1 if kind == "income" else 2, account, day, yen) for kind, account, day, yen in flows])
            set_months(db)
            if route:
                db.execute("""INSERT INTO transfer_routes (from_account_id, to_account_id, priority, lead_days, enabled)
                              VALUES (1, 2, 1, 1, 1)""")

    async def page(self, url="/", **kwargs):
        before = self.db.read_bytes()
        async with self.client(**kwargs) as client:
            response = await client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db.read_bytes(), before)
        return response.text

    @staticmethod
    def text(html):
        return re.sub(r"\s+", "", unescape(re.sub(r"<[^>]+>", "", html)))

    def answer(self, html):
        return self.text(re.search(r'<section id="answer".*?</section>', html, re.S).group())

    async def test_no_shortage(self):
        self.populate([("口座甲", 100, 0, 1)])
        html = await self.page()
        self.assertEqual(self.answer(html), "計画末（2027年3月）まで不足はありません")
        for hidden in ("移動で手当てする案", "不足の一覧", "今日やること", "動きを見る"):
            self.assertNotIn(hidden, html)
        self.assertIn('aria-current="page">見通し', html)

    async def test_today_comes_before_the_next_shortage(self):
        self.populate([("口座甲", 100, 150, 1), ("口座乙", 100, 0, 1)], [("expense", 2, "2027-01-05", 130)])
        html = await self.page()
        answer = self.answer(html)
        self.assertTrue(answer.startswith("今日すでに不足：口座甲が50円不足次の不足：2027年1月5日（火）、口座乙が30円不足"), answer)
        self.assertIn("/daily?month=2026-11&amp;days=moving#day-2026-11-24", html)
        # A shortage that has already begun is not the same as none at all.
        self.populate([("口座甲", 100, 150, 1)])
        answer = self.answer(await self.page())
        self.assertNotIn("不足はありません", answer.replace("新しく始まる不足はありません", ""))

    async def test_every_account_short_on_the_same_day(self):
        self.populate([("口座甲", 100, 20, 1), ("口座乙", 50, 0, 1), ("口座丙", 10, 0, 1)],
                      [("expense", 1, "2026-12-10", 90), ("expense", 2, "2026-12-10", 70),
                       ("expense", 3, "2026-12-11", 70)])
        html = await self.page()
        self.assertIn("次の不足：12月10日（木）、口座甲が10円不足、口座乙が20円不足", self.answer(html))
        async with self.client() as client:
            link = unescape(re.search(r'href="(/daily\?[^"]+)">12月10日', html)[1])
            daily = await client.get(link)
        self.assertIn(f'id="{link.partition("#")[2]}"', daily.text)

    async def test_accounts_outside_the_plan_and_unknown_balances(self):
        self.populate([("口座甲", 100, 0, 1), ("口座外", 0, 0, 0)], [("expense", 2, "2026-12-10", 90)])
        answer = self.answer(await self.page())
        self.assertTrue(answer.startswith("金額が決まっている分では、計画末（2027年3月）まで不足はありません金額が未定の"), answer)
        self.assertTrue(answer.endswith("計画対象外のため、不足に数えていない口座：口座外"), answer)
        self.populate([("口座外", 0, 0, 0)], [("expense", 1, "2026-12-10", 90)])
        self.assertNotIn("不足はありません", self.answer(await self.page()))
        self.populate([("口座甲", 100, 0, 1), ("口座未", None, 0, 1)])
        answer = self.answer(await self.page())
        self.assertNotIn("不足はありません", answer)
        self.assertIn("調べきれない口座：口座未", answer)

    async def test_runs_match_the_calculation(self):
        self.populate([("口座甲", 100, 10, 1)],
                      [("expense", 1, "2026-12-10", 95), ("expense", 1, "2026-12-12", 20),
                       ("income", 1, "2026-12-15", 100), ("expense", 1, "2027-03-31", 80)])
        data = load_planner_data(self.db, today=TODAY)
        plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=TODAY, plan_end=data.plan_end)
        runs = shortage_runs(data, plan, TODAY)
        self.assertEqual([(run["start"], run["end"], run["first_yen"], run["worst_yen"], run["worst_on"])
                          for run in runs],
                         [(date(2026, 12, 10), date(2026, 12, 14), 5, 25, date(2026, 12, 12)),
                          (date(2027, 3, 31), date(2027, 3, 31), 5, 5, date(2027, 3, 31))])
        days = {run["start"] + timedelta(days=n) for run in runs for n in range((run["end"] - run["start"]).days + 1)}
        self.assertEqual(days, set(plan.below_floor[1]))
        self.assertIn("2026-12-10～2026-12-1425円不足2026-12-12", self.text(await self.page()))

    async def test_more_than_five_runs_are_folded(self):
        flows = [flow for month in range(1, 4) for day in ("05", "15") for flow in (
            ("expense", 1, f"2027-0{month}-{day}", 10), ("income", 1, f"2027-0{month}-{int(day) + 1:02}", 10))]
        self.populate([("口座甲", 0, 0, 1)], flows)
        html = await self.page()
        self.assertIn("不足の一覧（6件）", html)
        folded = html.split("<summary>残りの1件</summary>", 1)[1].split("</details>", 1)[0]
        self.assertEqual(folded.count("<tr>"), 2)

    async def test_lowest_balance_in_a_period(self):
        self.populate([("口座甲", 100, 0, 1), ("口座乙", 100, 0, 1), ("口座外", 7, 0, 0)],
                      [("expense", 1, "2026-12-31", 60), ("income", 1, "2027-01-02", 60),
                       ("expense", 2, "2027-01-02", 90)])

        async def lowest(start, end):
            html = await self.page(f"/?from={start}&to={end}")
            section = html.split('<section id="lowest"', 1)[1]
            return [tuple(self.text(cell) for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S))
                    for row in re.findall(r"<tr.*?</tr>", section, re.S)[1:]]

        self.assertEqual(await lowest("2026-12-30", "2027-01-02"),
                         [("口座甲", "40", "2026-12-31"), ("口座乙", "10", "2027-01-02"),
                          ("口座外", "7", "2026-12-30"), ("生活資金合計", "110", "2027-01-02")])
        # Both ends count, and leaving one out changes the result.
        self.assertEqual((await lowest("2026-12-30", "2026-12-30"))[0], ("口座甲", "100", "2026-12-30"))
        self.assertEqual((await lowest("2026-12-30", "2026-12-31"))[0], ("口座甲", "40", "2026-12-31"))
        self.assertEqual((await lowest("2027-01-01", "2027-01-01"))[3], ("生活資金合計", "140", "2027-01-01"))
        self.assertEqual((await lowest("2026-11-01", "2027-03-31"))[1], ("口座乙", "10", "2027-01-02"))

        for query, message in (("from=2027-01-02&to=2027-01-01", "開始日が終了日より後です"),
                               ("from=2026-10-31&to=2027-01-01", "2026-11-01 から 2027-03-31 まで"),
                               ("from=2026-12-01&to=2027-04-01", "2026-11-01 から 2027-03-31 まで"),
                               ("from=&to=2027-01-01", "両方とも日付"), ("from=2026-02-30&to=2027-01-01", "両方とも日付"),
                               ("to=2027-01-01", "両方とも日付")):
            with self.subTest(query=query):
                html = await self.page("/?" + query)
                self.assertIn(message, html)
                self.assertNotIn("<th scope=\"col\">最低残高</th>", html)
                self.assertIn("生活資金合計", html)

    async def test_balances_and_pending_rows_open_the_existing_forms(self):
        self.populate([("口座甲", 100, 150, 1), ("口座外", 7, 0, 0)], [("expense", 1, "2026-11-20", 30)])
        html = await self.page()
        today = self.text(html.split('id="today-heading"', 1)[1].split("</section>", 1)[0])
        self.assertIn("口座甲70下限割れ残高合わせ口座外計画対象外7残高合わせ生活資金合計70", today)
        self.assertIn("確定待ち1件", self.text(html))
        async with self.client() as client:
            for label, expected in (("残高合わせ", "口座甲"), ("まとめて確定", "出金")):
                link = unescape(re.search(rf'<a class="action" href="([^"]+)"[^>]*>{label}</a>', html)[1])
                self.assertTrue(link.endswith("?view=forecast"), link)
                form = await client.get(link)
                self.assertEqual(form.status_code, 200)
                self.assertIn(expected, form.text)
                self.assertRegex(form.text, r'<a href="/">一覧へ戻る</a>')

    async def test_save_returns_to_the_outlook(self):
        self.populate([("口座甲", 100, 0, 1)], [("expense", 1, "2026-11-20", 30)])
        path = "/edit/bulk?span=6&view=forecast"
        async with self.client() as client:
            form = hidden_fields(await client.get(path))
            origin = {"Origin": BASE_URL}
            preview = await client.post(path, data=form | {"op": "bulk", "selected": ["1:1"]}, headers=origin)
            saved = await client.post(path, data=hidden_fields(preview) | {"step": "save"}, headers=origin)
            self.assertEqual(saved.status_code, 303)
            self.assertTrue(saved.headers["location"].startswith("/?span=6"), saved.headers["location"])
            page = await client.get(saved.headers["location"])
            self.assertEqual(page.status_code, 200)
            self.assertIn('aria-current="page">見通し', page.text)
            self.assertNotIn("確定待ち", page.text)

    async def test_chart_starts_with_the_total(self):
        self.populate([("口座甲", 100, 0, 1), ("口座乙", 50, 0, 1), ("口座外", 7, 0, 0)])
        html = await self.page()
        chart = html.split('id="chart"', 1)[1].split("</section>", 1)[0]
        self.assertIn("生活資金合計の日末残高（2026-11-24 ～ 2027-02-24）", chart)
        self.assertIn(">150円</text>", chart)
        self.assertNotIn("floor-line", chart)
        self.assertNotIn("hx-get", chart)
        link = unescape(re.search(r'href="([^"]+)"[^>]*>口座乙</a>', chart)[1])
        self.assertEqual(link, "/?account=2#chart")
        self.assertIn("口座乙の日末残高", await self.page(link))

    async def test_empty_database_offers_manual_start(self):
        self.populate([])
        html = await self.page()
        self.assertIn('<a href="/settings">設定で口座と項目を登録する</a>', html)
        for hidden in ("今日の残高", "期間の最低残高", "残高の推移グラフ", "不足はありません"):
            self.assertNotIn(hidden, html)

    async def test_after_the_plan_ends(self):
        self.populate([("口座甲", 100, 0, 1)], plan_end="2026-12")
        html = await self.page(today=date(2027, 1, 5))
        self.assertIn("計画末を過ぎています", self.answer(html))
        self.assertNotIn("不足はありません", html)

    async def test_addresses(self):
        self.populate([("口座甲", 100, 0, 1)])
        async with self.client() as client:
            for query in ("from=2026-12-01&from=2026-12-02&to=2026-12-03", "other=1", "view=overview", "account=99"):
                self.assertEqual((await client.get("/?" + query)).status_code, 400, query)
            for path in ("/daily", "/overview"):
                self.assertEqual((await client.get(path + "?from=2026-12-01")).status_code, 400)

    async def test_two_hundred_rows_over_three_years(self):
        flows = [("income" if n % 3 else "expense", n % 5 + 1, str(date(2026, 11, 2) + timedelta(days=n * 3)), 1000 + n)
                 for n in range(200)]
        self.populate([(f"口座{n}", 3000, 0, 1) for n in range(5)], flows, route=True, plan_end="2029-10")
        async with self.client() as client:
            started = perf_counter()
            response = await client.get("/?span=all")
            elapsed = perf_counter() - started
        self.assertEqual(response.status_code, 200)
        print(f"見通し 口座5・200行・3年 {elapsed:.3f} 秒")
        self.assertLessEqual(elapsed, 1.0)

    async def test_seeded_page_keeps_the_period_out_of_edits(self):
        self.db = self.root / "seeded.sqlite"
        seed_database(self.db, today=TODAY)
        html = await self.page("/?from=2026-12-01&to=2026-12-31&span=6")
        links = [unescape(link) for link in re.findall(r'(?:href|action)="(/edit/[^"]+)"', html)]
        self.assertTrue(links)
        for link in links:
            self.assertTrue(link.endswith("?span=6&view=forecast"), link)
        self.assertIn('name="span" value="6"', html.split('id="lowest"', 1)[1])


if __name__ == "__main__":
    unittest.main()
