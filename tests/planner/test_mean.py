"""Mean input, order and files. Nothing may break, show a wrong number silently, or fail without a reason."""

import re
import subprocess
import sys
from unittest.mock import patch

import httpx

from planner import backup, restore
from planner.db import open_database
from planner.scenarios import ScenarioChange, save_scenario
from planner.web import create_app
from tests.planner import test_restore, test_web_edit, test_web_master, test_web_scenarios
from tests.planner.test_web_edit import ORIGIN, hidden_fields


def alert(response):
    return " ".join(re.sub(r"<[^>]+>", "", text) for text in re.findall(r'role="alert"[^>]*>(.*?)</p>', response.text, re.S))


class ScenarioTests(test_web_scenarios.ScenarioPageTests):
    async def test_amounts_are_read_like_everywhere_else(self):
        good = dict(action="add", label="架空", flow_kind="expense", cadence="once", start="2027-03-01", end="", account="1")
        for text in ("", "0", "-5", "1.5", "1,23", "1e3", "9" * 30, "1²", "⑩", "½"):
            with self.subTest(text=text):
                refused = await self.post(1, version="1", yen=text, **good)
                self.assertEqual(refused.status_code, 422)
                self.assertIn("金額", alert(refused))
                self.assertIn(f'value="{text}"', refused.text)
        for version, text in enumerate(("１，２３４", " 1,234 "), 1):
            self.assertEqual((await self.post(1, version=str(version), yen=text, **good)).status_code, 303)
        self.assertEqual((await self.client.get("/scenarios/1")).text.count("1,234円"), 2)

    async def test_old_page_does_not_touch_another_scenario_with_the_same_number(self):
        fields = hidden_fields(await self.client.get("/scenarios/1"))
        asked = hidden_fields(await self.post(1, **fields | {"action": "delete"}))
        self.assertEqual((await self.post(1, **asked)).status_code, 303)
        created = await self.post("new", name="別の試算")
        self.assertEqual(created.headers["location"], "/scenarios/1")
        for old in (fields | {"action": "rename", "name": "古い画面から"}, asked):
            self.assertEqual((await self.post(1, **old)).status_code, 409)
        self.assertIn("<h1>別の試算</h1>", (await self.client.get("/scenarios/1")).text)

    async def test_two_pages_and_repeated_clicks(self):
        fields = hidden_fields(await self.client.get("/scenarios/1"))
        change = fields | dict(action="amount", item="1", mode="up", yen="5", start="2027-01-01", end="")
        self.assertEqual([(await self.post(1, **change)).status_code for _ in range(3)], [303, 409, 409])
        self.assertEqual(self.count(), 1)
        again = await self.post("new", name=" 転職した場合 ")
        self.assertEqual(again.status_code, 422)
        self.assertIn("同じ名前", alert(again))

    async def test_scenarios_that_already_share_a_name_can_be_changed(self):
        await self.post("new", name="もう1つ")
        with open_database(self.db, today=test_web_scenarios.TODAY) as db:
            db.execute("UPDATE scenarios SET name = '転職した場合'")
        fields = hidden_fields(await self.client.get("/scenarios/2"))
        change = fields | dict(action="amount", item="1", mode="up", yen="5", start="2027-01-01", end="")
        self.assertEqual((await self.post(2, **change)).status_code, 303)

    async def test_unknown_balance_has_no_date(self):
        with open_database(self.db, today=test_web_scenarios.TODAY) as db:
            db.execute("UPDATE accounts SET opening_on = NULL, opening_yen = NULL WHERE id = 1")
        page = (await self.client.get("/scenarios/1")).text
        self.assertIn("残高不明", page)
        self.assertNotIn("None", page)


class RestoredScenarioTests(test_restore.RestoreTests):
    async def test_a_page_from_before_the_restore_cannot_touch_a_scenario(self):
        save_scenario(self.db, "控えの時点", [], today=test_restore.TODAY)
        selected = backup.generation_id(backup.create(self.db, day=test_restore.TODAY).path)
        app = create_app(self.db, today=test_restore.TODAY)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=test_restore.BASE_URL) as client:
            async def post(form):
                return await client.post("/edit/scenario/1", data=form, headers=ORIGIN)

            fields = hidden_fields(await client.get("/scenarios/1"))
            await post(fields | {"action": "rename", "name": "復元の2つ前"})
            await post(hidden_fields(await client.get("/scenarios/1")) | {"action": "rename", "name": "復元前"})
            old = hidden_fields(await client.get("/scenarios/1"))
            asked = hidden_fields(await post(old | {"action": "delete"}))
            listed = hidden_fields(await client.get("/scenarios")) | {"name": "古い一覧から"}
            self.restore(selected)
            for name in ("復元の1つ後", "復元の2つ後", "復元後"):  # The old number must not come up again.
                fresh = hidden_fields(await client.get("/scenarios/1"))
                self.assertEqual((await post(fresh | {"action": "rename", "name": name})).status_code, 303)
                for form in (old | {"action": "rename", "name": "古い画面"}, asked):
                    self.assertEqual((await post(form)).status_code, 409)
            self.assertIn("<h1>復元後</h1>", (await client.get("/scenarios/1")).text)
            self.assertEqual((await client.post("/edit/scenario/new", data=listed, headers=ORIGIN)).status_code, 409)
            page = await client.get("/scenarios")
            self.assertNotIn("古い一覧から", page.text)
            fresh = hidden_fields(page) | {"name": "新しい一覧から"}
            self.assertEqual((await client.post("/edit/scenario/new", data=fresh, headers=ORIGIN)).status_code, 303)


class UndoTests(test_web_master.MasterTests):
    async def test_undo_says_that_a_scenario_uses_the_account(self):
        async with self.client() as client:
            form = await self.account_form(client, "new", name="試算だけの口座")
            _, payload = await self.preview(client, "/edit/master/account/new", form)
            await client.post("/edit/master/account/new", data=payload, headers=ORIGIN)
            change = ScenarioChange("add", self.data().plan_end, name="架空", flow_kind="expense", account_id=3,
                                    amount_yen=1, cadence="once")
            save_scenario(self.db, "架空の試算", [change], today=test_web_master.TODAY)
            page = await client.get(f"/edit/undo/{self.data().revision}")
            self.assertIn("試算「架空の試算」が使っている", page.text)


class NameTests(test_web_master.MasterTests):
    async def test_names_that_look_the_same_are_refused(self):
        async with self.client() as client:
            for name in ("元口座　", "元\u200b口座", "元\ufe0f口座", "ＡＢ口座"):
                form = await self.account_form(client, "new", name=name)
                if name == "ＡＢ口座":
                    with open_database(self.db, today=test_web_master.TODAY) as db:
                        db.execute("UPDATE accounts SET name = 'AB口座' WHERE id = 2")
                    form = await self.account_form(client, "new", name=name)
                with self.subTest(name=name):
                    refused = await client.post("/edit/master/account/new", data=form, headers=ORIGIN)
                    self.assertEqual(refused.status_code, 422)
                    self.assertIn("同じ名称", refused.text)


class AmountTests(test_web_edit.EditTests):
    async def test_only_plain_digits_are_an_amount(self):
        async with self.client() as client:
            form = await self.form(client, "/edit/new")
            for text, status in (("1²", 422), ("⑩", 422), ("１，２３４", 200)):
                with self.subTest(text=text):
                    reply = await client.post("/edit/new", headers=ORIGIN,
                                              data=form | self.planned(amount=text) | {"op": "plan"})
                    self.assertEqual(reply.status_code, status)


class StopTests(test_restore.RestoreTests):
    def test_power_loss_during_restore_keeps_the_data(self):
        _, selected = self.saved()
        before = test_restore.rows(self.db)
        for stop in ("restoring._replace_rows = lambda c: (replace(c), os._exit(19))",
                     "restoring.backup._publish = lambda *a, **k: os._exit(19)"):
            code = ("import os, sys\nfrom datetime import date\nfrom planner import restore as restoring\n"
                    f"replace = restoring._replace_rows\n{stop}\n"
                    "restoring.restore_current(sys.argv[1], sys.argv[2], day=date.fromisoformat(sys.argv[3]),"
                    " expected_revision=int(sys.argv[4]))\n")
            done = subprocess.run([sys.executable, "-B", "-c", code, str(self.db), selected, str(test_restore.TODAY),
                                   str(self.revision())], capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 19, done.stderr)
            self.assertEqual(test_restore.rows(self.db), before)
        restore.restore_current(self.db, selected, day=test_restore.TODAY, expected_revision=self.revision())

    def test_power_loss_during_a_save_keeps_the_data(self):
        self.saved()
        before = test_restore.rows(self.db)
        code = ("import os, sys\nfrom datetime import date\nfrom planner import scenarios, store\n"
                "from planner.loading import load_planner_data\nstop = lambda *a, **k: os._exit(19)\n"
                "store.append_history = scenarios.append_history = stop\nday = date.fromisoformat(sys.argv[2])\n"
                "if sys.argv[3] == 'plan':\n"
                "    data = load_planner_data(sys.argv[1], today=day)\n"
                "    flow = next(row for row in data.flows if row.actual_state == 'pending')\n"
                "    change = store.Change('flows', {'forecast_yen': 987}, flow.id, data.flow_metadata[flow.id][0])\n"
                "    store.save_operation('row-plan', [change], path=sys.argv[1], today=day)\n"
                "else:\n    scenarios.save_scenario(sys.argv[1], '架空', [], today=day)\n")
        for kind in ("plan", "scenario"):
            done = subprocess.run([sys.executable, "-B", "-c", code, str(self.db), str(test_restore.TODAY), kind], capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 19, done.stderr)
            self.assertEqual(test_restore.rows(self.db), before)

    async def test_folder_that_cannot_be_written(self):
        self.saved()
        before = test_restore.rows(self.db)
        app = create_app(self.db, today=test_restore.TODAY)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=test_restore.BASE_URL) as client:
            with patch("planner.scenarios._connect", side_effect=OSError(13, "denied")):
                refused = await client.post("/edit/scenario/new", data={"name": "架空"}, headers=ORIGIN)
            self.assertEqual(refused.status_code, 503)
            self.assertIn("保存できません", refused.text)
            with patch("planner.backup._publish", side_effect=PermissionError(13, "denied")):
                refused = await client.post("/edit/backup", headers=ORIGIN)
            self.assertEqual(refused.status_code, 503)
            self.assertIn(backup.FAILURE, refused.text)
            self.assertEqual((await client.get("/")).status_code, 200)
        self.assertEqual(test_restore.rows(self.db), before)


# Only the mean cases run here; the inherited ones already run in their own files.
def load_tests(loader, tests, pattern):
    return loader.suiteClass(case(name) for case in (ScenarioTests, RestoredScenarioTests, UndoTests, NameTests, AmountTests, StopTests)
                             for name in vars(case) if name.startswith("test_"))
