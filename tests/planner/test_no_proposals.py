"""The planner shows when money runs short. It never proposes a transfer of its own."""

import io
import re
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from tests.planner.flow_fixture import set_months
from planner import backup, calculate
from planner.db import open_database
from planner.export import write_archive
from planner.loading import load_planner_data
from planner.web import create_app
from tests.planner.test_web_edit import BASE_URL, MODAL, ORIGIN, hidden_fields

TODAY = date(2026, 11, 24)
WORDS = ("手当て", "移動候補", "移動の候補", "移動案", "移動の案", "経路", "給料日", "反映後", "丸め単位")


class NoProposalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "fictional.sqlite"
        with open_database(self.db, today=TODAY) as db:
            db.execute("UPDATE settings SET plan_end_month = '2026-12', round_unit_yen = 1000")
            db.executemany("""INSERT INTO accounts (code, name, active_from, planning, opening_on, opening_yen)
                              VALUES (?, ?, '2026-11-01', 1, '2026-11-01', ?)""",
                           [("a", "架空甲", 1000), ("b", "架空乙", 100), ("c", "架空丙", 0)])
            db.executemany("INSERT INTO items (code, name, kind, active_from) VALUES (?, ?, ?, '2026-11-01')",
                           [("e", "架空出金", "expense"), ("i", "架空入金", "income")])
            # Stored route, payday mark and proposed transfer.
            db.execute("INSERT INTO transfer_routes VALUES (1, 1, 2, 1, 1, 1, 1)")
            db.executemany("""INSERT INTO flows (kind, item_id, account_id, to_account_id, forecast_on, forecast_yen,
                                                 origin, payday) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", [
                ("transfer", None, 1, 2, "2026-11-20", 30, "proposal", 0),
                ("transfer", None, 1, 2, "2026-11-25", 50, "proposal", 0),
                ("transfer", None, 1, 3, "2026-11-26", 10, "manual", 0),
                ("income", 2, 1, None, "2026-11-27", 70, "manual", 1),
                ("expense", 1, 2, None, "2026-12-01", 300, "manual", 0)])
            set_months(db)
        self.client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.ASGITransport(
            app=create_app(self.db, today=TODAY)))
        self.addAsyncCleanup(self.client.aclose)

    def data(self):
        return load_planner_data(self.db, today=TODAY)

    def plan(self, data=None):
        data = data or self.data()
        return calculate(data.accounts, data.flows, data.adjustments, today=TODAY,
                         display_start=TODAY - timedelta(days=10), plan_end=data.plan_end)

    async def test_no_page_mentions_proposals_and_shortages_stay(self):
        with open_database(self.db, today=TODAY) as db:
            db.execute("""INSERT INTO recurrences (item_id, account_id, start_on, cadence, anchor_on, day_rule, weekend,
                                                   amount_yen, payday)
                          VALUES (2, 1, '2026-12-01', 'monthly', '2026-12-01', 'anchor', 'none', 5, 1)""")
        for path in ("/", "/table", "/daily", "/daily?month=2026-12", "/overview", "/recurrences", "/settings",
                     "/subscriptions", "/scenarios", "/history", "/edit/2", "/edit/4", "/edit/new", "/edit/transfer",
                     "/edit/recurrences/new", "/edit/recurrences/1", "/edit/master/account/2", "/static/planner.js"):
            with self.subTest(path=path):
                page = await self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertEqual([word for word in WORDS if word in page.text], [])
        outlook = re.sub(r"<[^>]+>", "", (await self.client.get("/")).text)
        self.assertRegex(outlook, r"次の不足：12月1日（火）、架空乙が120円不足")
        self.assertIn("確定待ち1件", outlook)
        self.assertIn("下限割れ", (await self.client.get("/daily?month=2026-12")).text)
        self.assertIn('aria-current="true">架空乙</a>', (await self.client.get("/overview")).text)

    async def test_every_balance_is_the_calculation_itself(self):
        plan = self.plan()
        self.assertEqual([plan.cells[date(2026, 12, 1)][a].balance.yen for a in (1, 2, 3)], [980, -120, 10])
        page = (await self.client.get("/daily?month=2026-12")).text
        self.assertIn("-120", page)
        comparison = (await self.client.get("/overview")).text
        self.assertNotIn("proposed", comparison)

    async def test_nothing_can_be_saved_through_the_old_addresses(self):
        before = self.data()
        for path in ("/edit/transfer-confirm", "/edit/transfer-settings", "/edit/transfer-settings/1",
                     "/edit/transfer-settings/new", "/edit/transfer-settings/round"):
            for headers in ({}, MODAL):
                with self.subTest(path=path, modal=bool(headers)):
                    self.assertIn((await self.client.get(path, headers=headers)).status_code, (404, 405))
                    form = {"snapshot": f"{TODAY}:{before.revision}", "key": "a" * 32, "all": "0", "step": "save",
                            "op": "round", "round_unit_yen": "5"}
                    response = await self.client.post(path, data=form, headers=ORIGIN | headers)
                    self.assertIn(response.status_code, (404, 405))
        self.assertEqual(self.data(), before)

    async def test_transfer_proposed_earlier_is_an_ordinary_transfer(self):
        async def edit(operation, id_=2, **values):
            page = await self.client.get(f"/edit/{id_}", headers=MODAL)
            form = {key: hidden_fields(page)[key] for key in ("snapshot", "key", "version")} | values | {"op": operation}
            response = await self.client.post(f"/edit/{id_}", data=form, headers=ORIGIN | MODAL)
            if response.headers.get("X-Planner-Saved") != "true":
                response = await self.client.post(f"/edit/{id_}", data=hidden_fields(response) | {"step": "save"},
                                                  headers=ORIGIN | MODAL)
            self.assertEqual(response.headers.get("X-Planner-Saved"), "true", response.text[:900])

        async def undo():
            path = f"/edit/undo/{self.data().revision}"
            page = await self.client.get(path, headers=MODAL)
            response = await self.client.post(path, data=hidden_fields(page), headers=ORIGIN | MODAL)
            self.assertEqual(response.headers.get("X-Planner-Saved"), "true")

        original = self.data().flows
        await edit("save_plan", kind="transfer", account_id="1", to_account_id="2",
                   forecast_on="2026-11-30", forecast_yen="210")
        self.assertEqual(self.plan().cells[date(2026, 12, 1)][2].balance.yen, 40)
        await undo()
        self.assertEqual(self.data().flows, original)
        await edit("exclude")
        self.assertEqual(self.plan().cells[date(2026, 12, 1)][2].balance.yen, -170)
        await undo()
        await edit("as_planned", 1)
        self.assertEqual(self.data().flows[0].actual_state, "confirmed")
        await undo()
        self.assertEqual(self.data().flows, original)

    async def test_editing_an_income_keeps_its_old_mark(self):
        page = await self.client.get("/edit/4", headers=MODAL)
        form = hidden_fields(page) | {"kind": "income", "item_id": "2", "account_id": "1", "op": "save_plan",
                                      "forecast_on": "2026-11-28", "forecast_yen": "80"}
        response = await self.client.post("/edit/4", data=form, headers=ORIGIN | MODAL)
        self.assertEqual(response.headers.get("X-Planner-Saved"), "true")
        row = self.data().flows[3]
        self.assertEqual((row.forecast_yen, row.payday), (80, 1))

    async def test_backup_restore_and_export_keep_what_is_left_over(self):
        made = backup.create(self.db, day=TODAY)
        restored = self.db.with_name("restored.sqlite")
        self.assertEqual(backup.restore(made.path, restored, day=TODAY)[1], 0)
        before, after = self.data(), load_planner_data(restored, today=TODAY)
        self.assertEqual((after.routes, after.flows), (before.routes, before.flows))
        self.assertEqual(self.plan(after).cells, self.plan(before).cells)
        stream = io.BytesIO()
        write_archive(self.db, stream)
        self.assertGreater(len(stream.getvalue()), 0)
