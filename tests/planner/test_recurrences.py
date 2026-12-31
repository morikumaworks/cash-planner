"""Calendar examples and no-JavaScript workflow tests on fictional data."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from html import unescape
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

import httpx

from tests.planner.flow_fixture import set_months
from planner import horizon, years
from planner.db import open_database, open_readonly
from planner.loading import Recurrence, load_planner_data
from planner.recurrences import occurrences
from planner.seed import seed_database
from planner.web import create_app
from tests.planner.test_web import BASE_URL, TODAY
from tests.planner.test_web_edit import MODAL, ORIGIN, hidden_fields
from tests.planner.timing import quiet


BASE = "/edit/recurrences"
DEFAULT_RULE = dict(
    account_id="1", item_id="1", start_on="2026-11-01", end_on="",
    cadence="monthly", anchor_on="2026-11-24", day_rule="anchor", weekend="none",
    amount_yen="500", payday="1",
)


class CalendarTests(unittest.TestCase):
    def test_nominal_periods_and_adjusted_calendar_boundaries(self):
        rule = Recurrence(1, 1, date(2026, 1, 1), None, "monthly", date(2026, 1, 31),
                          "anchor", "none", 500, 0)
        self.assertEqual(list(occurrences(rule, date(2026, 4, 30))), [
            ("2026-01", date(2026, 1, 31)), ("2026-02", date(2026, 2, 28)),
            ("2026-03", date(2026, 3, 31)), ("2026-04", date(2026, 4, 30)),
        ])
        leap = replace(rule, cadence="yearly", anchor_on=date(2024, 2, 29))
        self.assertEqual(list(occurrences(leap, date(2028, 3, 1))), [
            ("2026", date(2026, 2, 28)), ("2027", date(2027, 2, 28)),
            ("2028", date(2028, 2, 29)),
        ])
        month_end = replace(rule, start_on=date(2023, 4, 30), end_on=date(2023, 4, 30),
                            day_rule="month_end", weekend="next", anchor_on=date(2023, 4, 15))
        self.assertEqual(list(occurrences(month_end, date(2023, 4, 30))), [])
        self.assertEqual(list(occurrences(month_end, date(2023, 5, 1))), [
            ("2023-04", date(2023, 5, 1)),
        ])
        previous = replace(leap, start_on=date(2022, 1, 1), anchor_on=date(2022, 1, 1), weekend="previous")
        self.assertEqual(list(occurrences(previous, date(2021, 12, 31))), [
            ("2022", date(2021, 12, 30)),
        ])
        following = replace(previous, anchor_on=date(2022, 12, 31), weekend="next")
        self.assertEqual(list(occurrences(following, date(2023, 1, 4))), [
            ("2022", date(2023, 1, 4)),
        ])


class RecurrenceWebTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "fictional.sqlite"
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE settings SET plan_end_month = '2027-04'")
            connection.executemany(
                """INSERT INTO accounts (code, name, active_from, active_to, planning, opening_on, opening_yen)
                   VALUES (?, ?, '2026-07-01', ?, 1, '2026-07-01', 10000)""",
                [("a", "架空口座", None), ("b", "期限口座", "2026-12-28"),
                 ("c", "別の口座", None)],
            )
            connection.executemany(
                """INSERT INTO items (code, name, kind, active_from, active_to)
                   VALUES (?, ?, ?, '2026-07-01', ?)""",
                [("income", "架空給与", "income", None), ("short", "期限項目", "expense", "2027-01-10"),
                 ("other", "別の項目", "expense", None), ("gone", "過去項目", "expense", "2026-10-31")],
            )
        self.app = create_app(self.db, today=TODAY)

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE_URL)

    def rows(self, schedule=1):
        with open_readonly(self.db, today=TODAY) as connection:
            return {row[0]: row[1:] for row in connection.execute(
                """SELECT occurrence_key, id, forecast_on, forecast_yen, account_id, item_id,
                          forecast_edited, actual_state, visibility, payday
                   FROM flows WHERE schedule_id = ? ORDER BY occurrence_key""", (schedule,)
            )}

    async def confirmation(self, client, path, values, *, fields=None):
        if fields is None:
            page = await client.get(path)
            self.assertEqual(page.status_code, 200)
            fields = hidden_fields(page)
        response = await client.post(path, data=fields | values, headers=ORIGIN)
        self.assertEqual(response.status_code, 200, response.text[:600])
        return response, hidden_fields(response) | {"step": "save"}

    async def save(self, client, path, values, *, fields=None):
        preview, payload = await self.confirmation(client, path, values, fields=fields)
        self.assertIn("確認して保存", preview.text)
        response = await client.post(path, data=payload, headers=ORIGIN)
        self.assertEqual(response.status_code, 303, response.text[:800])
        return preview, payload

    async def undo_latest(self, client):
        revision = load_planner_data(self.db, today=TODAY).revision
        path = f"/edit/undo/{revision}"
        page = await client.get(path)
        self.assertEqual(page.status_code, 200, page.text[:400])
        response = await client.post(path, data=hidden_fields(page), headers=ORIGIN)
        self.assertEqual(response.status_code, 303, response.text[:400])
        return page

    async def test_modal_register_revise_and_end(self):
        async with self.client() as client:
            for target, values in (
                ("new", DEFAULT_RULE),
                ("1", DEFAULT_RULE | {"amount_yen": "700"}),
                ("1:end", {"end_on": str(TODAY)}),
            ):
                with self.subTest(target=target):
                    path = BASE + "/" + target
                    page = await client.get(path, headers=MODAL)
                    self.assertEqual(page.headers["X-Planner-Editor"], "true")
                    self.assertNotIn("<!doctype", page.text)
                    preview = await client.post(path, data=hidden_fields(page) | values, headers=ORIGIN | MODAL)
                    self.assertEqual(preview.status_code, 200, preview.text[:350])
                    self.assertIn("confirmed", hidden_fields(preview))
                    saved = await client.post(path, data=hidden_fields(preview) | {"step": "save"},
                                              headers=ORIGIN | MODAL)
                    self.assertEqual(saved.headers["X-Planner-Saved"], "true")
                    self.assertTrue(saved.headers["X-Planner-Selection"].startswith("/recurrences?"))
                    self.assertNotIn('id="daily"', saved.text)

    async def test_read_only_registration_backfill_payday_and_replay(self):
        async with self.client() as client:
            path = BASE + "/new"
            before = self.db.read_bytes()
            for url in ("/recurrences", path):
                self.assertEqual((await client.get(url)).status_code, 200)
            self.assertEqual(self.db.read_bytes(), before)
            options = await client.post(path, data=hidden_fields(await client.get(path)) | {
                "step": "options", "start_on": "2026-11-01", "anchor_on": "2026-11-24",
                "end_on": "", "cadence": "monthly", "day_rule": "anchor", "weekend": "none",
            }, headers=ORIGIN)
            self.assertIn("期限口座", options.text)
            self.assertNotIn("過去項目", options.text)
            preview, payload = await self.confirmation(
                client, path, DEFAULT_RULE | {"start_on": "2026-09-01"})
            self.assertIn("追加 6件", preview.text)
            self.assertIn("過去の未生成回 2件", preview.text)
            self.assertFalse(self.rows())
            self.assertEqual((await client.post(path, data=payload)).status_code, 403)
            self.assertEqual((await client.post(path, data=payload, headers={"Origin": "http://localhost:8896"})).status_code, 403)
            self.assertEqual((await client.post(path, data=payload | {"amount_yen": "501"}, headers=ORIGIN)).status_code, 409)
            results = await asyncio.gather(*(client.post(path, data=payload, headers=ORIGIN) for _ in range(2)))
            self.assertEqual([result.status_code for result in results], [303, 303])
            self.assertEqual([row[1] for row in self.rows().values()], [
                "2026-11-24", "2026-12-24", "2027-01-24", "2027-02-24", "2027-03-24", "2027-04-24",
            ])
            data = load_planner_data(self.db, today=TODAY)
            self.assertEqual({flow.payday for flow in data.flows}, {1})
            past = BASE + "/1:past"
            preview, _ = await self.save(client, past, {})
            self.assertIn("過去の未生成回 2件", preview.text)
            self.assertEqual(list(self.rows())[:2], ["2026-09", "2026-10"])
            await self.undo_latest(client)
            self.assertNotIn("2026-10", self.rows())

    async def test_revision_end_restore_and_undo_show_matching_rows(self):
        async with self.client() as client:
            await self.save(client, BASE + "/new", DEFAULT_RULE)
            initial = self.rows()
            december = f"/edit/{initial['2026-12'][0]}"
            row_page = await client.get(december)
            link = re.search(r'href="(/edit/recurrences/1\?[^"]+)"[^>]*>元の定期 #1', row_page.text)
            self.assertIsNotNone(link)
            rule_page = await client.get(unescape(link[1]))
            self.assertEqual(rule_page.status_code, 200)
            self.assertIn('aria-current="page">日ごと', rule_page.text)
            await self.save(client, december, dict(op="plan", kind="income", account_id="1", item_id="1",
                                                   forecast_on="2026-12-27", forecast_yen="777"))
            january = f"/edit/{initial['2027-01'][0]}"
            await self.save(client, january, dict(op="actual", actual_on=str(TODAY), actual_yen="333"))
            february = f"/edit/{initial['2027-02'][0]}"
            await self.save(client, february, dict(op="exclude"))
            before = self.rows()
            revision = DEFAULT_RULE | dict(anchor_on="2026-11-20", amount_yen="900",
                                           account_id="3", item_id="3", payday="0")
            preview, payload = await self.save(client, BASE + "/1", revision)
            for text in ("更新 2件", "維持 4件", "現在の予測日が今日以前 1件", "個別編集済み 1件",
                         "実績確定済み 1件", "削除済み 1件"):
                self.assertIn(text, preview.text)
            revised = self.rows()
            for key in list(before)[:4]:
                self.assertEqual(revised[key], before[key])
            self.assertEqual(revised["2027-03"], (before["2027-03"][0], "2027-03-20", 900,
                                                  3, 3, 0, "pending", "visible", 0))
            undo = await self.undo_latest(client)
            self.assertIn("毎月の金額の変更", undo.text)
            self.assertEqual(self.rows(), before)
            self.assertEqual((await client.post(BASE + "/1", data=payload, headers=ORIGIN)).status_code, 303)
            self.assertEqual(self.rows(), before)

            end = BASE + "/1:end"
            preview, _ = await self.save(client, end, {"end_on": str(TODAY)})
            self.assertIn("終了 2件", preview.text)
            ended = self.rows()
            self.assertEqual(ended["2026-12"], before["2026-12"])
            self.assertEqual(ended["2027-03"][-2], "retired")
            self.assertIn("個別編集済み", preview.text)
            await self.undo_latest(client)
            self.assertEqual(self.rows(), before)

            choices = await client.post(end, data=hidden_fields(await client.get(end)) |
                                        {"end_on": str(TODAY), "step": "options"}, headers=ORIGIN)
            edited_id = str(before["2026-12"][0])
            self.assertIn(f'name="selected" value="{edited_id}"', choices.text)
            self.assertNotIn(f'name="selected" value="{before["2027-01"][0]}"', choices.text)
            preview, _ = await self.save(client, end, {"end_on": str(TODAY), "selected": [edited_id]},
                                         fields=hidden_fields(choices))
            self.assertIn("個別編集した回を選択して削除", preview.text)
            self.assertEqual(self.rows()["2026-12"][-2], "excluded")
            preview, _ = await self.save(client, BASE + "/1", DEFAULT_RULE)
            self.assertIn("復帰 2件", preview.text)
            self.assertEqual(self.rows()["2027-03"], before["2027-03"])
            await self.undo_latest(client)
            retired = f"/edit/{before['2027-03'][0]}"
            await self.save(client, retired, {"op": "restore"})
            await self.save(client, february, {"op": "restore"})
            self.assertEqual(self.rows()["2027-03"][-2], "visible")
            self.assertEqual(self.rows()["2027-02"][-2], "visible")
            await self.undo_latest(client)
            self.assertEqual(self.rows()["2027-02"][-2], "excluded")

    async def test_new_date_today_or_earlier_and_conflicting_confirmations(self):
        async with self.client() as client:
            await self.save(client, BASE + "/new", DEFAULT_RULE | {"anchor_on": "2026-11-25"})
            before = self.rows()
            path = BASE + "/1"
            revision = DEFAULT_RULE | {"anchor_on": "2026-11-24"}
            _, stale = await self.confirmation(client, path, revision | {"amount_yen": "42"})
            preview, _ = await self.save(client, path, revision)
            self.assertIn("新しい予測日が今日以前 1件", preview.text)
            self.assertEqual(self.rows()["2026-11"], before["2026-11"])
            self.assertEqual(self.rows()["2026-12"][1], "2026-12-24")
            self.assertEqual((await client.post(path, data=stale, headers=ORIGIN)).status_code, 409)
            response = await client.post(path, data=hidden_fields(await client.get(path)) |
                                         revision | {"cadence": "yearly"}, headers=ORIGIN)
            self.assertEqual(response.status_code, 422)

    async def test_switch_requires_resolving_overlap_from_manually_kept_row(self):
        async with self.client() as client:
            await self.save(client, BASE + "/new", DEFAULT_RULE)
            row = self.rows()["2026-12"][0]
            await self.save(client, f"/edit/{row}", dict(op="plan", kind="income", account_id="1", item_id="1",
                                                         forecast_on="2027-01-02", forecast_yen="600"))
            await self.save(client, BASE + "/1:end", {"end_on": str(TODAY)})
            new_yearly = DEFAULT_RULE | {"account_id": "1", "cadence": "yearly", "start_on": "2026-12-01", "anchor_on": "2026-12-24"}
            preview, payload = await self.confirmation(client, BASE + "/new", new_yearly)
            self.assertIn("頻度の異なる定期の重なり", preview.text)
            self.assertIn(f"行 #{row}", preview.text)
            self.assertNotIn("確認して保存", preview.text)
            self.assertEqual((await client.post(BASE + "/new", data=payload, headers=ORIGIN)).status_code, 409)
            await self.save(client, f"/edit/{row}", {"op": "exclude"})
            await self.save(client, BASE + "/new", new_yearly)
            self.assertEqual(list(self.rows(2)), ["2026"])
            await self.undo_latest(client)
            self.assertFalse(self.rows(2))
            self.assertEqual(len(load_planner_data(self.db, today=TODAY).recurrences), 1)

    async def test_confirmation_expires_at_business_day_change(self):
        self.app = create_app(self.db)
        with patch("planner.web.datetime") as clock, patch("planner.store.business_day") as store_day:
            clock.now.return_value.date.return_value = TODAY
            store_day.return_value = TODAY
            async with self.client() as client:
                path = BASE + "/new"
                _, payload = await self.confirmation(client, path, DEFAULT_RULE)
                next_day = TODAY + timedelta(days=1)
                clock.now.return_value.date.return_value = next_day
                store_day.return_value = next_day
                response = await client.post(path, data=payload, headers=ORIGIN)
                self.assertEqual(response.status_code, 409)
                self.assertFalse(self.rows())

    async def test_duplicate_new_and_revise_require_explicit_separate_contract(self):
        path = BASE + "/new"
        async with self.client() as client:
            await self.save(client, path, DEFAULT_RULE)
            warning, blocked = await self.confirmation(client, path, DEFAULT_RULE)
            self.assertIn("条件と期間が重なる既存の定期", warning.text)
            self.assertIn("定期 #1", warning.text)
            self.assertNotIn("確認して保存", warning.text)
            self.assertEqual((await client.post(path, data=blocked | {"separate": "1"},
                                                headers=ORIGIN)).status_code, 409)
            back = await client.post(path, data=blocked | {"step": "back"}, headers=ORIGIN)
            self.assertNotIn('name="separate"', back.text)
            _, reentered = await self.confirmation(client, path, DEFAULT_RULE)
            self.assertNotIn("confirmed", reentered)
            self.assertFalse(self.rows(2))

            await self.save(client, path, DEFAULT_RULE | {"amount_yen": "700"})
            revise = BASE + "/2"
            warning, blocked = await self.confirmation(client, revise, DEFAULT_RULE)
            self.assertIn("定期 #1", warning.text)
            missing_choice = await client.post(revise, data=blocked | {"step": "separate"}, headers=ORIGIN)
            self.assertEqual(missing_choice.status_code, 422)
            chosen = await client.post(revise, data=blocked | {"step": "separate", "separate": "1"},
                                       headers=ORIGIN)
            self.assertIn("確認して保存", chosen.text)
            payload = hidden_fields(chosen) | {"step": "save"}
            without_choice = payload.copy()
            del without_choice["separate"]
            self.assertEqual((await client.post(revise, data=without_choice, headers=ORIGIN)).status_code, 409)
            for _ in range(2):
                self.assertEqual((await client.post(revise, data=payload, headers=ORIGIN)).status_code, 303)
            self.assertEqual(self.rows(2)["2026-12"][2], 500)
            await self.undo_latest(client)
            self.assertEqual(self.rows(2)["2026-12"][2], 700)
            warning, blocked = await self.confirmation(client, path, DEFAULT_RULE)
            self.assertNotIn("confirmed", blocked)
            chosen = await client.post(path, data=blocked | {"step": "separate", "separate": "1"},
                                       headers=ORIGIN)
            payload = hidden_fields(chosen) | {"step": "save"}
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            self.assertEqual(self.rows(3)["2026-12"][2], 500)

    async def test_frequency_switch_distinguishes_other_account_and_confirmed_payment(self):
        path = BASE + "/new"
        async with self.client() as client:
            await self.save(client, path, DEFAULT_RULE)
            row = self.rows()["2026-11"][0]
            await self.save(client, f"/edit/{row}", {"op": "as_planned"})
            await self.save(client, BASE + "/1:end", {"end_on": str(TODAY)})
            yearly = DEFAULT_RULE | {"cadence": "yearly", "anchor_on": "2026-11-25"}
            other, _ = await self.save(client, path, yearly | {"account_id": "3"})
            self.assertNotIn("頻度の異なる定期の重なり", other.text)
            warning, blocked = await self.confirmation(client, path, yearly)
            self.assertIn("頻度の異なる定期の重なり", warning.text)
            self.assertIn(f"行 #{row}", warning.text)
            self.assertNotIn("confirmed", blocked)
            confirmed = await client.post(path, data=blocked | {"step": "separate", "separate": "1"},
                                          headers=ORIGIN)
            payload = hidden_fields(confirmed) | {"step": "save"}
            self.assertEqual((await client.post(path, data=payload, headers=ORIGIN)).status_code, 303)
            self.assertEqual(self.rows()["2026-11"][6], "confirmed")
            self.assertEqual(self.rows(3)["2026"][1], "2026-11-25")

    async def test_no_change_and_memo_keep_occurrence_eligible_for_revision(self):
        async with self.client() as client:
            await self.save(client, BASE + "/new", DEFAULT_RULE)
            id_ = self.rows()["2026-12"][0]
            path = f"/edit/{id_}"
            page = await client.get(path, headers=MODAL)
            values = dict(kind="income", item_id="1", account_id="1", forecast_on="2026-12-24",
                          forecast_yen=" ５００ ", memo="", op="save_plan")
            fields = hidden_fields(page)
            unchanged = await client.post(path, data=fields | values, headers=ORIGIN | MODAL)
            self.assertEqual(unchanged.status_code, 200)
            self.assertIn("変更はありません", unchanged.text)
            with open_readonly(self.db, today=TODAY) as connection:
                self.assertEqual(connection.execute("SELECT revision FROM settings").fetchone(), (1,))
                self.assertEqual(connection.execute("SELECT version, forecast_edited FROM flows WHERE id = ?",
                                                    (id_,)).fetchone(), (1, 0))
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM operation_receipts").fetchone(), (1,))
            memo = await client.post(path, data=fields | values | {"memo": "架空メモ"}, headers=ORIGIN | MODAL)
            self.assertEqual(memo.headers["X-Planner-Saved"], "true")
            self.assertNotIn("今後の定期の変更の対象外", memo.text)
            self.assertEqual(self.rows()["2026-12"][5], 0)

            await self.save(client, BASE + "/1", DEFAULT_RULE | {"amount_yen": "600"})
            self.assertEqual(self.rows()["2026-12"][2], 600)
            latest = await client.get(path, headers=MODAL)
            self.assertIn("架空メモ", latest.text)
            edited = await client.post(path, data=hidden_fields(latest) | values |
                                       {"forecast_yen": "650", "memo": "架空メモ"}, headers=ORIGIN | MODAL)
            self.assertEqual(edited.headers["X-Planner-Saved"], "true")
            self.assertIn("この回は今後の定期の変更の対象外になります", edited.text)
            self.assertEqual(self.rows()["2026-12"][5], 1)
            undo_path = unescape(re.search(r'href="([^"]+)" id="undo-action"', edited.text)[1])
            undo = await client.get(undo_path, headers=MODAL)
            result = await client.post(undo_path, data=hidden_fields(undo), headers=ORIGIN | MODAL)
            self.assertEqual(result.headers["X-Planner-Saved"], "true")
            self.assertEqual(self.rows()["2026-12"][2:6], (600, 1, 1, 0))

    async def test_reseeded_recurrence_link_has_read_only_conflict(self):
        self.db = self.db.with_name("seed.sqlite")
        seed_database(self.db, today=TODAY)
        self.app = create_app(self.db, today=TODAY)
        async with self.client() as client:
            old = await client.get("/recurrences")
            path = unescape(re.search(r'href="([^"]+)" id="recurrence-1"', old.text)[1])
            seed_database(self.db, today=TODAY, force=True)
            response = await client.get(path, headers=MODAL | {
                "X-Planner-Snapshot": old.headers["X-Planner-Snapshot"],
            })
            self.assertEqual(response.status_code, 409)
            self.assertIn("画面全体を再読み込み", response.text)
            self.assertNotRegex(response.text, r'<(?:form|button)\b|name="(?:snapshot|key|version)"')
            self.assertNotIn("選択肢を更新", response.text)

    async def test_measure_10000_rows_50_recurrences(self):
        quiet(self)
        with open_database(self.db, today=TODAY) as connection:
            connection.execute("UPDATE settings SET plan_end_month = '2026-12'")
            connection.executemany(
                """INSERT INTO flows (kind, item_id, account_id, forecast_on, forecast_yen)
                   VALUES ('expense', 3, 1, '2026-12-01', 1)""", [()] * 10000)
            set_months(connection)
            connection.executemany(
                """INSERT INTO recurrences (item_id, account_id, start_on, cadence, anchor_on,
                   day_rule, weekend, amount_yen)
                   VALUES (3, 1, '2026-11-01', 'monthly', '2026-11-25', 'anchor', 'none', ?)""",
                [(amount,) for amount in range(1, 51)],
            )

        async with self.client() as client:
            start = perf_counter()
            horizon.extend(self.db, TODAY)
            timings = [perf_counter() - start]
            years.write(self.db, seen=horizon.news(self.db)[0]["key"])
            self.assertEqual(len(load_planner_data(self.db).flows), 10000 + 50 * 36)
            for path, values in [
                (BASE + "/1", DEFAULT_RULE | {"item_id": "3", "payday": "0", "amount_yen": "99"}),
            ]:
                fields = hidden_fields(await client.get(path))
                start = perf_counter()
                preview, payload = await self.confirmation(client, path, values, fields=fields)
                middle = perf_counter()
                response = await client.post(path, data=payload, headers=ORIGIN)
                end = perf_counter()
                self.assertEqual(response.status_code, 303, response.text[:700])
                self.assertIn("更新 36件", preview.text)
                timings.extend((middle - start, end - middle))
            print("\n定期50件・1万行の秒数（3年分の追加、改訂確認・保存）",
                  *(f"{value:.3f}" for value in timings))
            self.assertLess(max(timings), 3)
