"""Exercise account and item settings through ordinary and modal form requests."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

import httpx

from tests.planner.flow_fixture import set_months
from planner import calculate
from planner.db import open_database
from planner.loading import load_planner_data
from planner.web import create_app
from tests.planner.test_web import BASE_URL, TODAY
from tests.planner.test_web_edit import MODAL, ORIGIN, hidden_fields
from tests.planner.timing import quiet


class MasterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "fictional.sqlite"
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE settings SET plan_end_month = '2026-12', round_unit_yen = 1")
            db.executemany(
                """INSERT INTO accounts (code, name, active_from, planning, opening_on, opening_yen)
                   VALUES (?, ?, '2026-11-01', 1, '2026-11-01', ?)""",
                [("a", "元口座", 1000), ("b", "先口座", 100)],
            )
            db.executemany("INSERT INTO items (code, name, kind, active_from) VALUES (?, ?, ?, '2026-11-01')",
                           [("i", "架空収入", "income"), ("e", "架空支出", "expense")])
        self.app = create_app(self.db, today=TODAY)

    def client(self, day=TODAY):
        app = self.app if day == TODAY else create_app(self.db, today=day)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)

    def data(self, day=TODAY):
        return load_planner_data(self.db, today=day)

    def account_form(self, client, id_=1, **fields):
        return self.form(client, f"/edit/master/account/{id_}", self.account_values(id_, **fields))

    def account_values(self, id_, **fields):
        base = (dict(name="新規口座", active_from=str(TODAY), floor_yen="0", planning="1")
                if id_ == "new" else
                dict(name="元口座" if id_ == 1 else "先口座", active_from="2026-11-01", floor_yen="0",
                     planning="1", opening_on="2026-11-01", opening_yen="1000" if id_ == 1 else "100"))
        return base | fields

    async def form(self, client, path, fields, *, headers=None):
        response = await client.get(path, headers=headers)
        self.assertEqual(response.status_code, 200)
        return hidden_fields(response) | fields

    async def preview(self, client, path, fields, *, headers=None):
        response = await client.post(path, data=fields, headers=ORIGIN | (headers or {}))
        self.assertEqual(response.status_code, 200)
        payload = hidden_fields(response)
        self.assertIn("confirmed", payload)
        return response, payload | {"step": "save"}

    async def undo(self, client):
        path = f"/edit/undo/{self.data().revision}"
        payload = await self.form(client, path, {})
        response = await client.post(path, data=payload, headers=ORIGIN)
        self.assertEqual(response.status_code, 303)

    def add_flow(self, kind, account, on, yen, item, destination=None):
        with open_database(self.db, today=TODAY) as db:
            return db.execute(
                """INSERT INTO flows (kind, account_id, forecast_on, forecast_yen, item_id, to_account_id, month)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (kind, account, on, yen, item, destination, None if destination else str(on)[:7]),
            ).lastrowid

    async def test_start_from_empty_database(self):
        self.db = self.db.with_name("empty.sqlite")
        with open_database(self.db, today=TODAY):
            pass
        self.app = create_app(self.db, today=TODAY)
        async with self.client() as client:
            self.assertIn('href="/settings"', (await client.get("/table")).text)
            self.assertIn("口座を追加", (await client.get("/settings")).text)
            for path, values in (
                ("/edit/master/account/new", self.account_values("new", opening_on=str(TODAY), opening_yen="123000")),
                ("/edit/item", dict(op="item", name="架空給与", kind="income")),
            ):
                form = await self.form(client, path, values)
                _, payload = await self.preview(client, path, form)
                saved = await client.post(path, data=payload, headers=ORIGIN)
                self.assertEqual(saved.status_code, 303)
            self.assertIn("架空給与", (await client.get("/settings")).text)
            self.assertIn("123,000", (await client.get("/")).text)
            self.assertEqual((await client.get("/table")).status_code, 200)

    async def test_example_pages_and_transfer(self):
        from planner.seed import seed_database
        from planner.scenarios import apply, outcome, read_scenarios
        from planner.web_outlook import shortage_runs
        from datetime import timedelta

        self.db = self.db.with_name("example.sqlite")
        seed_database(self.db, today=TODAY)
        self.app = create_app(self.db, today=TODAY)
        async with self.client() as client:
            for path in ("/table", "/", "/items", "/settings", "/scenarios", "/subscriptions", "/overview", "/daily"):
                with self.subTest(path=path):
                    self.assertEqual((await client.get(path)).status_code, 200)
        data = self.data()
        runs = shortage_runs(data, outcome(data, TODAY)["plan"], TODAY + timedelta(days=1))
        self.assertEqual([(r["start"], r["end"]) for r in runs], [(TODAY + timedelta(days=90),) * 2])
        with open_database(self.db) as db:
            scenario, = read_scenarios(db)
        trial, counts = apply(data, scenario.changes, TODAY)
        self.assertEqual(counts, [1, 1])
        self.assertEqual(outcome(trial, TODAY)["short"], [])

    async def test_create_rename_undo_and_escaping(self):
        path = "/edit/master/account/new"
        async with self.client() as client:
            settings = await client.get("/settings")
            self.assertIn("口座を追加", settings.text)
            self.assertIn("期首", settings.text)
            duplicate = await self.account_form(client, "new", name="元口座")
            bad = await client.post(path, data=duplicate, headers=ORIGIN)
            self.assertEqual(bad.status_code, 422)
            self.assertIn("同じ名称", bad.text)
            draft = await self.account_form(client, "new", name="<架空>", floor_yen="-10")
            denied = await client.post(path, data=draft, headers={"Origin": "http://wrong.invalid"})
            self.assertEqual(denied.status_code, 403)
            response, payload = await self.preview(client, path, draft)
            self.assertIn("下限がマイナス", response.text)
            self.assertIn("&lt;架空&gt;", response.text)
            for _ in range(2):
                response = await client.post(path, data=payload, headers=ORIGIN)
                self.assertEqual(response.status_code, 303)
            self.assertEqual(len(self.data().accounts), 3)
            self.assertEqual(self.data().accounts[2].floor_yen, -10)
            rename = "/edit/master/account/1"
            post = await self.account_form(client, name="名称変更")
            saved = await client.post(rename, data=post, headers=ORIGIN | MODAL)
            self.assertEqual(saved.headers["X-Planner-Saved"], "true")
            self.assertIn("名称変更", saved.text)
            stale = await client.post(rename, data=post | {"name": "別の名称"}, headers=ORIGIN)
            self.assertEqual(stale.status_code, 409)
            await self.undo(client)
            self.assertEqual(self.data().account_names[1], "元口座")

    async def test_close_checks_both_legs_actual_and_forecast_adjustments_and_schedules(self):
        self.add_flow("transfer", 1, "2026-11-24", 25, None, 2)
        self.add_flow("expense", 2, "2026-11-28", 20, 2)
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE flows SET actual_state='confirmed', actual_on='2026-11-23', actual_yen=25 WHERE id=1")
            db.execute("INSERT INTO balance_adjustments (account_id,on_date,observed_yen,delta_yen) VALUES (2,'2026-11-24',125,0)")
            # A stored route must not stand in the way: no page can change it.
            db.execute("INSERT INTO transfer_routes (from_account_id,to_account_id,priority,lead_days,enabled) VALUES (1,2,1,1,1)")
            db.execute("""INSERT INTO recurrences (item_id,account_id,start_on,cadence,anchor_on,day_rule,weekend,amount_yen,payday)
                          VALUES (2,2,'2026-12-01','monthly','2026-12-01','month_end','none',50,0)""")
        path = "/edit/master/account/2"
        async with self.client() as client:
            draft = await self.account_form(client, 2, active_to="2026-11-23")
            blocked = await client.post(path, data=draft, headers=ORIGIN | MODAL)
            self.assertEqual(blocked.status_code, 422)
            for label in ("予測 2026-11-24", "実績 2026-11-23", "調整 2026-11-24", "定期 1", "計画末より後"):
                self.assertIn(label, blocked.text)
            self.assertNotIn('value="save"', blocked.text)
            lower = await self.account_form(client, 2, active_from="2026-11-24", opening_on="2026-11-24")
            blocked = await client.post(path, data=lower, headers=ORIGIN)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("実績 2026-11-23", blocked.text)

            # End the schedule, and move the future line before closure.
            with open_database(self.db, today=TODAY) as db:
                db.execute("UPDATE flows SET forecast_on='2026-11-25' WHERE id=2")
                db.execute("UPDATE recurrences SET end_on=start_on")
            draft = await self.account_form(client, 2, active_to="2026-11-26")
            preview, payload = await self.preview(client, path, draft)
            self.assertIn("終了日の日末残高 105円", preview.text)
            self.assertIn("/edit/transfer:2:1:2026-11-25:105", preview.text)
            self.assertIn("生活資金合計が変わる日", preview.text)
            result = await client.post(path, data=payload, headers=ORIGIN)
            self.assertEqual(result.status_code, 303)
            self.assertEqual(len(self.data().flows), 2)
            december = await client.get("/daily?month=2026-12")
            self.assertNotIn("先口座", december.text)
            november = await client.get("/daily?month=2026-11")
            self.assertIn("先口座", november.text)
        async with self.client(TODAY + timedelta(days=3)) as client:
            settings = await client.get("/settings")
            self.assertIn("終了 · 終了日の残高 105円", settings.text)
            overview = await client.get("/overview")
            graph = overview.text.split('id="minimum"', 1)[0]
            self.assertNotIn("先口座", graph)
            self.assertIn("先口座", overview.text.split('id="minimum"', 1)[1])

    async def test_opening_floor_and_planning_update_calculations_and_views(self):
        self.add_flow("expense", 2, "2026-11-28", 150, 2)
        with open_database(self.db, today=TODAY) as db:
            db.execute("INSERT INTO balance_adjustments (account_id,on_date,observed_yen,delta_yen) VALUES (1,'2026-11-24',1000,0)")
            db.execute("INSERT INTO transfer_routes (from_account_id,to_account_id,priority,lead_days,enabled) VALUES (1,2,1,1,1)")
        async with self.client() as client:
            path = "/edit/master/account/1"
            draft = await self.account_form(client, opening_yen="950")
            preview, payload = await self.preview(client, path, draft)
            self.assertIn("観測との差の変化", preview.text)
            self.assertIn("0円 → -50円", preview.text)
            self.assertIn("計算残高が変わる日", preview.text)
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            self.assertIn("再照合", (await client.get("/overview")).text)
            await self.undo(client)
            data = self.data()
            self.assertEqual(data.accounts[0].opening_yen, 1000)
            path = "/edit/master/account/2"
            preview, payload = await self.preview(client, path, await self.account_form(client, 2, floor_yen="20"))
            self.assertRegex(preview.text, r"下限割れの日数 \d+日 → [1-9]\d*日")
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            data = self.data()
            preview, payload = await self.preview(client, path, await self.account_form(client, 2, floor_yen="20", planning="0"))
            self.assertIn("生活資金合計が変わる日", preview.text)
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            data = self.data()
            plan = calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                             display_start=TODAY, plan_end=data.plan_end)
            self.assertEqual(plan.living_funds[TODAY].yen, 1000)
            self.assertIn("生活資金合計", (await client.get("/daily?days=all")).text)
            self.assertIn("下限", (await client.get("/overview")).text)

    async def test_new_income_and_item_settings(self):
        self.add_flow("expense", 2, "2026-11-27", 150, 2)
        with open_database(self.db, today=TODAY) as db:
            db.execute("INSERT INTO transfer_routes (from_account_id,to_account_id,priority,lead_days,enabled) VALUES (1,2,1,1,1)")
        async with self.client() as client:
            path = "/edit/new:income:2026-11-28"
            form = await self.form(client, path, dict(kind="income", forecast_on="2026-11-28",
                                   forecast_yen="100", item_id="1", account_id="2", op="save_plan"))
            result = await client.post(path, data=form, headers=ORIGIN | MODAL)
            self.assertEqual(result.headers["X-Planner-Saved"], "true")
            data = self.data()
            self.assertEqual((data.flows[1].forecast_yen, data.flows[1].payday), (100, 0))
            await self.undo(client)
            self.assertEqual(len(self.data().flows), 1)

            path = "/edit/master/item/2"
            original = dict(name="改名した支出", category="card", active_to="2026-11-26")
            fields = await self.form(client, path, original)
            blocked = await client.post(path, data=fields, headers=ORIGIN)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("予測 2026-11-27", blocked.text)
            _, payload = await self.preview(client, path, fields | {"active_to": "2026-11-27"})
            saved = await client.post(path, data=payload, headers=ORIGIN | MODAL)
            self.assertIn("改名した支出", saved.text)
            self.assertIn("カードの引落", saved.text)
            self.assertEqual(self.data().item_categories[2], "card")
            self.assertNotIn(self.data().item_settings[2][0], saved.text)
            self.assertIn("改名した支出", (await client.get("/daily?days=all")).text)
            await self.undo(client)
            self.assertEqual(self.data().item_settings[2][0], None)
            self.assertEqual(self.data().item_categories[2], "other")

    async def test_account_review_expires_on_same_app_at_midnight(self):
        self.app = create_app(self.db)
        path = "/edit/master/account/2"
        with patch("planner.web.datetime") as clock, patch("planner.store.business_day") as business_day:
            clock.now.return_value.date.return_value = business_day.return_value = TODAY
            async with self.client() as client:
                _, payload = await self.preview(client, path, await self.account_form(client, 2, planning="0"))
                clock.now.return_value.date.return_value = business_day.return_value = TODAY + timedelta(days=1)
                response = await client.post(path, data=payload, headers=ORIGIN)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.data().accounts[1].planning, 1)

    async def test_k3_opening_and_l1_correction_with_prior_records(self):
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE accounts SET opening_on=NULL, opening_yen=NULL WHERE id=2")
        self.add_flow("expense", 2, str(TODAY), 30, 2)
        async with self.client() as client:
            path = "/edit/master/account/2"
            fields = await self.account_form(client, 2, opening_on="2026-11-25", opening_yen="100")
            blocked = await client.post(path, data=fields, headers=ORIGIN)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("期首より前の計上行", blocked.text)
            opening = "/edit/opening:2"
            form = await self.form(client, opening, dict(account_id="2", observed_on=str(TODAY),
                                                        observed_yen="100", op="opening"))
            preview, payload = await self.preview(client, opening, form)
            self.assertIn("観測日までの行と調整は履歴に残り", preview.text)
            self.assertEqual((await client.post(opening, data=payload, headers=ORIGIN)).status_code, 303)
            fields = await self.account_form(client, 2, opening_on="2026-11-25", opening_yen="120")
            preview, payload = await self.preview(client, path, fields)
            self.assertIn("100円 → 120円（差 20円）", preview.text)
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            await self.undo(client)
            self.assertEqual(self.data().accounts[1].opening_yen, 100)
            self.assertEqual(len(self.data().flows), 1)

    async def test_recurring_payday_stays_owned_by_rule_and_blocks_close_on_adjusted_day(self):
        async with self.client() as client:
            path = "/edit/recurrences/new"
            fields = dict(item_id="1", account_id="2", start_on="2026-11-29", end_on="2026-11-29",
                          cadence="monthly", anchor_on="2026-11-29", day_rule="anchor", weekend="next",
                          amount_yen="100", payday="1")
            _, payload = await self.preview(client, path, await self.form(client, path, fields))
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            row = self.data().flows[0]
            self.assertEqual((str(row.forecast_on), row.payday), ("2026-11-30", 1))
            editor = await client.get(f"/edit/{row.id}")
            self.assertNotIn("給料日", editor.text)
            self.assertNotIn('name="payday"', editor.text)
            path = "/edit/master/account/2"
            fields = await self.account_form(client, 2, active_to="2026-11-30")
            blocked = await client.post(path, data=fields, headers=ORIGIN)
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("定期 1 · 2026-11-30（2026-11", blocked.text)
            self.assertIn("予測 2026-11-30", blocked.text)

    async def test_settings_and_account_save_with_10000_rows(self):
        quiet(self)
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE accounts SET active_from='2025-01-01', opening_on='2025-01-01'")
            db.execute("UPDATE items SET active_from='2025-01-01'")
            db.execute("UPDATE settings SET plan_end_month='2027-12'")
            first = TODAY.replace(year=2025, month=1, day=1)
            db.executemany(
                "INSERT INTO flows (kind,account_id,forecast_on,forecast_yen,item_id) VALUES ('expense',2,?,1,2)",
                [(str(first + timedelta(days=index * 1095 // 10000)),) for index in range(10000)],
            )
            set_months(db)
        path = "/edit/master/account/2"
        async with self.client() as client:
            start = perf_counter()
            settings = await client.get("/settings")
            show = perf_counter() - start
            self.assertEqual(settings.status_code, 200)
            _, payload = await self.preview(client, path, await self.account_form(client, 2, floor_yen="25",
                                                                              active_from="2025-01-01",
                                                                              opening_on="2025-01-01"))
            start = perf_counter()
            saved = await client.post(path, data=payload, headers=ORIGIN | MODAL)
            save = perf_counter() - start
            self.assertEqual(saved.headers["X-Planner-Saved"], "true")
            self.assertIn("25円", saved.text)
            print(f"master 10000 rows settings={show:.3f}s modal save={save:.3f}s")
