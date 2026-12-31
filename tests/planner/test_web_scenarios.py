"""The pages save conditions, show both results, and refuse what is stale or invalid."""

from contextlib import closing
from datetime import date
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import httpx

from tests.planner.flow_fixture import set_months
from planner.db import open_database
from planner.web import create_app


TODAY = date(2026, 12, 20)
BASE = "http://127.0.0.1:8896"
ORIGIN = {"Origin": BASE}


class ScenarioPageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "架空.sqlite"
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE settings SET plan_end_month = '2027-12'")
            db.executemany("""INSERT INTO accounts (code, name, active_from, planning, opening_on, opening_yen)
                              VALUES (?, ?, '2026-12-01', ?, '2026-12-01', 100000)""",
                           [("a", "<架空甲>", 1), ("b", "架空外", 0)])
            db.execute("INSERT INTO items (code, name, kind, active_from) VALUES ('p', '給与', 'income', '2026-12-01')")
            db.execute("INSERT INTO items (code, name, kind, active_from) VALUES ('r', '家賃', 'expense', '2026-12-01')")
            db.executemany(
                "INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen) VALUES (?, ?, 1, ?, ?)",
                [row for month in range(1, 13) for row in (("income", 1, f"2027-{month:02}-25", 200_000),
                                                           ("expense", 2, f"2027-{month:02}-27", 150_000))])
            set_months(db)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.db, today=TODAY)), base_url=BASE))
        created = await self.post("new", name="転職した場合")
        self.assertEqual((created.status_code, created.headers["location"]), (303, "/scenarios/1"))

    async def post(self, target, **form):
        return await self.client.post(f"/edit/scenario/{target}", data=form, headers=ORIGIN)

    def count(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT count(*) FROM scenario_changes").fetchone()[0]

    async def test_new_job_is_compared_with_the_plan(self):
        for path in ("/", "/daily"):
            self.assertIn('href="/scenarios"', (await self.client.get(path)).text)
        saved = await self.post(1, version="1", action="job", item="1", start="2027-01-01", label="新しい給与",
                                yen="250,000", new_start="2027-05-31", account="1")
        self.assertEqual(saved.status_code, 303)
        page = (await self.client.get("/scenarios/1")).text
        self.assertIn("2027-01-27 &lt;架空甲&gt; 50,000円不足", page)
        self.assertIn("（12件）", page)
        self.assertIn("生活資金合計に入れていない口座：架空外", page)
        self.assertNotIn("<架空甲>", page)
        # 12 * 200,000 stops and 8 * 250,000 starts.
        self.assertIn("-400,000", page)
        self.assertIn("転職した場合", (await self.client.get("/scenarios")).text)
        self.assertIn("試算の保存", (await self.client.get("/history")).text)

    async def test_each_condition_and_removal(self):
        await self.post(1, version="1", action="amount", item="1", mode="down", yen="10000", start="2027-04-01", end="")
        await self.post(1, version="2", action="add", label="旅行", flow_kind="expense", yen="30000", cadence="once",
                        start="2027-08-01", end="", account="1")
        await self.post(1, version="3", action="stop", item="2", start="2026-12-01", end="2026-12-31")
        page = (await self.client.get("/scenarios/1")).text
        for text in ("「給与」を 10,000円減らす", "支出「旅行」を追加：30,000円・1回だけ", "当たる予定がありません"):
            self.assertIn(text, page)
        self.assertEqual((await self.post(1, version="4", action="remove", index="0")).status_code, 303)
        self.assertEqual(self.count(), 2)
        self.assertEqual((await self.post(1, version="5", action="rename", name="別名")).status_code, 303)
        self.assertIn("<h1>別名</h1>", (await self.client.get("/scenarios/1")).text)

    async def test_refusals_keep_the_input(self):
        good = dict(version="1", action="amount", item="1", mode="down", yen="1", start="2027-04-01", end="")
        for change, message in (({"yen": "300000"}, "0円より小さく"), ({"yen": "x"}, "整数"), ({"item": "9"}, "項目"),
                                ({"start": "2027-02-30"}, "開始日"), ({"end": "2027-03-01"}, "終了日"),
                                ({"action": "remove", "index": "0"}, "選び直して")):
            with self.subTest(change=change):
                answer = await self.post(1, **good | change)
                self.assertEqual(answer.status_code, 422)
                self.assertIn(message, answer.text)
        kept = await self.post(1, **good | {"yen": "300000"})
        self.assertIn('value="300000"', kept.text)
        self.assertEqual((await self.post(1, **good | {"version": "9"})).status_code, 409)
        self.assertEqual((await self.post(7, **good)).status_code, 404)
        self.assertEqual((await self.client.get("/scenarios/7")).status_code, 404)
        self.assertEqual((await self.client.post("/edit/scenario/1", data=good)).status_code, 403)
        self.assertEqual((await self.post("new", name=" ")).status_code, 422)
        self.assertEqual(self.count(), 0)

    async def test_delete_needs_confirmation(self):
        asked = await self.post(1, version="1", action="delete")
        self.assertIn("削除しますか", asked.text)
        token = re.search(r'name="token" value="([0-9a-f]+)"', asked.text)[1]
        self.assertEqual((await self.post(1, version="1", action="delete", token="0" * 64)).status_code, 403)
        self.assertEqual((await self.client.get("/scenarios/1")).status_code, 200)
        self.assertEqual((await self.post(1, version="1", action="delete", token=token)).status_code, 303)
        self.assertEqual((await self.client.get("/scenarios/1")).status_code, 404)


if __name__ == "__main__":
    unittest.main()
